"""Persistent human preferences reach both planning and independent action review."""
import json
from datetime import timedelta
from uuid import uuid4
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from .. import account_preferences, agent_memory, deepseek, home_assistant, home_tools, intent, recent_history
from ..models import (AccountMemoryEvent, Automation, AutomationEvent, Conversation,
                      HomeAssistantCommand, HomeAssistantConnection, HomeDevice, Message)
from .test_home_assistant import snapshot


@override_settings(HINDSIGHT_URL="")
class PreferenceIntegrationTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("preference-integration-owner")
        self.other = get_user_model().objects.create_user("preference-integration-other")
        self.now = timezone.now()
        self.online = HomeDevice.objects.create(user=self.owner, installation_id=uuid4(),
            node_id="1", name="Desk light", is_on=False, observed_at=self.now, last_seen_at=self.now)
        self.offline = HomeDevice.objects.create(user=self.owner, installation_id=uuid4(),
            node_id="2", name="Old light", last_seen_at=self.now - timedelta(hours=1))
        HomeDevice.objects.filter(pk=self.offline.pk).update(last_seen_at=self.now - timedelta(hours=1))
        account_preferences.save_preference(self.owner.pk, "target_resolution.light", "prefer_unique_online_match",
            evidence="For a generic light request, use the only online matching light.",
            category="target_resolution", source_id="explicit-fixture", source_at=self.now)
        account_preferences.save_preference(self.other.pk, "personal.private", "foreign-secret",
            evidence="My private fixture fact is foreign-secret.", source_id="other-fixture", source_at=self.now)
        self.conversation = Conversation.objects.create(user=self.owner, title="Fresh session")
        Message.objects.create(conversation=self.conversation, text="Turn on the light")

    def test_fresh_text_conversation_and_action_review_share_owned_preference(self):
        messages = deepseek.build_messages(self.conversation, "en")
        self.assertIn("prefer_unique_online_match", json.dumps(messages))
        self.assertNotIn("foreign-secret", json.dumps(messages))
        prepared, blocked = intent.prepare_review(self.owner.pk, messages, "control_home_device",
            json.dumps({"device_id": str(self.online.pk), "action": "power", "value": 1}))
        self.assertIsNone(blocked)
        payload = json.loads(prepared.messages[-1]["content"])
        self.assertEqual(payload["latest_user_request"], "Turn on the light")
        self.assertEqual(payload["saved_account_preferences"][0]["value"], "prefer_unique_online_match")
        rows = [dict(zip(payload["device_columns"], row)) for row in payload["owned_devices"]]
        self.assertTrue(next(row for row in rows if row["id"] == str(self.online.pk))["phone_online"])
        self.assertFalse(next(row for row in rows if row["id"] == str(self.offline.pk))["phone_online"])
        self.assertNotIn("foreign-secret", json.dumps(payload))

    def test_preference_does_not_replace_the_current_negation_or_status_question(self):
        context = [{"role": "user", "content": "Turn on the light"},
                   {"role": "assistant", "content": "Earlier conversation"},
                   {"role": "user", "content": "Do not turn it on. Is it offline?"}]
        prepared, blocked = intent.prepare_review(self.owner.pk, context, "control_home_device",
            json.dumps({"device_id": str(self.online.pk), "action": "power", "value": 1}))
        self.assertIsNone(blocked)
        payload = json.loads(prepared.messages[-1]["content"])
        self.assertEqual(payload["latest_user_request"], context[-1]["content"])
        self.assertEqual(payload["conversation_context"], context)
        self.assertEqual(payload["saved_account_preferences"][0]["value"], "prefer_unique_online_match")
        self.assertIn("never initiate an old action", prepared.messages[0]["content"])

    def ha(self):
        connection = HomeAssistantConnection.objects.create(user=self.owner, installation_id=uuid4(),
            instance_id="profile-fixture", name="Fixture home")
        home_assistant.apply_snapshot(connection, snapshot())
        return connection.entities.get(entity_id="light.desk")

    def test_mixed_schedule_review_includes_exact_ha_target_and_profile(self):
        entity = self.ha()
        actions = [{"tool": "control_home_device", "device_id": str(self.online.pk), "action": "power", "value": 0},
                   {"tool": "control_home_assistant_entity", "entity_id": str(entity.pk), "service": "turn_off", "data": {}}]
        prepared, blocked = intent.prepare_review(self.owner.pk,
            [{"role": "user", "content": "Turn both desk lights off in five minutes"}], "schedule_action",
            json.dumps({"title": "Fixture schedule", "actions": actions, "delay_seconds": 300}))
        self.assertIsNone(blocked)
        payload = json.loads(prepared.messages[-1]["content"])
        self.assertEqual(len(payload["proposed_arguments"]["actions"]), 2)
        self.assertEqual(payload["home_assistant_action_targets"][0]["entity_id"], entity.entity_id)
        rows = [dict(zip(payload["home_assistant_columns"], row)) for row in payload["home_assistant_entities"]]
        row = next(row for row in rows if row["id"] == str(entity.pk))
        self.assertTrue(row["bridge_online"])
        self.assertTrue(row["state_fresh"])

    def test_ha_observation_survives_action_history_and_automation_memory(self):
        entity = self.ha()
        started = self.now - timedelta(seconds=1)
        command = HomeAssistantCommand.objects.create(entity=entity, service="turn_on", status="observed",
            data={}, expires_at=self.now + timedelta(seconds=30), started_at=started, accepted_at=self.now,
            observed_at=self.now, observation={"entity_id": entity.entity_id, "state": "on", "attributes": {},
                                             "age_seconds": 0, "after_service": True})
        rule = Automation.objects.create(user=self.owner, title="Fixture", trigger="at_time")
        event = AutomationEvent.objects.create(automation=rule, title="Fixture", outcome="succeeded",
                                                home_assistant_command=command)
        self.assertTrue(agent_memory.enqueue_command(command))
        self.assertTrue(agent_memory.enqueue_automation_event(event))
        payload = json.loads(AccountMemoryEvent.objects.get(source_kind="ha_command").content)
        self.assertTrue(payload["reported_state_verified"])
        self.assertFalse(payload["physical_completion_verified"])
        automation = json.loads(AccountMemoryEvent.objects.get(source_kind="automation_event").content)
        self.assertEqual(automation["command_status"], "observed")
        self.assertEqual(automation["home_assistant_result"]["observation"]["state"], "on")
        history = json.loads(recent_history.recent_actions(self.owner.pk))
        row = next(row for row in history if row["type"] == "home_assistant_command")
        self.assertTrue(row["reported_state_verified"])
        self.assertEqual(row["reported_state"], "on")

    def test_house_overview_uses_owned_real_rooms_without_inventing_presence_or_systems(self):
        entity = self.ha()
        entity.area = "Reading room"
        entity.save(update_fields=["area"])
        foreign = HomeAssistantConnection.objects.create(user=self.other, installation_id=uuid4(),
            instance_id="private-house", name="Foreign private house")
        home_assistant.apply_snapshot(foreign, snapshot())
        overview = json.loads(home_tools.run_home_tool(self.owner.pk, "get_home_overview", "{}"))
        self.assertEqual({item["provider"] for item in overview["systems"]}, {"matter", "home_assistant"})
        room = next(item for item in overview["rooms"] if item["name"] == "Reading room")
        self.assertEqual(room["entities_by_domain"]["light"], 1)
        self.assertNotIn("Foreign private house", json.dumps(overview))
        self.assertNotIn("occupancy", overview)
        self.assertIn("not human presence", overview["state_source"])
        self.assertLessEqual(len(json.dumps(overview)), 3200)
