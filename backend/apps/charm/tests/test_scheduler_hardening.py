"""Durable dispatch, cancellation and receipt behavior without external I/O."""
import json
import threading
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import OperationalError, connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.accounts.models import BetaEnrollment
from .. import automations
from ..management.commands import run_automations
from ..models import (Automation, AutomationEvent, AutomationExecution, DeviceCommand,
                     EntityState, HomeDevice)


class SchedulerHardeningTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("scheduler-owner", email="scheduler@example.com")
        BetaEnrollment.objects.create(user=self.user, email=self.user.email, verified_at=timezone.now())
        self.now = timezone.now()
        self.device = HomeDevice.objects.create(
            user=self.user, installation_id=uuid4(), node_id="17", endpoint=1,
            name="Saved switch", supports_on_off=True, last_seen_at=self.now,
        )

    def rule(self, actions=None, **extra):
        return Automation.objects.create(user=self.user, title="Scheduled action",
            trigger=Automation.Trigger.AT_TIME, due_at=self.now - timedelta(seconds=1),
            actions=[] if actions is None else actions, **extra)

    def control(self, value=1):
        return {"tool": "control_home_device", "device_id": str(self.device.pk),
                "action": "power", "value": value}

    def command_event(self, rule, status, **extra):
        command = DeviceCommand.objects.create(device=self.device, action="power", value=1,
            status=status, expires_at=timezone.now() + timedelta(seconds=90), **extra)
        event = AutomationEvent.objects.create(automation=rule, title="Pending", command=command,
            pending=True, outcome=AutomationEvent.Outcome.COMMAND_PENDING)
        return command, event

    def test_corrupt_tool_types_do_not_starve_other_due_rules(self):
        bad = [self.rule([{"tool": tool}]) for tool in ([], {}, None, 7)]
        healthy = self.rule()
        with self.assertLogs("apps.charm.automations", level="WARNING"):
            self.assertEqual(automations.fire_due(now=self.now), 5)
        for rule in bad:
            rule.refresh_from_db()
            self.assertFalse(rule.enabled)
            self.assertEqual(rule.events.get().outcome, AutomationEvent.Outcome.PLAN_FAILED)
        self.assertEqual(healthy.events.get().outcome, AutomationEvent.Outcome.NOTIFICATION)
        self.assertEqual(automations.fire_due(now=self.now), 0)

    def test_executor_failure_rolls_back_partial_dispatch_and_is_auditable(self):
        bad = self.rule([{"tool": "notify_user", "message": "First action"}, self.control()])
        healthy = self.rule()
        def failed_executor(rule, action, now):
            automations._execute_matter_control(rule, action, now)
            raise RuntimeError("must-not-be-logged-sensitive-details")
        with patch.dict(automations.ACTION_EXECUTORS, control_home_device=failed_executor):
            with self.assertLogs("apps.charm.automations", level="WARNING") as logs:
                automations.fire_due(now=self.now)
        self.assertFalse(DeviceCommand.objects.exists())
        self.assertEqual(bad.events.count(), 1)
        self.assertEqual(bad.events.get().outcome, AutomationEvent.Outcome.PLAN_FAILED)
        self.assertEqual(healthy.events.count(), 1)
        self.assertNotIn("must-not-be-logged", " ".join(logs.output))

    def test_database_failure_preserves_retry_and_earlier_committed_rules(self):
        healthy = self.rule()
        healthy.due_at = self.now - timedelta(seconds=2)
        healthy.save(update_fields=["due_at"])
        retryable = self.rule([self.control()])
        def db_failure(rule, action, now):
            automations._execute_matter_control(rule, action, now)
            raise OperationalError("temporary database failure")
        with patch.dict(automations.ACTION_EXECUTORS, control_home_device=db_failure):
            with self.assertRaises(OperationalError):
                automations.fire_due(now=self.now)
        retryable.refresh_from_db()
        healthy.refresh_from_db()
        self.assertTrue(retryable.enabled)
        self.assertFalse(healthy.enabled)
        self.assertEqual(healthy.events.count(), 1)
        self.assertFalse(retryable.events.exists())
        self.assertFalse(DeviceCommand.objects.exists())
        self.assertEqual(automations.fire_due(now=self.now), 1)
        self.assertEqual(DeviceCommand.objects.count(), 1)
        self.assertEqual(healthy.events.count(), 1)

    def test_corrupt_watch_does_not_roll_back_report_or_other_watch(self):
        entity = automations.publish_entity(self.user.pk, "matter", "fixture", "Switch")
        automations.publish_state(entity, "power", "false", self.now - timedelta(seconds=2))
        fields = dict(user=self.user, trigger=Automation.Trigger.STATE_CHANGE,
                      entity=entity, state_key="power", match="equals", target_value="true")
        bad = Automation.objects.create(title="Broken watch", actions=[{"tool": []}], **fields)
        healthy = Automation.objects.create(title="Healthy watch", **fields)
        with self.assertLogs("apps.charm.automations", level="WARNING"):
            self.assertEqual(automations.publish_state(entity, "power", "true", self.now), 2)
        self.assertEqual(EntityState.objects.get(entity=entity, key="power").value, "true")
        bad.refresh_from_db()
        self.assertFalse(bad.enabled)
        self.assertEqual(bad.events.get().outcome, AutomationEvent.Outcome.PLAN_FAILED)
        self.assertEqual(healthy.events.get().outcome, AutomationEvent.Outcome.NOTIFICATION)

    def test_revoked_account_cannot_dispatch_saved_device_or_notification(self):
        rule = self.rule([self.control(), {"tool": "notify_user", "message": "Reminder"}])
        self.user.email = "changed@example.com"
        self.user.save(update_fields=["email"])
        self.assertEqual(automations.fire_due(now=self.now), 1)
        self.assertFalse(DeviceCommand.objects.exists())
        self.assertEqual(rule.events.get().outcome, AutomationEvent.Outcome.PLAN_FAILED)
        rule.refresh_from_db()
        self.assertFalse(rule.enabled)

    def test_succeeded_without_matching_observation_is_not_success(self):
        rule = self.rule(enabled=False)
        for value in (None, 0):
            with self.subTest(observed_value=value):
                command, event = self.command_event(rule, DeviceCommand.Status.SUCCEEDED,
                    observed_at=timezone.now() if value is not None else None, observed_value=value)
                automations.settle_pending_events()
                event.refresh_from_db()
                self.assertFalse(event.pending)
                self.assertEqual(event.outcome, AutomationEvent.Outcome.COMMAND_UNVERIFIED)
                self.assertNotIn("turned on", event.title)
                command.refresh_from_db()
                self.assertEqual(command.status, DeviceCommand.Status.SUCCEEDED)

    def test_matching_observation_settles_success(self):
        rule = self.rule(enabled=False)
        command, event = self.command_event(rule, DeviceCommand.Status.SUCCEEDED)
        command.started_at = command.created_at
        command.observed_at = timezone.now()
        command.observed_value = command.value
        command.save(update_fields=["started_at", "observed_at", "observed_value"])
        automations.settle_pending_events()
        event.refresh_from_db()
        self.assertEqual(event.outcome, AutomationEvent.Outcome.COMMAND_SUCCEEDED)
        self.assertIn("turned on", event.title)

    def test_cancel_retracts_pending_after_firing_and_settles_cancellation(self):
        rule = self.rule(enabled=False)
        command, event = self.command_event(rule, DeviceCommand.Status.PENDING)
        self.assertEqual(automations.cancel(self.user.pk, str(rule.pk)), "Automation cancelled.")
        command.refresh_from_db()
        self.assertEqual(command.status, DeviceCommand.Status.CANCELLED)
        automations.settle_pending_events()
        event.refresh_from_db()
        self.assertFalse(event.pending)
        self.assertEqual(event.outcome, AutomationEvent.Outcome.COMMAND_CANCELLED)

    def test_cancel_reports_dispatched_uncertainty_and_leaves_command_in_flight(self):
        rule = self.rule()
        pending, _ = self.command_event(rule, DeviceCommand.Status.PENDING)
        claimed, claimed_event = self.command_event(rule, DeviceCommand.Status.CLAIMED)
        accepted, _ = self.command_event(rule, DeviceCommand.Status.ACCEPTED)
        result = json.loads(automations.cancel(self.user.pk, str(rule.pk)))
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["in_flight_count"], 2)
        pending.refresh_from_db(); claimed.refresh_from_db(); accepted.refresh_from_db()
        self.assertEqual(pending.status, DeviceCommand.Status.CANCELLED)
        self.assertEqual(claimed.status, DeviceCommand.Status.CLAIMED)
        self.assertEqual(accepted.status, DeviceCommand.Status.ACCEPTED)
        automations.settle_pending_events()
        claimed_event.refresh_from_db()
        self.assertTrue(claimed_event.pending)
        rule.refresh_from_db()
        self.assertFalse(rule.enabled)

    def test_fired_live_commands_remain_discoverable_and_cancellable(self):
        rules = []
        for status in (DeviceCommand.Status.PENDING, DeviceCommand.Status.CLAIMED,
                       DeviceCommand.Status.ACCEPTED):
            rule = self.rule(enabled=False, last_fired_at=self.now)
            self.command_event(rule, status)
            rules.append(rule)
        terminal = self.rule(enabled=False, last_fired_at=self.now)
        self.command_event(terminal, DeviceCommand.Status.SUCCEEDED)
        expired = self.rule(enabled=False, last_fired_at=self.now)
        command, _ = self.command_event(expired, DeviceCommand.Status.PENDING)
        command.expires_at = self.now - timedelta(seconds=1)
        command.save(update_fields=["expires_at"])
        items = json.loads(automations.list_active(self.user.pk))["items"]
        self.assertEqual({item["id"] for item in items}, {str(rule.pk) for rule in rules})
        for item in items:
            self.assertFalse(item["enabled"])
            self.assertEqual(item["execution_state"], "fired")
            self.assertTrue(item["has_live_commands"])
        self.assertEqual(automations.cancel(self.user.pk, str(rules[0].pk)), "Automation cancelled.")
        for rule in rules[1:]:
            self.assertEqual(json.loads(automations.cancel(self.user.pk, str(rule.pk)))["in_flight_count"], 1)
        remaining = json.loads(automations.list_active(self.user.pk))["items"]
        self.assertEqual({item["id"] for item in remaining}, {str(rule.pk) for rule in rules[1:]})
        self.assertTrue(all(item["execution_state"] == "cancelled" for item in remaining))

    def test_foreign_only_live_command_does_not_make_inactive_rule_discoverable(self):
        other = get_user_model().objects.create_user("foreign-live-owner")
        device = HomeDevice.objects.create(user=other, installation_id=uuid4(), node_id="44",
            endpoint=1, name="Foreign live switch", last_seen_at=self.now)
        command = DeviceCommand.objects.create(device=device, action="power", value=1,
            expires_at=self.now + timedelta(seconds=90))
        rule = self.rule(enabled=False, last_fired_at=self.now)
        AutomationEvent.objects.create(automation=rule, title="Pending action", command=command,
            pending=True, outcome=AutomationEvent.Outcome.COMMAND_PENDING)
        self.assertEqual(json.loads(automations.list_active(self.user.pk))["items"], [])

    def test_disabled_timed_command_without_event_is_discoverable_and_withdrawn(self):
        command = DeviceCommand.objects.create(device=self.device, action="power", value=1,
            expires_at=self.now + timedelta(seconds=90))
        rule = Automation.objects.create(user=self.user, title="Cancelled timed plan",
            trigger=Automation.Trigger.AFTER_COMMAND, phase=Automation.Phase.CANCELLED,
            enabled=False, timed_device=self.device, timed_action="power", anchor_command=command)
        item = json.loads(automations.list_active(self.user.pk))["items"][0]
        self.assertEqual(item["id"], str(rule.pk))
        self.assertTrue(item["has_live_commands"])
        self.assertFalse(item["enabled"])
        self.assertEqual(automations.cancel(self.user.pk, str(rule.pk)), "Automation cancelled.")
        command.refresh_from_db()
        self.assertEqual(command.status, DeviceCommand.Status.CANCELLED)
        self.assertEqual(json.loads(automations.list_active(self.user.pk))["items"], [])

    def test_cancellation_cannot_reach_other_account(self):
        rule = self.rule()
        other = get_user_model().objects.create_user("other-scheduler")
        self.assertEqual(automations.cancel(other.pk, str(rule.pk)), "Active automation not found.")
        rule.refresh_from_db()
        self.assertTrue(rule.enabled)

    def test_cancel_does_not_rewrite_completed_timed_history(self):
        rule = Automation.objects.create(user=self.user, title="Finished timed action",
            trigger=Automation.Trigger.AFTER_COMMAND, phase=Automation.Phase.COMPLETED,
            enabled=False, timed_device=self.device, timed_action="power")
        self.assertEqual(automations.cancel(self.user.pk, str(rule.pk)), "Active automation not found.")
        rule.refresh_from_db()
        self.assertEqual(rule.phase, Automation.Phase.COMPLETED)

    def test_relative_execution_retry_reuses_original_deadline_after_it_passes(self):
        data = {"title": "Device timer", "delay_seconds": 5, "actions": [self.control(0)]}
        first = json.loads(automations.schedule_action(self.user.pk, data, "relative-request"))
        with patch("apps.charm.automations.timezone.now", return_value=self.now + timedelta(minutes=2)):
            retry = json.loads(automations.schedule_action(self.user.pk, data, "relative-request"))
        self.assertEqual(retry["status"], "already_exists")
        self.assertEqual(retry["id"], first["id"])
        self.assertEqual(retry["due_at"], first["due_at"])
        self.assertEqual(Automation.objects.count(), 1)

    def test_cancelled_execution_retry_reports_cancellation_without_reactivating(self):
        data = {"title": "Device timer", "delay_seconds": 5, "actions": [self.control(0)]}
        first = json.loads(automations.schedule_action(self.user.pk, data, "cancelled-request"))
        automations.cancel(self.user.pk, first["id"])
        retry = json.loads(automations.schedule_action(self.user.pk, data, "cancelled-request"))
        self.assertEqual(retry["status"], "already_exists")
        self.assertEqual(retry["id"], first["id"])
        self.assertEqual(retry["due_at"], first["due_at"])
        self.assertFalse(retry["enabled"])
        self.assertEqual(retry["execution_state"], "cancelled")
        self.assertIsNone(retry["last_fired_at"])
        self.assertEqual(automations.fire_due(now=self.now + timedelta(minutes=1)), 0)
        self.assertFalse(DeviceCommand.objects.exists())
        self.assertEqual(Automation.objects.count(), 1)

    def test_fired_execution_retry_reports_attempt_without_dispatching_again(self):
        data = {"title": "Reminder", "delay_seconds": 5,
                "actions": [{"tool": "notify_user", "message": "Reminder"}]}
        first = json.loads(automations.schedule_action(self.user.pk, data, "fired-request"))
        fired_at = self.now + timedelta(minutes=1)
        self.assertEqual(automations.fire_due(now=fired_at), 1)
        retry = json.loads(automations.schedule_action(self.user.pk, data, "fired-request"))
        self.assertEqual(retry["id"], first["id"])
        self.assertFalse(retry["enabled"])
        self.assertEqual(retry["execution_state"], "fired")
        self.assertEqual(retry["last_fired_at"], fired_at.isoformat())
        self.assertEqual(retry["due_at"], first["due_at"])
        self.assertEqual(automations.fire_due(now=fired_at), 0)
        self.assertEqual(AutomationEvent.objects.count(), 1)
        self.assertFalse(DeviceCommand.objects.exists())

    def test_disabled_unfired_execution_retry_reports_inactive(self):
        data = {"title": "Reminder", "trigger": "at_time", "delay_seconds": 5}
        first = json.loads(automations.create(self.user.pk, data, "disabled-request"))
        Automation.objects.filter(pk=first["id"]).update(enabled=False)
        retry = json.loads(automations.create(self.user.pk, data, "disabled-request"))
        self.assertEqual(retry["id"], first["id"])
        self.assertFalse(retry["enabled"])
        self.assertEqual(retry["execution_state"], "inactive")
        self.assertIsNone(retry["last_fired_at"])
        self.assertEqual(Automation.objects.count(), 1)

    def test_absolute_execution_retry_reuses_elapsed_deadline(self):
        data = {"title": "Reminder", "trigger": "at_time",
                "due_at": (self.now + timedelta(minutes=1)).isoformat()}
        first = json.loads(automations.create(self.user.pk, data, "absolute-request"))
        with patch("apps.charm.automations.timezone.now", return_value=self.now + timedelta(hours=1)):
            retry = json.loads(automations.create(self.user.pk, data, "absolute-request"))
            fresh = automations.create(self.user.pk, data)
        self.assertEqual(retry["id"], first["id"])
        self.assertEqual(retry["due_at"], first["due_at"])
        self.assertIn("future", fresh)
        self.assertEqual(Automation.objects.count(), 1)

    def test_same_execution_key_with_different_payload_fails_closed(self):
        data = {"title": "Device timer", "delay_seconds": 5, "actions": [self.control(0)]}
        automations.schedule_action(self.user.pk, data, "bound-request")
        result = json.loads(automations.schedule_action(self.user.pk,
            {**data, "delay_seconds": 6}, "bound-request"))
        self.assertEqual(result["status"], "error")
        self.assertEqual(Automation.objects.count(), 1)

    def test_mutable_device_label_does_not_change_execution_payload(self):
        data = {"title": "Device timer", "delay_seconds": 5, "actions": [self.control(0)]}
        first = json.loads(automations.schedule_action(self.user.pk, data, "label-request"))
        self.device.name = "Renamed switch"
        self.device.save(update_fields=["name"])
        retry = json.loads(automations.schedule_action(self.user.pk, data, "label-request"))
        self.assertEqual(retry["id"], first["id"])
        self.assertEqual(retry["status"], "already_exists")

    def test_coalesced_watch_request_remains_bound_after_cancellation(self):
        entity = automations.publish_entity(self.user.pk, "matter", "watch-fixture", "Switch")
        automations.publish_state(entity, "power", "false", self.now)
        data = {"title": "First watch", "trigger": "state_change", "entity_id": str(entity.pk),
                "state_key": "power", "match": "equals", "target_value": "true"}
        first = json.loads(automations.create(self.user.pk, data, "first-watch"))
        coalesced = {**data, "title": "Another description"}
        second = json.loads(automations.create(self.user.pk, coalesced, "coalesced-watch"))
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(second["status"], "already_exists")
        self.assertTrue(second["enabled"])
        self.assertEqual(second["execution_state"], "watching")
        self.assertEqual(AutomationExecution.objects.count(), 2)
        automations.cancel(self.user.pk, first["id"])
        retry = json.loads(automations.create(self.user.pk, coalesced, "coalesced-watch"))
        self.assertEqual(retry["id"], first["id"])
        self.assertEqual(retry["status"], "already_exists")
        self.assertFalse(retry["enabled"])
        self.assertEqual(retry["execution_state"], "cancelled")
        self.assertEqual(Automation.objects.count(), 1)
        self.assertFalse(Automation.objects.get().enabled)

    def test_deleted_request_identity_cannot_create_another_schedule(self):
        data = {"title": "Reminder", "delay_seconds": 5,
                "actions": [{"tool": "notify_user", "message": "Reminder"}]}
        first = json.loads(automations.schedule_action(self.user.pk, data, "deleted-request"))
        Automation.objects.get(pk=first["id"]).delete()
        retry = json.loads(automations.schedule_action(self.user.pk, data, "deleted-request"))
        self.assertEqual(retry["status"], "error")
        self.assertFalse(Automation.objects.exists())
        self.assertEqual(AutomationExecution.objects.count(), 1)
        self.assertIsNone(AutomationExecution.objects.get().automation_id)

    def test_active_timed_plan_exposes_countdown_and_command_progress(self):
        initial = DeviceCommand.objects.create(device=self.device, action="power", value=1,
            expires_at=self.now + timedelta(seconds=90))
        rule = Automation.objects.create(user=self.user, title="Timed switch",
            trigger=Automation.Trigger.AFTER_COMMAND, phase=Automation.Phase.WAITING,
            timed_device=self.device, timed_action="power", duration_seconds=5,
            anchor_command=initial)
        item = json.loads(automations.list_active(self.user.pk))["items"][0]
        self.assertEqual(item["phase"], "waiting")
        self.assertEqual(item["duration_seconds"], 5)
        self.assertFalse(item["countdown_started"])
        self.assertIsNone(item["due_at"])
        self.assertIsNone(item["anchor_observed_at"])
        self.assertEqual(item["initial_status"], "queued")
        self.assertIsNone(item["final_status"])

        observed_at = initial.created_at + timedelta(seconds=1)
        initial.status = DeviceCommand.Status.SUCCEEDED
        initial.observed_at = observed_at
        initial.observed_value = 1
        initial.save(update_fields=["status", "observed_at", "observed_value"])
        rule.phase = Automation.Phase.ARMED
        rule.anchor_observed_at = observed_at
        rule.due_at = observed_at + timedelta(seconds=5)
        rule.save(update_fields=["phase", "anchor_observed_at", "due_at"])
        item = json.loads(automations.list_active(self.user.pk))["items"][0]
        self.assertEqual(item["phase"], "armed")
        self.assertTrue(item["countdown_started"])
        self.assertEqual(item["anchor_observed_at"], observed_at.isoformat())
        self.assertEqual(item["due_at"], rule.due_at.isoformat())
        self.assertEqual(item["initial_status"], "observed")

        final = DeviceCommand.objects.create(device=self.device, action="power", value=0,
            expires_at=self.now + timedelta(seconds=90))
        rule.phase = Automation.Phase.FINISHING
        rule.followup_command = final
        rule.save(update_fields=["phase", "followup_command"])
        item = json.loads(automations.list_active(self.user.pk))["items"][0]
        self.assertEqual(item["phase"], "finishing")
        self.assertEqual(item["initial_status"], "observed")
        self.assertEqual(item["final_status"], "queued")

    def test_history_and_delivery_report_timed_failure_and_account_scope(self):
        rule = Automation.objects.create(user=self.user, title="Timed switch",
            trigger=Automation.Trigger.AFTER_COMMAND, phase=Automation.Phase.FAILED,
            failure_code="initial_observation_unverified", enabled=False,
            timed_device=self.device, timed_action="power", duration_seconds=5)
        event = AutomationEvent.objects.create(automation=rule, title="Timed plan failed",
            outcome=AutomationEvent.Outcome.PLAN_FAILED)
        history = json.loads(automations.list_history(self.user.pk))["items"][0]
        delivery = json.loads(automations.get_alert_delivery(self.user.pk, str(event.pk)))
        for receipt in (history, delivery):
            self.assertEqual(receipt["plan_phase"], "failed")
            self.assertEqual(receipt["failure_code"], "initial_observation_unverified")
            self.assertFalse(receipt["enabled"])
            self.assertEqual(receipt["execution_state"], "inactive")
            self.assertEqual(receipt["outcome"], AutomationEvent.Outcome.PLAN_FAILED)
        other = get_user_model().objects.create_user("private-history-reader")
        self.assertEqual(json.loads(automations.list_history(other.pk))["items"], [])
        self.assertIn("error", json.loads(automations.get_alert_delivery(other.pk, str(event.pk))))

    def test_foreign_command_link_cannot_be_cancelled_expired_or_disclosed(self):
        other = get_user_model().objects.create_user("private-command-owner")
        foreign_device = HomeDevice.objects.create(user=other, installation_id=uuid4(),
            node_id="19", endpoint=1, name="Private foreign switch", supports_on_off=True,
            last_seen_at=self.now)
        foreign = DeviceCommand.objects.create(device=foreign_device, action="power", value=1,
            expires_at=self.now - timedelta(seconds=1))
        rule = self.rule()
        event = AutomationEvent.objects.create(automation=rule, title="Pending action",
            command=foreign, pending=True, outcome=AutomationEvent.Outcome.COMMAND_PENDING)
        self.assertEqual(automations.cancel(self.user.pk, str(rule.pk)), "Automation cancelled.")
        foreign.refresh_from_db()
        self.assertEqual(foreign.status, DeviceCommand.Status.PENDING)
        automations.settle_pending_events(now=self.now)
        foreign.refresh_from_db()
        event.refresh_from_db()
        self.assertEqual(foreign.status, DeviceCommand.Status.PENDING)
        self.assertEqual(event.outcome, AutomationEvent.Outcome.PLAN_FAILED)
        for receipt in (automations.list_history(self.user.pk),
                        automations.get_alert_delivery(self.user.pk, str(event.pk))):
            self.assertNotIn(foreign_device.name, receipt)
            self.assertNotIn(str(foreign.pk), receipt)
        self.assertIsNone(json.loads(automations.get_alert_delivery(self.user.pk,
                                                                 str(event.pk)))["command_status"])

        rule.trigger = Automation.Trigger.AFTER_COMMAND
        rule.phase = Automation.Phase.WAITING
        rule.enabled = True
        rule.anchor_command = foreign
        rule.save(update_fields=["trigger", "phase", "enabled", "anchor_command"])
        receipt = automations.list_active(self.user.pk)
        self.assertEqual(json.loads(receipt)["items"][0]["initial_status"], "unavailable")
        self.assertNotIn(foreign_device.name, receipt)
        self.assertNotIn(str(foreign.pk), receipt)

    def test_inconsistent_foreign_alias_fails_closed(self):
        other = get_user_model().objects.create_user("foreign-alias-owner")
        foreign = Automation.objects.create(user=other, title="Other private rule", trigger="at_time",
                                             due_at=self.now + timedelta(hours=1))
        AutomationExecution.objects.create(user=self.user, execution_key="foreign-alias",
                                           automation=foreign, payload={})
        result = automations.create(self.user.pk, {"title": "Reminder", "trigger": "at_time",
            "delay_seconds": 5}, "foreign-alias")
        self.assertEqual(json.loads(result)["status"], "error")
        self.assertNotIn(str(foreign.pk), result)

    def test_timed_tool_routes_server_execution_key(self):
        data = {"title": "Timed switch", "device_id": str(self.device.pk), "action": "power",
                "initial_value": 1, "final_value": 0, "duration_seconds": 5}
        with patch("apps.charm.timed_actions.create", return_value='{"status":"created"}') as create:
            automations.run_tool(self.user.pk, "execute_timed_action", json.dumps(data), "server-request")
        create.assert_called_once_with(self.user.pk, data, "server-request")

    def test_worker_retries_database_failure_without_logging_connection_details(self):
        stop = threading.Event()
        attempts = 0
        def iteration():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OperationalError("private-connection")
            stop.set()
            return 0
        with patch.object(run_automations.threading, "Event", return_value=stop), \
             patch.object(run_automations, "close_old_connections"), \
             patch.object(run_automations.signal, "signal"), \
             patch.object(run_automations.signal, "getsignal"), \
             patch.object(stop, "wait", return_value=False), \
             patch.object(run_automations, "fire_due", side_effect=iteration) as fire:
            with self.assertLogs(run_automations.logger, level="WARNING") as logs:
                run_automations.Command().handle(once=False, poll_interval=1.0)
        self.assertEqual(fire.call_count, 2)
        self.assertNotIn("private-connection", " ".join(logs.output))

    def test_worker_processing_time_does_not_extend_the_one_second_cadence(self):
        for elapsed, expected_wait in ((0.4, 0.6), (1.5, 0)):
            with self.subTest(elapsed=elapsed):
                stop = threading.Event()
                def iteration():
                    stop.set()
                    return 0
                with patch.object(run_automations.threading, "Event", return_value=stop), \
                     patch.object(run_automations, "close_old_connections"), \
                     patch.object(run_automations.signal, "signal"), \
                     patch.object(run_automations.signal, "getsignal"), \
                     patch.object(run_automations, "monotonic", side_effect=[10, 10 + elapsed]), \
                     patch.object(stop, "wait", return_value=False) as wait, \
                     patch.object(run_automations, "fire_due", side_effect=iteration):
                    run_automations.Command().handle(once=False, poll_interval=1.0)
                self.assertAlmostEqual(wait.call_args.args[0], expected_wait)

    def test_receipt_batch_does_not_load_owners_and_devices_for_each_event(self):
        rule = self.rule()
        events = [self.command_event(rule, DeviceCommand.Status.FAILED)[1] for _ in range(5)]
        with CaptureQueriesContext(connection) as queries:
            automations.settle_pending_events(now=self.now)
        reads = [query for query in queries if query["sql"].lstrip().upper().startswith("SELECT")]
        # Fetch the batch and its ownership/device context together. Preserve
        # one fresh command read per receipt so concurrent results stay honest.
        self.assertLessEqual(len(reads), len(events) + 1)
        for event in events:
            event.refresh_from_db()
            self.assertFalse(event.pending)
            self.assertEqual(event.outcome, AutomationEvent.Outcome.COMMAND_FAILED)

    def test_contended_candidate_refill_has_a_bounded_read_and_row_budget(self):
        for index in range(10):
            owner = get_user_model().objects.create_user(f"busy-scheduler-{index}")
            Automation.objects.create(user=owner, title="Busy home", trigger="at_time",
                due_at=self.now - timedelta(seconds=10 - index))
        skipped = set()
        seen = []
        with CaptureQueriesContext(connection) as queries:
            for identifier, user_id in automations._dispatch_candidates(
                    Automation.objects.filter(enabled=True).order_by("due_at", "pk"), 2, skipped):
                seen.append(identifier)
                skipped.add(user_id)
        self.assertEqual(len(queries), 2)
        self.assertEqual(len(seen), 4)
        self.assertEqual(len(set(seen)), 4)
        self.assertEqual(Automation.objects.filter(enabled=True).count(), 10)
