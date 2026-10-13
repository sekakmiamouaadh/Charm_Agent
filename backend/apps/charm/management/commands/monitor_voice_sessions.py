"""Run the durable usage observer independently from request-serving workers."""
import signal
import threading

from django.core.management.base import BaseCommand, CommandError

from apps.charm.live_monitor import VoiceMonitor, monitor_available


class Command(BaseCommand):
    help = "Monitor GPT-Live sessions, reconcile usage and enforce allocated voice time."

    def add_arguments(self, parser):
        parser.add_argument("--max-sessions", type=int, default=16)
        parser.add_argument("--healthcheck", action="store_true")

    def handle(self, *args, **options):
        if options["healthcheck"]:
            if not monitor_available(require_capacity=False):
                raise CommandError("Voice monitor heartbeat is missing or stale.")
            return
        stop = threading.Event()
        previous = {}
        for signum in (signal.SIGTERM, signal.SIGINT):
            previous[signum] = signal.getsignal(signum)
            signal.signal(signum, lambda *_: stop.set())
        try:
            self.stdout.write("Voice session monitor started.")
            VoiceMonitor(max_sessions=options["max_sessions"], stop=stop).run()
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
