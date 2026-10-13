"""Deliver private account memory separately from chat, voice and due jobs."""
import logging
import signal
import threading
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.charm.agent_memory import process_pending_memory, reconcile_memory_sources
from apps.charm.models import AccountMemoryCheckpoint, AccountMemoryEvent, AccountPreferenceExtraction

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Retry durable Hindsight memory and reconcile saved conversation/action history."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")
        parser.add_argument("--healthcheck", action="store_true")
        parser.add_argument("--learning-only", action="store_true",
                            help="Learn durable human preferences independently of Hindsight ingestion.")
        parser.add_argument("--batch-size", type=int, default=5)
        parser.add_argument("--scan-size", type=int, default=100)

    def handle(self, *args, **options):
        learning = options["learning_only"]
        heartbeat_key = "learning_health" if learning else "worker_health"
        if options["healthcheck"]:
            heartbeat = AccountMemoryCheckpoint.objects.filter(source_kind=heartbeat_key).values_list("last_pk", flat=True).first()
            at = parse_datetime(heartbeat) if heartbeat else None
            if at is None or at < timezone.now() - timedelta(minutes=10):
                raise CommandError("Account memory worker heartbeat is missing or stale")
            self.stdout.write("Account memory worker heartbeat is current")
            return
        batch_size = max(1, min(options["batch_size"], 10))
        if learning:
            batch_size = min(batch_size, 2)
        scan_size = max(1, min(options["scan_size"], 500))
        stop = threading.Event()
        previous = {}
        if not options["once"]:
            for signum in (signal.SIGTERM, signal.SIGINT):
                previous[signum] = signal.getsignal(signum)
                signal.signal(signum, lambda *_: stop.set())
        next_scan = timezone.now()
        try:
            while not stop.is_set():
                close_old_connections()
                try:
                    AccountMemoryCheckpoint.objects.update_or_create(source_kind=heartbeat_key,
                        defaults={"last_pk": timezone.now().isoformat()})
                    if timezone.now() >= next_scan:
                        if learning:
                            from apps.charm.account_preferences import reconcile_learning_sources
                            reconcile_learning_sources(limit=scan_size)
                        else:
                            reconcile_memory_sources(limit=scan_size)
                        next_scan = timezone.now() + timedelta(seconds=30)
                    if learning:
                        from apps.charm.account_preferences import process_learning
                        indexed = process_learning(limit=batch_size)
                    else:
                        indexed = process_pending_memory(limit=batch_size)
                    if options["once"]:
                        pending = (AccountPreferenceExtraction.objects.filter(completed_at__isnull=True).count()
                                   if learning else AccountMemoryEvent.objects.filter(indexed_at__isnull=True).count())
                        self.stdout.write(f"indexed={indexed} pending={pending}")
                        return
                except Exception as exc:
                    logger.warning("Charm account memory worker will retry (%s)", type(exc).__name__)
                    if options["once"]:
                        raise CommandError("Account memory worker could not complete this pass") from None
                finally:
                    close_old_connections()
                stop.wait(1)
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
