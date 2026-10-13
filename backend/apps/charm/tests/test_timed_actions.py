"""Real database lifecycle tests; no model provider or physical controller."""
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import DatabaseError, close_old_connections, connection
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone

from apps.accounts.models import BetaEnrollment, MatterController, MobileSession
from .. import automations, timed_actions
from ..models import Automation, AutomationEvent, AutomationExecution, DeviceCommand, HomeDevice


class TimedFixture:
    def setUp(self):
        self.start = timezone.now()
        self.user = get_user_model().objects.create_user("timed-owner", email="timed@example.com")
        BetaEnrollment.objects.create(user=self.user, email=self.user.email, verified_at=self.start)
        self.install = uuid4()
        self.device = HomeDevice.objects.create(user=self.user, installation_id=self.install,
            node_id="123", name="A paired switch", kind="switch", supports_on_off=True,
            supports_level=True, is_on=False, observed_at=self.start)
        self.data = {"title": "Brief illumination", "device_id": str(self.device.pk),
            "action": "power", "initial_value": 1, "final_value": 0, "duration_seconds": 5}

    def create_plan(self, data=None, key=None, at=None):
        with patch("django.utils.timezone.now", return_value=at or self.start):
            result = json.loads(timed_actions.create(self.user.pk, data or self.data, execution_key=key))
        return result

    def observe(self, command, at, received_at=None):
        DeviceCommand.objects.filter(pk=command.pk).update(status=DeviceCommand.Status.SUCCEEDED,
            claimed_at=self.start + timedelta(seconds=1), started_at=self.start + timedelta(seconds=1),
            observed_at=at, observed_value=command.value, finished_at=received_at or at)

    def tick(self, at):
        with patch("django.utils.timezone.now", return_value=at):
            return timed_actions.progress(now=at)


