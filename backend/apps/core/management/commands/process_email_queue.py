import time
from datetime import timedelta
from django.core.management.base import BaseCommand
from django.utils import timezone
from django.db.models import Q
from apps.core.outbox import deliver_batch
from apps.core.models import OutgoingEmail, RateLimitCounter
from apps.accounts.models import MobileSession


class Command(BaseCommand):
    help = 'Deliver queued mail with retries. Use --once from a scheduler.'

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true')

    def handle(self, *args, **options):
        next_session_cleanup = 0.0
        while True:
            deliver_batch()
            RateLimitCounter.objects.filter(expires_at__lt=timezone.now()).delete()
            OutgoingEmail.objects.filter(sent_at__lt=timezone.now()-timedelta(days=30)).delete()
            if time.monotonic() >= next_session_cleanup:
                cutoff = timezone.now() - timedelta(days=7)
                # Used refresh hashes cascade with the family, but stay present
                # throughout an active family's lifetime to detect old-token replay.
                MobileSession.objects.filter(Q(expires_at__lt=cutoff) |
                                             Q(revoked_at__lt=cutoff)).delete()
                next_session_cleanup = time.monotonic() + 3600
            if options['once']:
                return
            time.sleep(2)
