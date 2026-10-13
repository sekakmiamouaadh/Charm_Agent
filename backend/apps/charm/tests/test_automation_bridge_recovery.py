"""A temporary target-bridge outage must not erase a recurring watch."""
import json
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from .. import automations, home_assistant as ha
from ..models import (Automation, AutomationEvent, DeviceCommand,
                      HomeAssistantCommand, HomeAssistantConnection, HomeDevice)
from .test_home_assistant import snapshot


class AutomationBridgeRecoveryTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("bridge-recovery-owner")
        access = patch("apps.charm.deepseek.account_access_allowed", return_value=True)
        access.start()
        self.addCleanup(access.stop)
        self.now = timezone.now()
        self.connection = HomeAssistantConnection.objects.create(user=self.user,
            installation_id=uuid4(), instance_id="bridge-recovery", name="Fixture home")
        ha.apply_snapshot(self.connection, snapshot())
        self.target = self.connection.entities.get(entity_id="light.desk")
        self.device = HomeDevice.objects.create(user=self.user, installation_id=uuid4(),
            node_id="241", endpoint=1, name="Fixture Matter target", supports_on_off=True,
            last_seen_at=self.now)
        self.source = automations.publish_entity(self.user.pk, "matter", "fixture-source", "Fixture sensor")
        automations.publish_state(self.source, "power", "false", self.now - timedelta(seconds=1))
        self.actions = [
            {"tool": "notify_user", "message": "Fixture alert"},
            {"tool": "control_home_device", "device_id": str(self.device.pk), "action": "power", "value": 1},
            {"tool": "control_home_assistant_entity", "entity_id": str(self.target.pk),
             "service": "turn_on", "data": {}},
        ]

    def watch(self):
        result = json.loads(automations.create(self.user.pk, {
            "title": "Fixture recovery watch", "trigger": "state_change",
            "entity_id": str(self.source.pk), "state_key": "power", "match": "equals",
            "target_value": "true", "actions": self.actions}))
        return Automation.objects.get(pk=result["id"])

    def offline(self):
        self.connection.last_seen_at = self.now - timedelta(minutes=2)
        self.connection.save(update_fields=["last_seen_at"])

    def test_offline_attempt_is_atomic_and_watch_recovers_only_on_new_transition(self):
        rule = self.watch()
        self.offline()
        with self.assertLogs("apps.charm.automations", level="WARNING"):
            self.assertEqual(automations.publish_state(self.source, "power", "true", self.now), 1)
        rule.refresh_from_db()
        self.assertTrue(rule.enabled)
        self.assertFalse(DeviceCommand.objects.exists())
        self.assertFalse(HomeAssistantCommand.objects.exists())
        self.assertEqual(rule.events.get().outcome, AutomationEvent.Outcome.PLAN_FAILED)
        self.assertIn("home bridge is offline", rule.events.get().title)

        # Returning online, worker ticks, and duplicate reports do not replay
        # an action whose triggering moment has already passed.
        resumed_at = self.now + timedelta(seconds=12)
        self.connection.last_seen_at = resumed_at
        self.connection.save(update_fields=["last_seen_at"])
        with patch("apps.charm.automations.timezone.now", return_value=resumed_at):
            self.assertEqual(automations.fire_due(now=resumed_at), 0)
            self.assertEqual(automations.publish_state(self.source, "power", "true", resumed_at), 0)
            self.assertFalse(DeviceCommand.objects.exists())
            self.assertFalse(HomeAssistantCommand.objects.exists())
        reset_at = resumed_at + timedelta(milliseconds=500)
        with patch("apps.charm.automations.timezone.now", return_value=reset_at):
            automations.publish_state(self.source, "power", "false", reset_at)
        triggered_at = resumed_at + timedelta(seconds=1)
        with patch("apps.charm.automations.timezone.now", return_value=triggered_at):
            self.assertEqual(automations.publish_state(self.source, "power", "true", triggered_at), 1)
        self.assertEqual(DeviceCommand.objects.count(), 1)
        self.assertEqual(HomeAssistantCommand.objects.count(), 1)
        self.assertEqual(rule.events.filter(outcome="notification").count(), 1)
        self.assertEqual(rule.events.filter(pending=True).count(), 2)
        rule.refresh_from_db()
        self.assertTrue(rule.enabled)

    def test_offline_one_shot_schedule_reports_failure_without_later_replay(self):
        result = json.loads(automations.schedule_action(self.user.pk, {
            "title": "Fixture one-shot", "delay_seconds": 5, "actions": self.actions}))
        rule = Automation.objects.get(pk=result["id"])
        self.offline()
        with self.assertLogs("apps.charm.automations", level="WARNING"):
            self.assertEqual(automations.fire_due(now=rule.due_at), 1)
        rule.refresh_from_db()
        self.assertFalse(rule.enabled)
        self.assertIn("home bridge is offline", rule.events.get().title)
        self.assertFalse(DeviceCommand.objects.exists())
        self.assertFalse(HomeAssistantCommand.objects.exists())
        self.connection.last_seen_at = timezone.now()
        self.connection.save(update_fields=["last_seen_at"])
        self.assertEqual(automations.fire_due(now=rule.due_at + timedelta(seconds=1)), 0)
        self.assertEqual(rule.events.count(), 1)

    def test_permanently_invalid_target_still_disables_watch(self):
        rule = self.watch()
        self.target.disabled = True
        self.target.save(update_fields=["disabled"])
        with self.assertLogs("apps.charm.automations", level="WARNING"):
            automations.publish_state(self.source, "power", "true", self.now)
        rule.refresh_from_db()
        self.assertFalse(rule.enabled)
        self.assertFalse(DeviceCommand.objects.exists())
        self.assertFalse(HomeAssistantCommand.objects.exists())
        self.assertEqual(rule.events.get().outcome, AutomationEvent.Outcome.PLAN_FAILED)

    def test_offline_first_action_does_not_hide_invalid_later_action(self):
        rule = self.watch()
        rule.actions = [self.actions[-1], {"tool": "unsupported_fixture_action"}]
        rule.save(update_fields=["actions"])
        self.offline()
        with self.assertLogs("apps.charm.automations", level="WARNING"):
            automations.publish_state(self.source, "power", "true", self.now)
        rule.refresh_from_db()
        self.assertFalse(rule.enabled)
        self.assertNotIn("Watch remains active", rule.events.get().title)
        self.assertFalse(DeviceCommand.objects.exists())
        self.assertFalse(HomeAssistantCommand.objects.exists())

    def test_bridge_loss_during_execution_rolls_back_earlier_actions(self):
        rule = self.watch()
        # The preceding notification and Matter command have already been
        # written inside the transaction when the target bridge is lost.
        def lost_bridge(*args):
            self.assertTrue(DeviceCommand.objects.exists())
            self.assertTrue(AutomationEvent.objects.filter(outcome="notification").exists())
            raise automations.HomeBridgeUnavailable
        with patch.dict(automations.ACTION_EXECUTORS, control_home_assistant_entity=lost_bridge):
            with self.assertLogs("apps.charm.automations", level="WARNING"):
                automations.publish_state(self.source, "power", "true", self.now)
        rule.refresh_from_db()
        self.assertTrue(rule.enabled)
        self.assertEqual(rule.events.count(), 1)
        self.assertEqual(rule.events.get().outcome, AutomationEvent.Outcome.PLAN_FAILED)
        self.assertFalse(DeviceCommand.objects.exists())
        self.assertFalse(HomeAssistantCommand.objects.exists())