class TimedActionTests(TimedFixture, TestCase):
    def plan(self, **kwargs):
        result = self.create_plan(**kwargs)
        self.assertEqual(result["status"], "created")
        return Automation.objects.get(pk=result["id"])

    def test_plan_and_initial_command_commit_together_without_starting_countdown(self):
        plan = self.plan()
        self.assertEqual(plan.phase, "waiting")
        self.assertIsNone(plan.due_at)
        self.assertEqual(plan.anchor_command.status, "pending")
        self.assertEqual(DeviceCommand.objects.count(), 1)
        self.assertEqual(AutomationEvent.objects.get().command_id, plan.anchor_command_id)
        self.assertFalse(json.loads(timed_actions.receipt(plan))["countdown_started"])

    def test_plan_persistence_failure_does_not_leave_an_executable_start_command(self):
        with patch.object(Automation.objects, "create", side_effect=DatabaseError("test rollback")):
            with self.assertRaises(DatabaseError):
                self.create_plan()
        self.assertFalse(DeviceCommand.objects.exists())
        self.assertFalse(AutomationEvent.objects.exists())

    def test_countdown_anchors_once_to_observation_not_arrival_or_worker_time(self):
        plan = self.plan()
        observed = self.start + timedelta(seconds=2)
        self.observe(plan.anchor_command, observed, self.start + timedelta(seconds=4))
        self.tick(self.start + timedelta(seconds=4))
        plan.refresh_from_db()
        self.assertEqual(plan.anchor_observed_at, observed)
        self.assertEqual(plan.due_at, observed + timedelta(seconds=5))
        self.assertEqual(plan.phase, "armed")
        self.tick(plan.due_at - timedelta(microseconds=1))
        self.assertEqual(DeviceCommand.objects.count(), 1)
        self.tick(plan.due_at)
        plan.refresh_from_db()
        self.assertEqual(plan.phase, "finishing")
        self.assertEqual(plan.followup_command.value, 0)
        self.assertEqual(plan.followup_command.created_at, plan.due_at)
        self.tick(plan.due_at + timedelta(seconds=1))
        self.assertEqual(DeviceCommand.objects.count(), 2)
        self.assertEqual(plan.anchor_observed_at, observed)

    def test_late_confirmation_dispatches_overdue_finish_without_restarting_duration(self):
        plan = self.plan()
        observed = self.start + timedelta(seconds=2)
        arrived = self.start + timedelta(seconds=20)
        self.observe(plan.anchor_command, observed, arrived)
        self.tick(arrived)
        plan.refresh_from_db()
        self.assertEqual(plan.due_at, observed + timedelta(seconds=5))
        self.assertEqual(plan.followup_command.created_at, arrived)
        self.assertEqual(plan.phase, "finishing")

    def test_claimed_and_accepted_do_not_arm_a_countdown(self):
        plan = self.plan()
        for status in ("claimed", "accepted"):
            DeviceCommand.objects.filter(pk=plan.anchor_command_id).update(status=status)
            self.tick(self.start + timedelta(seconds=20))
            plan.refresh_from_db()
            self.assertEqual(plan.phase, "waiting")
            self.assertIsNone(plan.due_at)
            self.assertEqual(DeviceCommand.objects.count(), 1)

    def test_missing_ack_expires_without_inventing_on_or_creating_off(self):
        plan = self.plan()
        self.tick(plan.anchor_command.expires_at)
        plan.refresh_from_db()
        self.assertEqual(plan.phase, "failed")
        self.assertEqual(plan.failure_code, "initial_expired")
        self.assertIsNone(plan.due_at)
        self.assertIsNone(plan.followup_command_id)
        self.assertIn("may already have happened", json.loads(timed_actions.receipt(plan))["message"])
        self.assertTrue(plan.events.filter(outcome="plan_failed").exists())

    def test_initial_failure_does_not_arm_followup(self):
        plan = self.plan()
        DeviceCommand.objects.filter(pk=plan.anchor_command_id).update(status="failed")
        self.tick(self.start + timedelta(seconds=2))
        plan.refresh_from_db()
        self.assertEqual((plan.phase, plan.failure_code), ("failed", "initial_failed"))
        self.assertEqual(DeviceCommand.objects.count(), 1)

    def test_missing_wrong_stale_or_future_observation_cannot_arm(self):
        for change in ({"observed_at": None}, {"observed_value": 0},
                       {"observed_at": self.start - timedelta(seconds=1)},
                       {"observed_at": self.start + timedelta(seconds=100)}):
            with self.subTest(change=change):
                plan = self.plan()
                self.observe(plan.anchor_command, self.start + timedelta(seconds=2))
                DeviceCommand.objects.filter(pk=plan.anchor_command_id).update(**change)
                self.tick(self.start + timedelta(seconds=3))
                plan.refresh_from_db()
                self.assertEqual(plan.failure_code, "initial_observation_unverified")
                self.assertIsNone(plan.due_at)

    def test_final_confirmation_is_required_for_completed_state(self):
        plan = self.plan()
        self.observe(plan.anchor_command, self.start + timedelta(seconds=2))
        self.tick(self.start + timedelta(seconds=7))
        plan.refresh_from_db()
        DeviceCommand.objects.filter(pk=plan.followup_command_id).update(status="accepted")
        self.tick(self.start + timedelta(seconds=8))
        plan.refresh_from_db()
        self.assertEqual(plan.phase, "finishing")
        self.observe(plan.followup_command, self.start + timedelta(seconds=9))
        self.tick(self.start + timedelta(seconds=9))
        plan.refresh_from_db()
        self.assertEqual(plan.phase, "completed")
        self.assertFalse(plan.enabled)
        self.assertTrue(json.loads(timed_actions.receipt(plan))["final_observed"])

    def test_legacy_start_tolerance_cannot_validate_report_before_creation_or_dispatch(self):
        for observation, claimed, started in (
                (self.start - timedelta(milliseconds=100), self.start,
                 self.start - timedelta(milliseconds=500)),
                (self.start + timedelta(milliseconds=500), self.start + timedelta(seconds=1),
                 self.start)):
            with self.subTest(observation=observation):
                plan = self.plan()
                DeviceCommand.objects.filter(pk=plan.anchor_command_id).update(
                    status="succeeded", claimed_at=claimed, started_at=started,
                    observed_at=observation, observed_value=1)
                self.tick(self.start + timedelta(seconds=2))
                plan.refresh_from_db()
                self.assertEqual(plan.failure_code, "initial_observation_unverified")
                self.assertIsNone(plan.due_at)

    def test_final_failure_or_offline_expiry_is_auditable(self):
        for outcome in ("failed", "expired"):
            plan = self.plan()
            self.observe(plan.anchor_command, self.start + timedelta(seconds=2))
            self.tick(self.start + timedelta(seconds=7))
            plan.refresh_from_db()
            if outcome == "failed":
                DeviceCommand.objects.filter(pk=plan.followup_command_id).update(status="failed")
                at = self.start + timedelta(seconds=8)
            else:
                at = plan.followup_command.expires_at
            self.tick(at)
            plan.refresh_from_db()
            self.assertEqual(plan.failure_code, "final_" + outcome)
            self.assertEqual(plan.phase, "failed")

    def test_offline_admission_has_no_side_effects(self):
        HomeDevice.objects.filter(pk=self.device.pk).update(last_seen_at=self.start - timedelta(seconds=31))
        result = self.create_plan()
        self.assertEqual(result["status"], "error")
        self.assertFalse(Automation.objects.exists())
        self.assertFalse(DeviceCommand.objects.exists())

    def test_authority_revocation_prevents_observed_start_from_arming_followup(self):
        plan = self.plan()
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        # A terminal anchor makes the plan eligible for reconciliation.
        self.observe(plan.anchor_command, self.start + timedelta(seconds=2))
        self.tick(self.start + timedelta(seconds=2))
        plan.refresh_from_db()
        self.assertEqual(plan.failure_code, "access_revoked")
        self.assertIsNone(plan.followup_command_id)

    def test_capability_revocation_prevents_final_dispatch(self):
        plan = self.plan()
        self.observe(plan.anchor_command, self.start + timedelta(seconds=2))
        self.tick(self.start + timedelta(seconds=2))
        HomeDevice.objects.filter(pk=self.device.pk).update(supports_on_off=False)
        self.tick(self.start + timedelta(seconds=7))
        plan.refresh_from_db()
        self.assertEqual(plan.failure_code, "final_action_unavailable")
        self.assertIsNone(plan.followup_command_id)

    def test_worker_reconstruction_from_persisted_phase_fires_once(self):
        plan = self.plan()
        self.observe(plan.anchor_command, self.start + timedelta(seconds=2))
        self.tick(self.start + timedelta(seconds=3))
        del plan
        self.tick(self.start + timedelta(seconds=7))
        self.tick(self.start + timedelta(seconds=8))
        reloaded = Automation.objects.get(trigger="after_command")
        self.assertEqual(reloaded.phase, "finishing")
        self.assertEqual(DeviceCommand.objects.filter(value=0).count(), 1)

    def test_request_retry_reuses_plan_even_after_completion(self):
        plan = self.plan(key="a" * 64)
        self.observe(plan.anchor_command, self.start + timedelta(seconds=2))
        self.tick(self.start + timedelta(seconds=7))
        plan.refresh_from_db()
        self.observe(plan.followup_command, self.start + timedelta(seconds=8))
        self.tick(self.start + timedelta(seconds=8))
        result = self.create_plan(key="a" * 64, at=self.start + timedelta(seconds=100))
        self.assertEqual(result["id"], str(plan.pk))
        self.assertEqual(result["phase"], "completed")
        self.assertEqual(DeviceCommand.objects.count(), 2)

    def test_coalesced_request_alias_does_not_restart_completed_plan(self):
        plan = self.plan(key="a" * 64)
        coalesced = self.create_plan(key="b" * 64)
        self.assertEqual(coalesced["id"], str(plan.pk))
        self.assertEqual(AutomationExecution.objects.count(), 2)
        with patch("django.utils.timezone.now", return_value=self.start):
            automations.cancel(self.user.pk, str(plan.pk))
        retry = self.create_plan(key="b" * 64)
        self.assertEqual(retry["phase"], "cancelled")
        self.assertEqual(DeviceCommand.objects.count(), 1)

    def test_changed_payload_with_same_execution_identity_fails_closed(self):
        self.plan(key="a" * 64)
        result = self.create_plan(data={**self.data, "duration_seconds": 10}, key="a" * 64)
        self.assertEqual(result["status"], "error")
        self.assertEqual(DeviceCommand.objects.count(), 1)

    def test_overlapping_contradictory_plan_rejected(self):
        self.plan()
        result = self.create_plan(data={**self.data, "initial_value": 0, "final_value": 1})
        self.assertEqual(result["status"], "error")
        self.assertEqual(DeviceCommand.objects.count(), 1)

    def test_cancel_before_dispatch_withdraws_initial_and_does_not_arm(self):
        plan = self.plan()
        self.assertEqual(automations.cancel(self.user.pk, str(plan.pk)), "Automation cancelled.")
        plan.refresh_from_db()
        self.assertEqual(plan.phase, "cancelled")
        plan.anchor_command.refresh_from_db()
        self.assertEqual(plan.anchor_command.status, "cancelled")
        self.tick(self.start + timedelta(seconds=100))
        self.assertIsNone(plan.followup_command_id)

    def test_cancel_armed_plan_prevents_followup(self):
        plan = self.plan()
        self.observe(plan.anchor_command, self.start + timedelta(seconds=2))
        self.tick(self.start + timedelta(seconds=3))
        automations.cancel(self.user.pk, str(plan.pk))
        self.tick(self.start + timedelta(seconds=8))
        plan.refresh_from_db()
        self.assertEqual(plan.phase, "cancelled")
        self.assertEqual(DeviceCommand.objects.count(), 1)

    def test_cancel_after_final_dispatch_withdraws_only_unclaimed_work(self):
        plan = self.plan()
        self.observe(plan.anchor_command, self.start + timedelta(seconds=2))
        self.tick(self.start + timedelta(seconds=7))
        plan.refresh_from_db()
        DeviceCommand.objects.filter(pk=plan.followup_command_id).update(status="claimed")
        result = json.loads(automations.cancel(self.user.pk, str(plan.pk)))
        self.assertEqual(result["in_flight_count"], 1)
        plan.followup_command.refresh_from_db()
        self.assertEqual(plan.followup_command.status, "claimed")
        self.assertEqual(self.create_plan()["status"], "error")

    def test_corrupt_plan_isolated_from_another_ready_plan(self):
        bad = self.plan()
        self.observe(bad.anchor_command, self.start + timedelta(seconds=2))
        Automation.objects.filter(pk=bad.pk).update(execution_payload=[])
        other = HomeDevice.objects.create(user=self.user, installation_id=self.install,
            node_id="456", name="Another switch", is_on=False, observed_at=self.start)
        good = self.plan(data={**self.data, "device_id": str(other.pk)})
        self.observe(good.anchor_command, self.start + timedelta(seconds=2))
        self.tick(self.start + timedelta(seconds=7))
        bad.refresh_from_db(); good.refresh_from_db()
        self.assertEqual(bad.failure_code, "invalid_timed_plan")
        self.assertEqual(good.phase, "finishing")

    def test_database_error_rolls_back_transition_for_retry(self):
        plan = self.plan()
        self.observe(plan.anchor_command, self.start + timedelta(seconds=2))
        with patch.object(AutomationEvent.objects, "create", side_effect=DatabaseError("test outage")):
            with self.assertRaises(DatabaseError):
                self.tick(self.start + timedelta(seconds=7))
        plan.refresh_from_db()
        self.assertEqual(plan.phase, "waiting")
        self.assertEqual(DeviceCommand.objects.count(), 1)
        self.tick(self.start + timedelta(seconds=7))
        self.assertEqual(DeviceCommand.objects.count(), 2)

    def test_corrupt_foreign_command_link_cannot_cancel_or_expose_other_home(self):
        plan = self.plan()
        other = get_user_model().objects.create_user("other-timed-user")
        device = HomeDevice.objects.create(user=other, installation_id=uuid4(), node_id="456", name="Private endpoint")
        foreign = DeviceCommand.objects.create(device=device, action="power", value=1,
            expires_at=self.start + timedelta(seconds=60))
        Automation.objects.filter(pk=plan.pk).update(anchor_command=foreign)
        plan.refresh_from_db()
        rendered = timed_actions.receipt(plan)
        self.assertNotIn("Private endpoint", rendered)
        automations.cancel(self.user.pk, str(plan.pk))
        foreign.refresh_from_db()
        self.assertEqual(foreign.status, "pending")

    def test_brightness_duration_preserves_requested_values(self):
        plan = self.plan(data={**self.data, "action": "brightness", "initial_value": 75, "final_value": 20})
        self.observe(plan.anchor_command, self.start + timedelta(seconds=2))
        self.tick(self.start + timedelta(seconds=7))
        plan.refresh_from_db()
        self.assertEqual((plan.followup_command.action, plan.followup_command.value), ("brightness", 20))

    def test_power_and_brightness_timers_cannot_overlap_on_same_endpoint(self):
        plan = self.plan()
        result = self.create_plan(data={**self.data, "action": "brightness",
                                      "initial_value": 75, "final_value": 20})
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["id"], str(plan.pk))
        self.assertEqual(Automation.objects.count(), 1)
        self.assertEqual(DeviceCommand.objects.count(), 1)

    def test_aware_utc_duration_crosses_dst_without_changing_elapsed_seconds(self):
        from datetime import datetime, timezone as utc
        instant = datetime(2026, 11, 1, 5, 59, 58, tzinfo=utc.utc)
        HomeDevice.objects.filter(pk=self.device.pk).update(last_seen_at=instant)
        plan = self.plan(at=instant)
        DeviceCommand.objects.filter(pk=plan.anchor_command_id).update(status="succeeded",
            claimed_at=instant, started_at=instant, observed_at=instant, observed_value=1)
        self.tick(instant)
        plan.refresh_from_db()
        self.assertEqual(plan.due_at - instant, timedelta(seconds=5))

    def test_authenticated_late_result_uses_report_age_and_terminal_replay_cannot_reanchor(self):
        plan = self.plan()
        self.client.force_login(self.user)
        token = "fixture-controller-" + "x" * 48
        MobileSession.objects.create(user=self.user, token_hash=hashlib.sha256(b"fixture-refresh").hexdigest(),
            auth_hash=self.user.get_session_auth_hash(), session_key=self.client.session.session_key,
            matter_installation_id=self.install, last_used_at=self.start,
            expires_at=self.start + timedelta(days=90))
        MatterController.objects.create(user=self.user, installation_id=self.install,
            token_hash=hashlib.sha256(token.encode()).hexdigest())
        DeviceCommand.objects.filter(pk=plan.anchor_command_id).update(status="claimed",
            claimed_at=self.start + timedelta(seconds=1))
        data = {"installation_id": str(self.install), "succeeded": True, "confirmed": True,
                "is_on": True, "report_age_seconds": 4, "command_age_seconds": 5}
        path = f"/design-preview/charm/devices/commands/{plan.anchor_command_id}/result/"
        with patch("django.utils.timezone.now", return_value=self.start + timedelta(seconds=6)):
            result = self.client.post(path, json.dumps(data), content_type="application/json",
                HTTP_X_CHARM_MATTER_TOKEN=token)
        self.assertEqual(result.status_code, 200)
        self.tick(self.start + timedelta(seconds=6))
        plan.refresh_from_db()
        expected = self.start + timedelta(seconds=7)
        self.assertEqual(plan.due_at, expected)
        with patch("django.utils.timezone.now", return_value=self.start + timedelta(seconds=7)):
            self.client.post(path, json.dumps({**data, "report_age_seconds": 0}),
                content_type="application/json", HTTP_X_CHARM_MATTER_TOKEN=token)
        self.tick(self.start + timedelta(seconds=7))
        plan.refresh_from_db()
        self.assertEqual(plan.due_at, expected)
        self.assertEqual(DeviceCommand.objects.filter(value=0).count(), 1)


