"""Persistent, at-least-once email delivery. Run process_email_queue separately."""
from datetime import timedelta
import logging
import uuid
from django.core.mail import EmailMessage
from django.db.models import F
from django.utils import timezone
from .delivery_alerts import notify_delivery_failure
from .models import OutgoingEmail

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 6


def enqueue(message):
    return OutgoingEmail.objects.create(subject=str(message.subject), body=message.body,
        from_email=message.from_email, recipients=message.to, reply_to=message.reply_to,
        next_attempt=timezone.now())


def deliver_batch(limit=25):
    now = timezone.now()
    # A worker may die during its final leased attempt. Do not retry forever.
    exhausted = OutgoingEmail.objects.filter(sent_at__isnull=True, failed=False,
        attempts__gte=MAX_ATTEMPTS, next_attempt__lte=now)
    for pk in list(exhausted.values_list('pk', flat=True)[:limit]):
        # Only the worker that changes the terminal state sends the alert.
        if exhausted.filter(pk=pk).update(
                failed=True, lease=None, last_error='DeliveryAttemptsExhausted'):
            notify_delivery_failure(pk, 'DeliveryAttemptsExhausted')
    ids = list(OutgoingEmail.objects.filter(sent_at__isnull=True, failed=False,
        next_attempt__lte=now, attempts__lt=MAX_ATTEMPTS).order_by('next_attempt').values_list('pk', flat=True)[:limit])
    for pk in ids:
        token = uuid.uuid4()
        query = OutgoingEmail.objects.filter(pk=pk, sent_at__isnull=True, failed=False)
        # Compare-and-update lease works on SQLite and PostgreSQL without holding
        # a database transaction open while SMTP is running.
        if not query.filter(next_attempt__lte=now, attempts__lt=MAX_ATTEMPTS).update(lease=token,
                next_attempt=now + timedelta(minutes=5), attempts=F('attempts') + 1):
            continue
        job = query.get(lease=token)
        owned = query.filter(lease=token)
        try:
            sent = EmailMessage(job.subject, job.body, job.from_email,
                job.recipients, reply_to=job.reply_to).send(fail_silently=False)
            if sent != 1:
                raise RuntimeError('Mail backend did not accept the message')
        except Exception as exc:
            terminal = job.attempts >= MAX_ATTEMPTS
            changed = owned.update(lease=None, failed=terminal,
                last_error=type(exc).__name__,
                next_attempt=timezone.now() + timedelta(seconds=min(3600, 30 * 2 ** job.attempts)))
            logger.error('Email job %s failed (%s), attempt %s', pk, type(exc).__name__, job.attempts)
            if changed and terminal:
                notify_delivery_failure(pk, type(exc).__name__)
        else:
            owned.update(sent_at=timezone.now(), lease=None, last_error='', body='', recipients=[], reply_to=[])
    return len(ids)
