"""Real account, scheduler and Matter-report behavior for proactive alerts."""
import json
import hashlib
from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from .. import automations
from .. import deepseek
from ..models import Automation, AutomationEvent, DeviceCommand, HomeDevice, IntegrationEntity
from apps.accounts.models import BetaEnrollment, MatterController, MobileSession


class AutomationTests(TestCase):
    def setUp(self):
        interpretation = patch("apps.charm.deepseek.review_mutation",
                               side_effect=lambda user, context, call, *_, **_kwargs: (call, None, None))
        interpretation.start()
        self.addCleanup(interpretation.stop)
        self.user = get_user_model().objects.create_user("auto-owner", email="owner@example.com")
        BetaEnrollment.objects.create(user=self.user, email=self.user.email, verified_at=timezone.now())
        self.other = get_user_model().objects.create_user("auto-other", email="other@example.com")
        self.install = uuid4()
        self.client.force_login(self.user)
        self.controller_token = "automation-controller-token-" + "x" * 48
        MobileSession.objects.create(
            user=self.user, token_hash=hashlib.sha256(b"automation-refresh").hexdigest(),
            auth_hash=self.user.get_session_auth_hash(), session_key=self.client.session.session_key,
            matter_installation_id=self.install,
            last_used_at=timezone.now(), expires_at=timezone.now() + timedelta(days=90),
        )
        MatterController.objects.create(
            user=self.user, installation_id=self.install,
            token_hash=hashlib.sha256(self.controller_token.encode()).hexdigest(),
        )
        access = patch("apps.charm.views.has_charm_access", return_value=True)
        access.start()
        self.addCleanup(access.stop)

    def sync(self, power, age=0, attributes=None):
        return self.client.post("/design-preview/charm/devices/sync/", json.dumps({
            "installation_id": str(self.install),
            "lights": [{"node_id": "12345", "endpoint": 1, "name": "Hall light",
                        "is_on": power, "brightness": None,
                        "observation_source": "matter",
                        "report_age_seconds": age if power is not None else None,
                        "attributes": attributes or []}],
        }), content_type="application/json", HTTP_X_CHARM_MATTER_TOKEN=self.controller_token)

    def test_time_reminder_fires_once_and_only_owner_sees_it(self):
        due = timezone.now() + timedelta(minutes=3)
        result = json.loads(automations.create(self.user.pk, {
            "title": "Wake me", "trigger": "at_time", "due_at": due.isoformat(),
        }))
        self.assertEqual(result["status"], "created")
        self.assertEqual(automations.fire_due(now=due - timedelta(seconds=1)), 0)
        self.assertEqual(automations.fire_due(now=due + timedelta(seconds=1)), 1)
        self.assertEqual(automations.fire_due(now=due + timedelta(seconds=2)), 0)
        self.assertEqual(AutomationEvent.objects.count(), 1)
        self.assertEqual(len(self.client.get("/design-preview/charm/automations/events/").json()["events"]), 1)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get("/design-preview/charm/automations/events/").json()["events"], [])

    def test_agent_tool_creates_lists_and_cancels_reminder(self):
        due = timezone.now() + timedelta(hours=1)
        created = json.loads(deepseek.run_agent_tool(self.user.pk, {
            "function": {"name": "create_automation", "arguments": json.dumps({
                "title": "Wake up", "trigger": "at_time", "due_at": due.isoformat(),
            })},
        }))
        self.assertEqual(created["status"], "created")
        listed = json.loads(deepseek.run_agent_tool(self.user.pk, {
            "function": {"name": "list_automations", "arguments": "{}"},
        }))
        self.assertEqual(listed["items"][0]["id"], created["id"])
        cancelled = deepseek.run_agent_tool(self.user.pk, {
            "function": {"name": "cancel_automation", "arguments": json.dumps({
                "automation_id": created["id"],
            })},
        })
        self.assertEqual(cancelled, "Automation cancelled.")
        self.assertEqual(automations.fire_due(now=due + timedelta(seconds=1)), 0)

    def test_schedule_tool_accepts_a_relative_reminder(self):
        created = json.loads(automations.run_tool(self.user.pk, "schedule_action", json.dumps({
            "title": "Call my sister", "delay_seconds": 300,
            "actions": [{"tool": "notify_user", "message": "Call my sister"}],
        })))
        self.assertEqual(created["status"], "created")
        due = datetime.fromisoformat(created["due_at"])
        self.assertEqual(automations.fire_due(now=due - timedelta(seconds=1)), 0)
        self.assertEqual(automations.fire_due(now=due), 1)
        self.assertEqual(AutomationEvent.objects.get().title, "Call my sister")

    def test_preview_validates_without_activating_a_schedule(self):
        preview = json.loads(automations.run_tool(self.user.pk, "preview_automation", json.dumps({
            "title": "Call my sister", "trigger": "at_time", "delay_seconds": 300,
            "actions": [{"tool": "notify_user", "message": "Call my sister"}],
        })))
        self.assertEqual(preview["status"], "valid_preview")
        self.assertFalse(preview["active"])
        self.assertEqual(Automation.objects.count(), 0)

    def test_state_watch_is_idempotent_for_same_trigger_and_actions(self):
        self.sync(False)
        entity = IntegrationEntity.objects.get(user=self.user, provider="matter")
        proposal = {"title": "Tell me when the hall light turns on",
                    "trigger": "state_change", "entity_id": str(entity.pk),
                    "state_key": "matter.6.0", "match": "equals", "target_value": "true"}
        first = json.loads(automations.create(self.user.pk, proposal))
        second = json.loads(automations.create(self.user.pk, {
            **proposal, "title": "Watch for somebody switching on the hall light"}))
        self.assertEqual(first["status"], "created")
        self.assertEqual(second["status"], "already_exists")
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(second["title"], proposal["title"])
        self.assertTrue(second["enabled"])
        self.assertEqual(second["execution_state"], "watching")
        self.assertEqual(Automation.objects.filter(user=self.user, enabled=True).count(), 1)

    def test_automation_listing_is_paginated_valid_json(self):
        for index in range(18):
            Automation.objects.create(user=self.user, title=f"Reminder {index}",
                                      trigger=Automation.Trigger.AT_TIME,
                                      due_at=timezone.now() + timedelta(hours=index + 1))
        found = []
        offset = 0
        while True:
            raw = automations.list_active(self.user.pk, offset)
            self.assertLessEqual(len(raw), automations.MAX_LIST_RESULT)
            page = json.loads(raw)
            found.extend(item["id"] for item in page["items"])
            if page["next_offset"] is None:
                break
            self.assertGreater(page["next_offset"], offset)
            offset = page["next_offset"]
        self.assertEqual(len(found), 18)
        self.assertEqual(len(set(found)), 18)

    def test_scheduled_device_action_waits_for_confirmed_result(self):
        self.assertEqual(self.sync(False).status_code, 200)
        device = HomeDevice.objects.get(user=self.user)
        created = json.loads(automations.run_tool(self.user.pk, "schedule_action", json.dumps({
            "title": "Turn on the hall light", "delay_seconds": 300,
            "actions": [{"tool": "control_home_device", "device_id": str(device.pk),
                         "action": "power", "value": 1}],
        })))
        self.assertEqual(created["status"], "created")
        due = datetime.fromisoformat(created["due_at"])
        self.assertEqual(automations.fire_due(now=due - timedelta(seconds=1)), 0)
        self.assertFalse(DeviceCommand.objects.exists())
        self.assertEqual(automations.fire_due(now=due), 1)
        self.assertEqual(automations.fire_due(now=due), 0)
        self.assertEqual(DeviceCommand.objects.count(), 1)
        self.assertEqual(AutomationEvent.objects.count(), 1)
        self.assertTrue(AutomationEvent.objects.get().pending)
        self.assertEqual(self.client.get("/design-preview/charm/automations/events/").json()["events"], [])
        command = DeviceCommand.objects.get()
        self.assertEqual(self.sync(False).json()["commands"][0]["id"], str(command.pk))
        result = self.client.post(
            f"/design-preview/charm/devices/commands/{command.pk}/result/",
            json.dumps({"installation_id": str(self.install), "succeeded": True,
                        "confirmed": True, "report_age_seconds": 0,
                        "is_on": True, "brightness": None}),
            content_type="application/json", HTTP_X_CHARM_MATTER_TOKEN=self.controller_token,
        )
        self.assertEqual(result.json()["status"], "succeeded")
        automations.fire_due(now=due + timedelta(seconds=1))
        self.assertIn("turned on", AutomationEvent.objects.get().title)
        self.assertFalse(AutomationEvent.objects.get().pending)
        history = json.loads(automations.run_tool(self.user.pk, "list_automation_history", "{}"))
        self.assertEqual(history["items"][0]["outcome"], "command_succeeded")
        self.assertEqual(history["items"][0]["command_status"], "succeeded")
        self.assertEqual(json.loads(automations.list_history(self.other.pk))["items"], [])

    def test_scheduled_device_action_expires_when_controller_is_offline(self):
        self.sync(False)
        device = HomeDevice.objects.get(user=self.user)
        created = json.loads(automations.schedule_action(self.user.pk, {
            "title": "Turn on the hall light", "delay_seconds": 300,
            "actions": [{"tool": "control_home_device", "device_id": str(device.pk),
                         "action": "power", "value": 1}],
        }))
        due = datetime.fromisoformat(created["due_at"])
        automations.fire_due(now=due)
        automations.fire_due(now=due + timedelta(seconds=91))
        command = DeviceCommand.objects.get()
        self.assertEqual(command.status, DeviceCommand.Status.EXPIRED)
        self.assertIn("controller did not respond", AutomationEvent.objects.get().title)
        self.assertEqual(AutomationEvent.objects.count(), 1)

    def test_accepted_device_action_stays_pending_until_observed_or_expired(self):
        self.sync(False)
        device = HomeDevice.objects.get(user=self.user)
        created = json.loads(automations.schedule_action(self.user.pk, {
            "title": "Turn on hall", "delay_seconds": 300,
            "actions": [{"tool": "control_home_device", "device_id": str(device.pk),
                         "action": "power", "value": 1}],
        }))
        due = datetime.fromisoformat(created["due_at"])
        automations.fire_due(now=due)
        command = DeviceCommand.objects.get()
        self.assertEqual(self.sync(False).json()["commands"][0]["id"], str(command.pk))
        accepted = self.client.post(
            f"/design-preview/charm/devices/commands/{command.pk}/result/",
            json.dumps({"installation_id": str(self.install), "succeeded": True,
                        "confirmed": False}), content_type="application/json",
            HTTP_X_CHARM_MATTER_TOKEN=self.controller_token,
        )
        self.assertEqual(accepted.json()["status"], DeviceCommand.Status.ACCEPTED)
        automations.fire_due(now=due + timedelta(seconds=1))
        self.assertTrue(AutomationEvent.objects.get().pending)
        automations.fire_due(now=due + timedelta(seconds=91))
        event = AutomationEvent.objects.get()
        self.assertFalse(event.pending)
        self.assertEqual(event.outcome, "command_expired")

    def test_older_unsettled_commands_do_not_block_ready_events(self):
        device = HomeDevice.objects.create(
            user=self.user, installation_id=self.install, node_id="888",
            name="Hall light", last_seen_at=timezone.now(),
        )
        rule = Automation.objects.create(user=self.user, title="Hall alert",
            trigger=Automation.Trigger.AT_TIME,
            due_at=timezone.now() + timedelta(hours=1))
        for _ in range(12):
            waiting = DeviceCommand.objects.create(device=device, action="power", value=1,
                expires_at=timezone.now() + timedelta(hours=1))
            AutomationEvent.objects.create(automation=rule, title="Waiting",
                command=waiting, pending=True, outcome="command_pending")
        done = DeviceCommand.objects.create(device=device, action="power", value=1,
            status=DeviceCommand.Status.FAILED,
            expires_at=timezone.now() + timedelta(hours=1))
        ready = AutomationEvent.objects.create(automation=rule, title="Ready",
            command=done, pending=True, outcome="command_pending")
        automations.settle_pending_events(limit=5)
        ready.refresh_from_db()
        self.assertFalse(ready.pending)
        self.assertEqual(ready.outcome, "command_failed")

    def test_scheduled_action_is_scoped_and_can_be_cancelled(self):
        self.sync(False)
        device = HomeDevice.objects.get(user=self.user)
        data = {"title": "Turn on the hall light", "delay_seconds": 300,
                "actions": [{"tool": "control_home_device", "device_id": str(device.pk),
                             "action": "power", "value": 1}]}
        self.assertIn("not found", automations.schedule_action(self.other.pk, data))
        self.assertIn("not connected", automations.schedule_action(self.user.pk, {
            "title": "Wake up", "delay_seconds": 300,
            "actions": [{"tool": "speak_house_audio", "message": "Wake up"}],
        }))
        created = json.loads(automations.schedule_action(self.user.pk, data))
        listed = json.loads(automations.list_active(self.user.pk))
        self.assertEqual(listed["items"][0]["actions"][0]["tool"], "control_home_device")
        self.assertEqual(listed["items"][0]["actions"][0]["device_id"], str(device.pk))
        self.assertEqual(automations.cancel(self.user.pk, created["id"]), "Automation cancelled.")
        automations.fire_due(now=datetime.fromisoformat(created["due_at"]))
        self.assertFalse(DeviceCommand.objects.exists())

    def test_state_trigger_can_run_multiple_registered_actions(self):
        self.sync(False)
        device = HomeDevice.objects.get(user=self.user)
        entity = IntegrationEntity.objects.get(user=self.user, provider="matter")
        created = json.loads(automations.create(self.user.pk, {
            "title": "Hall arrival routine", "trigger": "state_change",
            "entity_id": str(entity.pk), "state_key": "matter.6.0",
            "match": "equals", "target_value": "true",
            "actions": [
                {"tool": "notify_user", "message": "Hall light turned on"},
                {"tool": "control_home_device", "device_id": str(device.pk),
                 "action": "power", "value": 0},
            ],
        }))
        self.assertEqual(len(created["actions"]), 2)
        self.assertEqual(self.sync(True).status_code, 200)
        self.assertEqual(DeviceCommand.objects.count(), 1)
        self.assertEqual(AutomationEvent.objects.filter(pending=False).count(), 1)
        self.assertEqual(AutomationEvent.objects.filter(pending=True).count(), 1)
        self.assertEqual(self.sync(True).status_code, 200)
        self.assertEqual(DeviceCommand.objects.count(), 1)

    def test_action_plan_rejects_other_accounts_and_unregistered_tools(self):
        self.sync(False)
        device = HomeDevice.objects.get(user=self.user)
        for actions in (
            [{"tool": "control_home_device", "device_id": str(device.pk),
              "action": "power", "value": 1}],
            [{"tool": "speak_house_audio", "message": "Wake up"}],
        ):
            result = automations.schedule_action(self.other.pk, {
                "title": "Morning", "delay_seconds": 60, "actions": actions,
            })
            self.assertFalse(result.startswith("{"))

    @patch("apps.charm.deepseek.stream_completion")
    def test_agent_can_reason_then_schedule_from_the_toolset(self, provider):
        schedule = {"title": "Call my sister", "delay_seconds": 180,
                    "actions": [{"tool": "notify_user", "message": "Call my sister"}]}
        provider.side_effect = [
            iter([{"type": "tool_calls", "calls": [{"id": "list", "type": "function",
                  "function": {"name": "list_automations", "arguments": "{}"}}],
                  "usage": (10, 2), "reasoning_content": "check for a duplicate"}]),
            iter([{"type": "tool_calls", "calls": [{"id": "schedule", "type": "function",
                  "function": {"name": "schedule_action", "arguments": json.dumps(schedule)}}],
                  "usage": (10, 2), "reasoning_content": "schedule the reminder"}]),
            iter([{"type": "complete", "completion": deepseek.Completion(
                "I'll remind you in three minutes.", 12, 5)}]),
        ]
        reply = list(deepseek.stream_agent_completion(
            [{"role": "user", "content": "Remind me to call my sister in three minutes"}],
            200, user_id=self.user.pk))
        text = reply[-1]["completion"].text
        self.assertTrue(text.startswith("I saved Call my sister."))
        self.assertIn("The saved deadline was", text)
        self.assertIn("saving it does not verify that its actions ran.", text)
        self.assertEqual(Automation.objects.filter(user=self.user, enabled=True).count(), 1)
        tools = provider.call_args_list[0].kwargs["tools"]
        self.assertIn("schedule_action", {item["function"]["name"] for item in tools})

    @patch("apps.charm.house_context.snapshot_for_turn", return_value="")
    @patch("apps.charm.deepseek.stream_completion")
    def test_agent_must_read_active_rules_before_it_can_create_a_watch(self, provider, _snapshot):
        self.sync(False)
        entity = IntegrationEntity.objects.get(user=self.user, provider="matter")

        def call(identifier, name, arguments=None):
            return {"id": identifier, "type": "function", "function": {
                "name": name, "arguments": json.dumps(arguments or {})}}

        create = call("create_1", "create_automation", {
            "title": "Tell me if the hall light turns on", "trigger": "state_change",
            "entity_id": str(entity.pk), "state_key": "matter.6.0",
            "match": "equals", "target_value": "true",
        })
        provider.side_effect = [iter([{
            "type": "tool_calls", "calls": [create], "usage": (10, 3),
            "reasoning_content": "check existing rules",
        }]), iter([{
            "type": "tool_calls", "calls": [call("list_1", "list_automations")],
            "usage": (10, 3), "reasoning_content": "find active rules",
        }]), iter([{
            "type": "tool_calls", "calls": [call("states_1", "list_available_states")],
            "usage": (10, 3), "reasoning_content": "find the exact state",
        }]), iter([{
            "type": "tool_calls", "calls": [create], "usage": (10, 3),
            "reasoning_content": "now create",
        }]), iter([{"type": "complete", "completion": deepseek.Completion(
            "I'll watch for the hall light turning on.", 10, 8)}])]
        result = list(deepseek.stream_agent_completion(
            [{"role": "user", "content": "Tell me if the hall light turns on"}],
            200, user_id=self.user.pk))
        self.assertEqual(result[-1]["completion"].text,
                         "I saved Tell me if the hall light turns on. The watch remains enabled "
                         "and depends on ongoing integration updates.")
        self.assertEqual(Automation.objects.filter(user=self.user, enabled=True).count(), 1)
        first_result = next(item["content"] for item in provider.call_args_list[1].args[0]
                            if item.get("role") == "tool" and item.get("tool_call_id") == "create_1")
        self.assertIn("Inspect active rules", first_result)
        fourth_result = [item["content"] for item in provider.call_args_list[4].args[0]
                         if item.get("role") == "tool" and item.get("tool_call_id") == "create_1"][-1]
        self.assertIn('"status": "created"', fourth_result)

    @patch("apps.charm.deepseek.stream_completion")
    def test_agent_can_restate_existing_watch_without_creating_another(self, provider):
        self.sync(False)
        rule = self.watch()
        provider.side_effect = [iter([{"type": "tool_calls", "calls": [{
            "id": "list_rules", "type": "function", "function": {
                "name": "list_automations", "arguments": "{}"}}],
            "usage": (10, 3), "reasoning_content": "compare the requested event",
        }]), iter([{"type": "complete", "completion": deepseek.Completion(
            "I'm already watching for the hall light turning on.", 14, 7)}])]
        result = list(deepseek.stream_agent_completion(
            [{"role": "user", "content": "Watch if someone turns on the hall light"}],
            200, user_id=self.user.pk))
        self.assertEqual(result[-1]["completion"].text,
                         "I'm already watching for the hall light turning on.")
        listed = json.loads(provider.call_args_list[1].args[0][-1]["content"])
        self.assertEqual(listed["items"][0]["id"], rule["id"])
        self.assertEqual(listed["items"][0]["entity_id"],
                         str(IntegrationEntity.objects.get(user=self.user, provider="matter").pk))
        self.assertEqual(Automation.objects.filter(user=self.user, enabled=True).count(), 1)

    def watch(self, key="matter.6.0", value="true"):
        entity = IntegrationEntity.objects.get(user=self.user, provider="matter")
        return json.loads(automations.create(self.user.pk, {
            "title": "Hall state changed", "trigger": "state_change",
            "entity_id": str(entity.pk), "state_key": key,
            "match": "equals", "target_value": value,
        }))

    def test_device_watch_requires_a_new_transition_not_a_repeat_report(self):
        self.assertEqual(self.sync(False).status_code, 200)
        rule = self.watch()
        self.assertEqual(rule["status"], "created")
        self.assertEqual(self.sync(False).status_code, 200)
        self.assertEqual(self.sync(True).status_code, 200)
        self.assertEqual(self.sync(True).status_code, 200)
        self.assertEqual(AutomationEvent.objects.count(), 1)
        self.assertEqual(self.sync(False).status_code, 200)
        self.assertEqual(self.sync(True).status_code, 200)
        self.assertEqual(AutomationEvent.objects.count(), 2)

    def test_cancel_stops_future_events(self):
        self.sync(False)
        rule = self.watch()
        self.assertEqual(automations.cancel(self.user.pk, rule["id"]), "Automation cancelled.")
        self.sync(True)
        self.assertEqual(AutomationEvent.objects.count(), 0)

    def test_unsupported_or_unscoped_rules_are_rejected(self):
        self.sync(False)
        self.assertIn("offset", automations.create(self.user.pk, {
            "title": "Wake", "trigger": "at_time", "due_at": "2026-09-29T08:00:00",
        }))
        self.assertIn("not found", automations.create(self.other.pk, {
            "title": "Watch", "trigger": "state_change",
            "entity_id": str(IntegrationEntity.objects.get().pk),
            "state_key": "matter.6.0", "match": "equals", "target_value": "true",
        }))
        self.assertIn("Unsupported", automations.create(self.user.pk, {
            "title": "Every event", "trigger": "all_events",
        }))

    def test_acknowledgement_is_account_scoped(self):
        self.sync(False)
        rule = self.watch()
        self.sync(True)
        event = AutomationEvent.objects.get()
        self.client.force_login(self.other)
        response = self.client.post("/design-preview/charm/automations/events/acknowledge/",
                                    json.dumps({"ids": [str(event.pk)]}), content_type="application/json")
        self.assertEqual(response.json()["acknowledged"], 0)
        self.client.force_login(self.user)
        response = self.client.post("/design-preview/charm/automations/events/acknowledge/",
                                    json.dumps({"ids": [str(event.pk)]}), content_type="application/json")
        self.assertEqual(response.json()["acknowledged"], 1)
        self.assertEqual(self.client.get("/design-preview/charm/automations/events/").json()["events"], [])
        self.assertFalse(Automation.objects.get(pk=rule["id"]).due_at)

    def test_event_pages_and_receipts_do_not_hide_unscheduled_alerts(self):
        rule = Automation.objects.create(user=self.user, title="Reminder",
            trigger=Automation.Trigger.AT_TIME,
            due_at=timezone.now() + timedelta(hours=1))
        for index in range(35):
            AutomationEvent.objects.create(automation=rule, title=f"Reminder {index}")
        first = self.client.get("/design-preview/charm/automations/events/").json()
        self.assertEqual(len(first["events"]), 30)
        self.assertIsNotNone(first["next_cursor"])
        second = self.client.get("/design-preview/charm/automations/events/",
                                 {"cursor": first["next_cursor"]}).json()
        self.assertEqual(len(second["events"]), 5)
        self.assertIsNone(second["next_cursor"])
        ids = {item["id"] for item in first["events"] + second["events"]}
        self.assertEqual(len(ids), 35)
        event_id = first["events"][0]["id"]
        event = AutomationEvent.objects.get(pk=event_id)
        self.assertIsNotNone(event.offered_at)
        self.assertIsNone(event.notification_scheduled_at)
        self.assertIsNone(event.read_at)
        delivery = json.loads(automations.get_alert_delivery(self.user.pk, event_id))
        self.assertIsNone(delivery["shown_or_spoken_confirmed"])
        self.assertIsNone(delivery["notification_scheduled_at"])
        self.assertIn("error", json.loads(automations.get_alert_delivery(self.other.pk, event_id)))
        scheduled = self.client.post("/design-preview/charm/automations/events/receipt/",
            json.dumps({"ids": [event_id], "stage": "notification_scheduled"}),
            content_type="application/json")
        self.assertEqual(scheduled.json()["notification_scheduled"], 1)
        event.refresh_from_db()
        self.assertIsNotNone(event.notification_scheduled_at)
        self.assertIsNone(event.read_at)
        self.client.force_login(self.other)
        denied = self.client.post("/design-preview/charm/automations/events/receipt/",
            json.dumps({"ids": [event_id], "stage": "acknowledged"}),
            content_type="application/json")
        self.assertEqual(denied.json()["acknowledged"], 0)
        self.client.force_login(self.user)
        accepted = self.client.post("/design-preview/charm/automations/events/receipt/",
            json.dumps({"ids": [event_id], "stage": "acknowledged"}),
            content_type="application/json")
        self.assertEqual(accepted.json()["acknowledged"], 1)
        self.assertEqual(self.client.get("/design-preview/charm/automations/events/",
                                         {"limit": "invalid"}).status_code, 400)

    def test_automation_history_reaches_older_events(self):
        rule = Automation.objects.create(user=self.user, title="Reminder",
            trigger=Automation.Trigger.AT_TIME,
            due_at=timezone.now() + timedelta(hours=1))
        for index in range(25):
            AutomationEvent.objects.create(automation=rule, title=f"Reminder {index}")
        page = json.loads(automations.list_history(self.user.pk, offset=24))
        self.assertEqual(len(page["items"]), 1)
        self.assertEqual(page["items"][0]["title"], "Reminder 0")
        self.assertEqual(page["items"][0]["outcome"], "notification")
        self.assertEqual(page["items"][0]["delivery"], "queued")

    def test_any_integration_can_publish_and_watch_state(self):
        entity = automations.publish_entity(self.user.pk, "future-system", "door-1", "Front door", "sensor")
        now = timezone.now()
        self.assertEqual(automations.publish_state(entity, "contact", "closed", now), 0)
        available = json.loads(automations.list_available_states(self.user.pk))
        self.assertEqual(available["items"][0]["states"][0]["key"], "contact")
        rule = json.loads(automations.create(self.user.pk, {
            "title": "Door opened", "trigger": "state_change", "entity_id": str(entity.pk),
            "state_key": "contact", "match": "equals", "target_value": "open",
        }))
        self.assertEqual(rule["status"], "created")
        self.assertEqual(automations.publish_state(entity, "contact", "open", now + timedelta(seconds=1)), 1)
        self.assertEqual(automations.publish_state(entity, "contact", "closed", now), 0)
        self.assertEqual(AutomationEvent.objects.count(), 1)

    def test_entity_state_and_capabilities_do_not_hide_unobserved_matter_command(self):
        self.sync(False)
        entity = IntegrationEntity.objects.get(user=self.user, provider="matter")
        state = json.loads(automations.get_entity_state(self.user.pk,
            str(entity.pk), "matter.6.0"))
        self.assertEqual(state["status"], "fresh")
        self.assertEqual(state["current_value"], "false")
        device = HomeDevice.objects.get(user=self.user)
        command = DeviceCommand.objects.create(device=device, action="power", value=1,
            expires_at=timezone.now() + timedelta(minutes=2))
        state = json.loads(automations.get_entity_state(self.user.pk,
            str(entity.pk), "matter.6.0"))
        self.assertEqual(state["status"], "unverified_after_command")
        self.assertIsNone(state["current_value"])
        self.assertEqual(state["latest_unverified_command"]["id"], str(command.pk))
        capabilities = json.loads(automations.list_entity_capabilities(self.user.pk,
            str(entity.pk)))
        self.assertEqual(capabilities["reported_states"][0]["status"],
                         "unverified_after_command")
        self.assertEqual(capabilities["actions"][0]["action"], "power")
        self.assertTrue(capabilities["actions"][0]["requires_paired_controller_online"])
        self.assertIn("error", json.loads(automations.list_entity_capabilities(
            self.other.pk, str(entity.pk))))
        self.sync(True)
        state = json.loads(automations.get_entity_state(self.user.pk,
            str(entity.pk), "matter.6.0"))
        self.assertEqual(state["status"], "fresh")
        self.assertEqual(state["current_value"], "true")

    def test_unconnected_integration_has_observable_states_but_no_actions(self):
        entity = automations.publish_entity(self.user.pk, "future-system", "door-1",
                                           "Front door", "sensor")
        automations.publish_state(entity, "contact", "closed", timezone.now())
        capabilities = json.loads(automations.list_entity_capabilities(self.user.pk,
            str(entity.pk)))
        self.assertEqual(capabilities["reported_states"][0]["key"], "contact")
        self.assertEqual(capabilities["actions"], [])

    def test_matter_attribute_report_can_be_watched_without_power_rule(self):
        report = [{"cluster_id": 69, "attribute_id": 0, "value": "false", "report_age_seconds": 0}]
        self.assertEqual(self.sync(None, attributes=report).status_code, 200)
        self.assertEqual(self.watch("matter.69.0", "true")["status"], "created")
        report[0]["value"] = "true"
        self.assertEqual(self.sync(None, attributes=report).status_code, 200)
        self.assertEqual(AutomationEvent.objects.count(), 1)

    def test_agent_can_find_and_cancel_watch_from_plain_language(self):
        self.sync(False)
        rule = self.watch()
        calls = [
            {"id": "find_watch", "type": "function", "function": {
                "name": "list_automations", "arguments": "{}"}},
            {"id": "stop_watch", "type": "function", "function": {
                "name": "cancel_automation", "arguments": json.dumps({
                    "automation_id": rule["id"],
                })}},
        ]
        with patch("apps.charm.deepseek.stream_completion") as provider:
            provider.side_effect = [
                iter([{"type": "tool_calls", "calls": [calls[0]], "usage": (10, 2),
                       "reasoning_content": ""}]),
                iter([{"type": "tool_calls", "calls": [calls[1]], "usage": (15, 2),
                       "reasoning_content": ""}]),
                iter([{"type": "complete", "completion": deepseek.Completion(
                    "I stopped watching the hall state.", 20, 8)}]),
            ]
            response = list(deepseek.stream_agent_completion(
                [{"role": "user", "content": "Stop watching the hall state"}],
                100, user_id=self.user.pk))
        self.assertEqual(response[-1]["completion"].text,
                         "I cancelled the automation.")
        self.assertFalse(Automation.objects.get(pk=rule["id"]).enabled)
        find_result = next(message["content"] for message in provider.call_args_list[1].args[0]
                           if message.get("tool_call_id") == "find_watch")
        self.assertIn(rule["id"], find_result)
        self.assertEqual(provider.call_args_list[2].args[0][-1]["content"],
                         "Automation cancelled.")