class TimedConcurrencyTests(TimedFixture, TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_two_workers_queue_one_followup(self):
        result = self.create_plan()
        plan = Automation.objects.get(pk=result["id"])
        self.observe(plan.anchor_command, self.start + timedelta(seconds=2))
        barrier = Barrier(2)
        def run():
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                return timed_actions.progress(now=self.start + timedelta(seconds=7))
            finally:
                connection.close()
        with patch("django.utils.timezone.now", return_value=self.start + timedelta(seconds=7)), \
                ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: run(), range(2)))
        self.assertEqual(DeviceCommand.objects.filter(value=0).count(), 1)
        self.assertEqual(AutomationEvent.objects.filter(command__value=0).count(), 1)

    @skipUnlessDBFeature("has_select_for_update")
    def test_two_admissions_coalesce_same_plan_and_record_both_retry_keys(self):
        barrier = Barrier(2)
        def run(key):
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                return json.loads(timed_actions.create(self.user.pk, self.data, execution_key=key))
            finally:
                connection.close()
        with patch("django.utils.timezone.now", return_value=self.start), \
                ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, ["a" * 64, "b" * 64]))
        self.assertEqual(len({item["id"] for item in results}), 1)
        self.assertEqual(DeviceCommand.objects.count(), 1)
        self.assertEqual(AutomationExecution.objects.count(), 2)

    @skipUnlessDBFeature("has_select_for_update")
    def test_cancel_racing_worker_does_not_leave_unclaimed_final_executable(self):
        result = self.create_plan()
        plan = Automation.objects.get(pk=result["id"])
        self.observe(plan.anchor_command, self.start + timedelta(seconds=2))
        self.tick(self.start + timedelta(seconds=3))
        barrier = Barrier(2)
        def run(cancel):
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                return (automations.cancel(self.user.pk, str(plan.pk)) if cancel
                        else timed_actions.progress(now=self.start + timedelta(seconds=7)))
            finally:
                connection.close()
        with patch("django.utils.timezone.now", return_value=self.start + timedelta(seconds=7)), \
                ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(run, [True, False]))
        plan.refresh_from_db()
        self.assertEqual(plan.phase, "cancelled")
        self.assertFalse(DeviceCommand.objects.filter(value=0, status="pending").exists())
