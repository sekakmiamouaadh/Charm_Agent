"""Best-effort operator alerts after a durable email job exhausts its retries."""

import json
import logging
import urllib.request

from django.conf import settings
from django.core.mail import mail_admins

logger = logging.getLogger(__name__)


def notify_delivery_failure(job_id, error_type):
    # Do not copy customer addresses, message bodies or verification/reset links
    # into the alert channel. Operators can inspect the restricted outbox admin.
    detail = (
        f'Email job {job_id} exhausted its delivery attempts ({error_type}). '
        'Inspect the failed outgoing email in the admin and check mail delivery.'
    )
    logger.error(detail)
    # Preserve the existing deployment setting, now covering account mail too.
    url = getattr(settings, 'ENQUIRY_ALERT_WEBHOOK', '')
    if url:
        try:
            request = urllib.request.Request(
                url,
                data=json.dumps({
                    'source': 'charm-technology', 'severity': 'error',
                    'message': detail, 'email_job_id': job_id, 'error': error_type,
                }).encode('utf-8'),
                headers={'Content-Type': 'application/json'}, method='POST',
            )
            with urllib.request.urlopen(request, timeout=5):
                pass
        except Exception as exc:
            logger.warning('Email delivery webhook failed (%s)', type(exc).__name__)
    if getattr(settings, 'ADMINS', None):
        try:
            mail_admins(
                subject=f'Email delivery failed — job {job_id}',
                message=detail, fail_silently=True,
            )
        except Exception as exc:
            logger.warning('Email delivery admin alert failed (%s)', type(exc).__name__)
