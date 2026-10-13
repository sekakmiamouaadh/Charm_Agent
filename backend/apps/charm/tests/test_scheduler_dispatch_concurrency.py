"""Exercise real row-lock races; SQLite cannot validate these guarantees."""
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection, connections, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from apps.accounts.models import BetaEnrollment
from .. import automations, timed_actions
from ..models import Automation, AutomationEvent, AutomationExecution, DeviceCommand, HomeDevice


@skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row locks and separate connections")
class SchedulerDispatchConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("scheduler-race", email="race@example.com")
        BetaEnrollment.objects.create(user=self.user, email=self.user.email, verified_at=timezone.now())
        self.now = timezone.now()

    def isolated(self, operation):
        try:
            return operation()
        finally:
            connections.close_all()

    def test_busy_controller_owner_does_not_block_another_owners_due_reminder(self):
        other = get_user_model().objects.create_user("ready-owner", email="ready@example.com")
        BetaEnrollment.objects.create(user=other, email=other.email, verified_at=self.now)
        blocked = [Automation.objects.create(user=self.user, title="Busy home", trigger="at_time",
            due_at=self.now - timedelta(seconds=2)) for _ in range(2)]
        ready = Automation.objects.create(user=other, title="Ready home", trigger="at_time",
            due_at=self.now - timedelta(seconds=1))
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                get_user_model().objects.select_for_update().get(pk=self.user.pk)
                firing = pool.submit(self.isolated, lambda: automations.fire_due(now=self.now, limit=2))
                # This must finish while the first owner's controller still
                # holds its account lock, rather than after that lock releases.
                self.assertEqual(firing.result(timeout=5), 1)
                self.assertEqual(Automation.objects.filter(pk__in=[rule.pk for rule in blocked],
                                                          enabled=True).count(), 2)
                self.assertFalse(Automation.objects.get(pk=ready.pk).enabled)
        self.assertEqual(automations.fire_due(now=self.now, limit=2), 2)
        self.assertEqual(automations.fire_due(now=self.now), 0)
        self.assertEqual(AutomationEvent.objects.count(), 3)

    def test_busy_controller_owner_does_not_block_another_owners_timed_finish(self):
        other = get_user_model().objects.create_user("ready-timer", email="timer@example.com")
        BetaEnrollment.objects.create(user=other, email=other.email, verified_at=self.now)
        plans = []
        for index, owner in enumerate((self.user, self.user, other)):
            device = HomeDevice.objects.create(user=owner, installation_id=uuid4(), node_id=str(index + 1),
                name="Timed switch", supports_on_off=True, last_seen_at=self.now)
            plans.append(Automation.objects.create(user=owner, title="Timed finish",
                trigger=Automation.Trigger.AFTER_COMMAND, phase=Automation.Phase.ARMED,
                timed_device=device, timed_action="power", duration_seconds=5,
                execution_payload={"initial_value": 1, "final_value": 0},
                due_at=self.now - timedelta(seconds=3 - index),
                actions=[{"tool": "control_home_device", "device_id": str(device.pk),
                          "action": "power", "value": 0}]))
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                get_user_model().objects.select_for_update().get(pk=self.user.pk)
                progress = pool.submit(self.isolated, lambda: timed_actions.progress(now=self.now, limit=2))
                self.assertEqual(progress.result(timeout=5), 1)
                self.assertEqual(Automation.objects.get(pk=plans[0].pk).phase, "armed")
                self.assertEqual(Automation.objects.get(pk=plans[1].pk).phase, "armed")
                self.assertEqual(Automation.objects.get(pk=plans[2].pk).phase, "finishing")
        self.assertEqual(timed_actions.progress(now=self.now, limit=2), 2)
        self.assertEqual(timed_actions.progress(now=self.now), 0)
        self.assertEqual(DeviceCommand.objects.count(), 3)
        self.assertEqual(AutomationEvent.objects.count(), 3)

    def test_two_workers_commit_only_one_firing(self):
        rule = Automation.objects.create(user=self.user, title="Once", trigger="at_time",
                                          due_at=self.now - timedelta(seconds=1))
        entered = threading.Event()
        release = threading.Event()
        second_started = threading.Event()
        execute = automations._execute_actions
        def paused(rule, now):
            entered.set()
            if not release.wait(10):
                raise AssertionError("Test dispatch gate timed out")
            return execute(rule, now)
        def second():
            second_started.set()
            return automations.fire_due(now=self.now)
        with ThreadPoolExecutor(max_workers=2) as pool, \
             patch.object(automations, "_execute_actions", side_effect=paused):
            first = pool.submit(self.isolated, lambda: automations.fire_due(now=self.now))
            try:
                self.assertTrue(entered.wait(5))
                following = pool.submit(self.isolated, second)
                self.assertTrue(second_started.wait(5))
            finally:
                release.set()
            self.assertEqual(first.result(timeout=10) + following.result(timeout=10), 1)
        rule.refresh_from_db()
        self.assertFalse(rule.enabled)
        self.assertEqual(AutomationEvent.objects.filter(automation=rule).count(), 1)
        self.assertEqual(automations.fire_due(now=self.now), 0)

    def test_cancel_winning_lock_prevents_stale_candidate_from_firing(self):
        rule = Automation.objects.create(user=self.user, title="Cancel before dispatch", trigger="at_time",
                                          due_at=self.now - timedelta(seconds=1))
        candidate_read = threading.Event()
        def observe_candidate(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if '"charm_automation"' in sql and "FOR UPDATE" not in sql and "at_time" in (params or ()):
                candidate_read.set()
            return result
        def worker():
            with connection.execute_wrapper(observe_candidate):
                return automations.fire_due(now=self.now)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                self.assertEqual(automations.cancel(self.user.pk, str(rule.pk)), "Automation cancelled.")
                firing = pool.submit(self.isolated, worker)
                self.assertTrue(candidate_read.wait(5))
            self.assertEqual(firing.result(timeout=10), 0)
        self.assertFalse(AutomationEvent.objects.filter(automation=rule).exists())
        self.assertFalse(DeviceCommand.objects.exists())

    def test_concurrent_same_request_reuses_one_relative_deadline(self):
        ready = threading.Barrier(2)
        data = {"title": "One reminder", "delay_seconds": 5,
                "actions": [{"tool": "notify_user", "message": "One reminder"}]}
        def create():
            ready.wait(timeout=5)
            return json.loads(automations.schedule_action(self.user.pk, data, "same-server-request"))
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.isolated, create) for _ in range(2)]
            results = [future.result(timeout=10) for future in futures]
        self.assertEqual({result["status"] for result in results}, {"created", "already_exists"})
        self.assertEqual(results[0]["id"], results[1]["id"])
        self.assertEqual(results[0]["due_at"], results[1]["due_at"])
        self.assertEqual(Automation.objects.count(), 1)
        self.assertEqual(AutomationExecution.objects.count(), 1)
