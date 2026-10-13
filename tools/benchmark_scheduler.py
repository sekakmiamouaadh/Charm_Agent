#!/usr/bin/env python3
"""Measure scheduler dispatch lateness in a disposable local PostgreSQL database.

Requires CHARM_BENCHMARK_DATABASE_URL with a charm_benchmark_* database on
loopback. No provider calls, home devices, existing accounts or phone alerts.
"""
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time
from datetime import timedelta
from urllib.parse import urlparse

root = Path(__file__).resolve().parents[1]
url = os.environ.get('CHARM_BENCHMARK_DATABASE_URL', '')
parsed = urlparse(url)
if (parsed.scheme not in {'postgres', 'postgresql'} or parsed.hostname not in {'127.0.0.1', 'localhost'}
        or not parsed.path.lstrip('/').startswith('charm_benchmark_')):
    raise SystemExit('Use a disposable loopback charm_benchmark_* PostgreSQL database.')
os.environ['CHARM_TEST_DATABASE_URL'] = url
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings.test'
sys.path.insert(0, str(root/'backend'))
import django
django.setup()
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection
from django.utils import timezone
from apps.accounts.models import BetaEnrollment
from apps.charm.models import Automation, AutomationEvent

call_command('migrate', verbosity=0)
user = get_user_model().objects.create_user('scheduler-benchmark-' + str(time.time_ns()), email='fixture@example.invalid')
BetaEnrollment.objects.create(user=user, email=user.email, verified_at=timezone.now())
results = []
try:
    for interval in (1.0, 0.1):
        env = dict(os.environ, PGAPPNAME='charm_benchmark_worker')
        worker = subprocess.Popen([sys.executable, str(root/'backend/manage.py'), 'run_automations',
                                   '--poll-interval', str(interval), '--settings=config.settings.test'],
                                  env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            end = time.monotonic() + 5
            while True:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT count(*) FROM pg_stat_activity WHERE application_name = 'charm_benchmark_worker'")
                    connected = cursor.fetchone()[0] > 0
                if connected:
                    break
                if worker.poll() is not None or time.monotonic() > end:
                    raise RuntimeError('Fixture worker did not become ready')
                time.sleep(0.01)
            start = timezone.now() + timedelta(seconds=0.15)
            rules = [Automation(user=user, title=f'Fixture timer {index}', trigger='at_time',
                                due_at=start+timedelta(seconds=index*0.071),
                                actions=[{'tool':'notify_user','message':'Fixture inbox only'}]) for index in range(12)]
            Automation.objects.bulk_create(rules)
            end = time.monotonic() + 5
            while Automation.objects.filter(pk__in=[r.pk for r in rules], enabled=True).exists():
                if worker.poll() is not None or time.monotonic() > end:
                    raise RuntimeError('Fixture timers did not complete')
                time.sleep(0.01)
            events = list(AutomationEvent.objects.filter(automation__in=rules).select_related('automation'))
            if len(events) != len(rules) or any(event.outcome != 'notification' for event in events):
                raise RuntimeError('Unexpected fixture outcomes')
            times = sorted((event.created_at-event.automation.due_at).total_seconds()*1000 for event in events)
            results.append({'poll_interval_seconds': interval, 'samples': len(times),
                            'min_late_ms': round(min(times),3), 'median_late_ms': round(statistics.median(times),3),
                            'max_late_ms': round(max(times),3), 'dispatch_late_ms': [round(x,3) for x in times]})
        finally:
            worker.terminate()
            worker.wait(timeout=5)
    print(json.dumps({'scope':'Local real scheduler, PostgreSQL, synthetic inbox reminders only. No LLM or voice latency.',
                      'generated_at':timezone.now().isoformat(), 'results':results}, indent=2))
finally:
    user.delete()
