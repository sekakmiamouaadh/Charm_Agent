"""PostgreSQL controller/worker races with authenticated fictional HTTP requests.

No model, network or Matter hardware is used. Gates pause actual transactions
while independent connections contend for the owning account's first row lock.
"""
import hashlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection, connections, transaction
from django.test import Client, TransactionTestCase
from django.utils import timezone

from apps.accounts.models import BetaEnrollment, MatterController, MobileSession
from .. import automations, deepseek, timed_actions
from ..models import Automation, AutomationEvent, DeviceCommand, HomeDevice


BASE = "/design-preview/charm/devices/"


@skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row locks and separate connections")
class SchedulerControllerConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("controller-race", email="race@example.com")
        BetaEnrollment.objects.create(user=self.user, email=self.user.email, verified_at=timezone.now())
        self.install = uuid4()
        self.token = "fictional-controller-token-" + "x" * 64
        self.client.force_login(self.user)
        MobileSession.objects.create(user=self.user,
            token_hash=hashlib.sha256(b"fictional-controller-refresh").hexdigest(),
            auth_hash=self.user.get_session_auth_hash(), session_key=self.client.session.session_key,
            matter_installation_id=self.install, last_used_at=timezone.now(),
            expires_at=timezone.now() + timedelta(days=90))
        MatterController.objects.create(user=self.user, installation_id=self.install,
            token_hash=hashlib.sha256(self.token.encode()).hexdigest())
        self.assertEqual(self.sync().status_code, 200)
        self.device = HomeDevice.objects.get(user=self.user)
        result = json.loads(timed_actions.create(self.user.pk, {
            "title": "Fictional five second plan", "device_id": str(self.device.pk),
            "action": "power", "initial_value": 1, "final_value": 0, "duration_seconds": 5}))
        self.assertEqual(result["status"], "created")
        self.plan = Automation.objects.get(pk=result["id"])
        self.lock_tables = {}
        self.backend_pids = {}
        self.account_table = get_user_model()._meta.db_table

    def post(self, path, data):
        client = Client()
        client.cookies = self.client.cookies.copy()
        return client.post(path, json.dumps(data), content_type="application/json",
                           HTTP_X_CHARM_MATTER_TOKEN=self.token)

    def sync(self, on=False):
        return self.post(BASE + "sync/", {"installation_id": str(self.install), "lights": [{
            "node_id": "4242", "endpoint": 1, "name": "Fictional switch", "kind": "switch",
            "supports_on_off": True, "supports_level": True, "is_on": on,
            "brightness": 60, "report_age_seconds": 0, "brightness_report_age_seconds": 0,
            "observation_source": "matter"}]})

    def arm(self):
        anchor = self.plan.anchor_command
        observed = timezone.now()
        DeviceCommand.objects.filter(pk=anchor.pk).update(status="succeeded",
            claimed_at=anchor.created_at, started_at=anchor.created_at,
            observed_at=observed, observed_value=1, finished_at=observed)
        self.assertEqual(timed_actions.progress(now=observed), 1)
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.phase, "armed")
        self.worker_time = self.plan.due_at

    def isolated(self, label, operation, hook=None):
        conn = connections["default"]
        try:
            conn.close()
            with conn.cursor() as cursor:
                cursor.execute("SET lock_timeout = '5s'")
                cursor.execute("SET statement_timeout = '10s'")
                cursor.execute("SELECT pg_backend_pid()")
                self.backend_pids[label] = cursor.fetchone()[0]
            self.lock_tables[label] = []
            def observe(execute, sql, params, many, context):
                if "FOR UPDATE" in sql:
                    self.lock_tables[label].append(sql)
                if hook is None:
                    return execute(sql, params, many, context)
                return hook(execute, sql, params, many, context)
            with conn.execute_wrapper(observe):
                return operation()
        finally:
            connections.close_all()

    def assert_account_first(self, *labels):
        self.assertEqual(len({self.backend_pids[label] for label in labels}), len(labels))
        for label in labels:
            self.assertTrue(self.lock_tables[label], label)
            self.assertIn('"' + self.account_table + '"', self.lock_tables[label][0], label)

    def await_account_lock(self, entered):
        def hook(execute, sql, params, many, context):
            if "FOR UPDATE" in sql and '"' + self.account_table + '"' in sql:
                entered.set()
            return execute(sql, params, many, context)
        return hook

    def test_sync_holding_device_lock_defers_due_worker_then_creates_one_finish(self):
        self.arm()
        held, release, worker_entered = threading.Event(), threading.Event(), threading.Event()
        def hold_device(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if "FOR UPDATE" in sql and '"charm_homedevice"' in sql and not held.is_set():
                held.set()
                if not release.wait(10):
                    raise AssertionError("Controller sync gate timed out")
            return result
        with ThreadPoolExecutor(max_workers=2) as pool:
            syncing = pool.submit(self.isolated, "sync", self.sync, hold_device)
            try:
                self.assertTrue(held.wait(5))
                worker = pool.submit(self.isolated, "worker",
                    lambda: timed_actions.progress(now=self.worker_time), self.await_account_lock(worker_entered))
                self.assertTrue(worker_entered.wait(5))
                self.assertEqual(worker.result(timeout=5), 0)
            finally:
                release.set()
            self.assertEqual(syncing.result(timeout=10).status_code, 200)
            self.assertEqual(worker.result(timeout=10), 0)
        self.assert_account_first("sync", "worker")
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.phase, "armed")
        self.assertEqual(DeviceCommand.objects.count(), 1)
        self.assertEqual(timed_actions.progress(now=self.worker_time), 1)
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.phase, "finishing")
        self.assertEqual(DeviceCommand.objects.filter(device=self.device, value=0).count(), 1)
        self.assertEqual(DeviceCommand.objects.count(), 2)
        self.assertEqual(self.sync().json()["commands"][0]["id"], str(self.plan.followup_command_id))
        self.assertEqual(timed_actions.progress(now=self.worker_time), 0)
        self.assertEqual(DeviceCommand.objects.count(), 2)

    def test_worker_holding_account_serializes_confirmed_result_on_same_endpoint(self):
        self.arm()
        other = DeviceCommand.objects.create(device=self.device, action="brightness", value=80,
            status="claimed", expires_at=timezone.now() + timedelta(seconds=60))
        DeviceCommand.objects.filter(pk=other.pk).update(claimed_at=other.created_at, started_at=other.created_at)
        held, release, result_entered = threading.Event(), threading.Event(), threading.Event()
        progress = timed_actions._progress_locked
        def hold_worker(rule, now):
            held.set()
            if not release.wait(10):
                raise AssertionError("Timed worker gate timed out")
            return progress(rule, now)
        def report():
            return self.post(BASE + f"commands/{other.pk}/result/", {
                "installation_id": str(self.install), "succeeded": True, "confirmed": True,
                "report_age_seconds": 0, "brightness": 80})
        with ThreadPoolExecutor(max_workers=2) as pool, \
             patch.object(timed_actions, "_progress_locked", side_effect=hold_worker):
            worker = pool.submit(self.isolated, "worker", lambda: timed_actions.progress(now=self.worker_time))
            try:
                self.assertTrue(held.wait(5))
                reporting = pool.submit(self.isolated, "result", report, self.await_account_lock(result_entered))
                self.assertTrue(result_entered.wait(5))
                self.assertFalse(reporting.done())
            finally:
                release.set()
            self.assertEqual(worker.result(timeout=10), 1)
            response = reporting.result(timeout=10)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["status"], "succeeded")
        self.assert_account_first("worker", "result")
        self.device.refresh_from_db()
        self.assertEqual(self.device.brightness, 80)
        self.assertEqual(DeviceCommand.objects.filter(device=self.device, value=0).count(), 1)
        self.assertEqual(DeviceCommand.objects.count(), 3)
        self.assertEqual(timed_actions.progress(now=self.worker_time), 0)

    def test_cancellation_winning_account_lock_cannot_be_revived_by_sync_or_late_result(self):
        held, release, sync_entered = threading.Event(), threading.Event(), threading.Event()
        def cancel():
            with transaction.atomic():
                result = automations.cancel(self.user.pk, str(self.plan.pk))
                held.set()
                if not release.wait(10):
                    raise AssertionError("Cancellation gate timed out")
                return result
        with ThreadPoolExecutor(max_workers=2) as pool:
            cancelling = pool.submit(self.isolated, "cancel", cancel)
            try:
                self.assertTrue(held.wait(5))
                syncing = pool.submit(self.isolated, "sync", self.sync, self.await_account_lock(sync_entered))
                self.assertTrue(sync_entered.wait(5))
                self.assertFalse(syncing.done())
            finally:
                release.set()
            self.assertEqual(cancelling.result(timeout=10), "Automation cancelled.")
            response = syncing.result(timeout=10)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["commands"], [])
        self.assert_account_first("cancel", "sync")
        anchor = self.plan.anchor_command
        response = self.post(BASE + f"commands/{anchor.pk}/result/", {
            "installation_id": str(self.install), "succeeded": True, "confirmed": True,
            "report_age_seconds": 0, "is_on": True})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "cancelled")
        self.plan.refresh_from_db()
        self.device.refresh_from_db()
        self.assertEqual(self.plan.phase, "cancelled")
        self.assertFalse(self.plan.enabled)
        self.assertFalse(self.device.is_on)
        self.assertEqual(DeviceCommand.objects.get().status, "cancelled")
        self.assertEqual(AutomationEvent.objects.count(), 1)
        self.assertEqual(timed_actions.progress(now=timezone.now() + timedelta(seconds=90)), 0)


@skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL connection lifecycle")
class AgentToolTransactionTests(TransactionTestCase):
    def test_read_only_batch_sees_callers_uncommitted_inventory_and_preserves_rollback(self):
        with transaction.atomic():
            user = get_user_model().objects.create_user("inventory-transaction", email="inventory@example.com")
            BetaEnrollment.objects.create(user=user, email=user.email, verified_at=timezone.now())
            device = HomeDevice.objects.create(user=user, installation_id=uuid4(), node_id="7272",
                name="Fictional uncommitted switch", kind="switch", supports_on_off=True,
                is_on=False, observed_at=timezone.now())
            calls = [{"function": {"name": name, "arguments": "{}"}}
                     for name in ("list_home_devices", "list_automations")]
            devices, rules = [json.loads(result) for result in deepseek.run_agent_tools(user.pk, calls)]
            self.assertEqual([item["id"] for item in devices], [str(device.pk)])
            self.assertEqual(rules["items"], [])
            self.assertFalse(connection.closed_in_transaction)
            transaction.set_rollback(True)
        self.assertFalse(get_user_model().objects.filter(pk=user.pk).exists())
        self.assertFalse(HomeDevice.objects.filter(pk=device.pk).exists())

    def test_inline_mutation_preserves_callers_atomic_connection_and_commit(self):
        user = get_user_model().objects.create_user("tool-transaction", email="transaction@example.com")
        BetaEnrollment.objects.create(user=user, email=user.email, verified_at=timezone.now())
        call = {"function": {"name": "schedule_action", "arguments": json.dumps({
            "title": "Fictional transaction reminder", "delay_seconds": 30,
            "actions": [{"tool": "notify_user", "message": "Fictional reminder"}]})}}
        with transaction.atomic():
            raw_connection = connection.connection
            receipt = json.loads(deepseek.run_agent_tool(user.pk, call))
            self.assertEqual(receipt["status"], "created")
            self.assertIs(connection.connection, raw_connection)
            self.assertFalse(connection.closed_in_transaction)
            get_user_model().objects.filter(pk=user.pk).update(first_name="Committed")
            self.assertTrue(Automation.objects.filter(pk=receipt["id"]).exists())
        user.refresh_from_db()
        self.assertEqual(user.first_name, "Committed")
        self.assertEqual(Automation.objects.count(), 1)
