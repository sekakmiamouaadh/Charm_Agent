"""Fire due reminders while the web process remains stateless."""
import signal
import threading
import logging
import math
from time import monotonic

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, close_old_connections

from apps.charm.automations import fire_due

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Deliver due Charm reminders into the account's automation inbox."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")
        parser.add_argument("--poll-interval", type=float, default=0.1,
                            help="Seconds between due scans (0.05 to 5; default 0.1).")

    def handle(self, *args, **options):
        interval = options.get("poll_interval", 0.1)
        if not math.isfinite(interval) or not 0.05 <= interval <= 5:
            raise CommandError("--poll-interval must be between 0.05 and 5 seconds.")
        if options["once"]:
            self.stdout.write(str(fire_due()))
            return
        stop = threading.Event()
        previous = {}
        for signum in (signal.SIGTERM, signal.SIGINT):
            previous[signum] = signal.getsignal(signum)
            signal.signal(signum, lambda *_: stop.set())
        try:
            while not stop.is_set():
                started = monotonic()
                close_old_connections()
                try:
                    fire_due()
                except DatabaseError as exc:
                    # A failed dispatch transaction remains eligible. Retry on
                    # the next tick without exposing DB connection details.
                    logger.warning("Charm automation worker will retry reason=%s", type(exc).__name__)
                finally:
                    close_old_connections()
                # Preserve the configured cadence without adding the
                # dispatch duration to every tick. Long batches drain the next
                # ready batch immediately; Event.wait still permits shutdown.
                stop.wait(max(0, interval - (monotonic() - started)))
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
