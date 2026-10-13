"""Separate worker processes resume only persisted, fictional timed plans."""
import json
import os
import subprocess
import sys
from datetime import timedelta
from unittest import skipUnless
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TransactionTestCase
from django.utils import timezone

from apps.accounts.models import BetaEnrollment
from .. import timed_actions
from ..models import Automation, AutomationEvent, DeviceCommand, HomeDevice


@skipUnless(connection.vendor == "postgresql", "Child processes require shared PostgreSQL records")
class TimedWorkerRestartTests(TransactionTestCase):
    def worker_process(self):
        env = os.environ.copy()
        env["CHARM_RESTART_TEST_DATABASE"] = connection.settings_dict["NAME"]
        child = subprocess.run([sys.executable, "-c", """
import os, django
from django.conf import settings
settings.DATABASES['default']['NAME'] = os.environ['CHARM_RESTART_TEST_DATABASE']
django.setup()
from django.core.management import call_command
call_command('run_automations', once=True)
"""], env=env, text=True, capture_output=True, timeout=15)
        self.assertEqual(child.returncode, 0, child.stderr)

    def test_new_worker_processes_reconcile_anchor_then_queue_and_complete_once(self):
        user = get_user_model().objects.create_user("restart-fixture", email="restart@example.com")
        BetaEnrollment.objects.create(user=user, email=user.email, verified_at=timezone.now())
        device = HomeDevice.objects.create(user=user, installation_id=uuid4(), node_id="123",
            name="Fictional restart endpoint", kind="switch", supports_on_off=True)
        saved = json.loads(timed_actions.create(user.pk, {
            "title": "Persisted temporary state", "device_id": str(device.pk),
            "action": "power", "initial_value": 1, "final_value": 0, "duration_seconds": 5}))
        self.assertEqual(saved["status"], "created")
        rule = Automation.objects.get(pk=saved["id"])
        now = timezone.now()
        observed = now - timedelta(seconds=6)
        # Simulate a persisted receipt whose original worker disappeared before
        # reconciliation. No hardware command is sent by any test process.
        DeviceCommand.objects.filter(pk=rule.anchor_command_id).update(
            created_at=now - timedelta(seconds=10), claimed_at=now - timedelta(seconds=9),
            started_at=now - timedelta(seconds=9), status="succeeded",
            observed_at=observed, observed_value=1, finished_at=now)
        self.worker_process()
        rule.refresh_from_db()
        self.assertEqual(rule.phase, "finishing")
        self.assertEqual(rule.due_at, observed + timedelta(seconds=5))
        followup = rule.followup_command_id
        self.worker_process()
        rule.refresh_from_db()
        self.assertEqual(rule.followup_command_id, followup)
        self.assertEqual(DeviceCommand.objects.count(), 2)
        self.assertEqual(AutomationEvent.objects.filter(command__value=0).count(), 1)
        command = DeviceCommand.objects.get(pk=followup)
        confirmed = timezone.now()
        DeviceCommand.objects.filter(pk=followup).update(status="succeeded",
            claimed_at=command.created_at, started_at=command.created_at,
            observed_at=confirmed, observed_value=0, finished_at=confirmed)
        self.worker_process()
        rule.refresh_from_db()
        self.assertEqual(rule.phase, "completed")
        self.assertFalse(rule.enabled)
        self.assertEqual(DeviceCommand.objects.count(), 2)
