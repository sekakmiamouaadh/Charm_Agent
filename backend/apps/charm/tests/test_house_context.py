"""Initial household discovery saves model hops while retaining all authority."""
from datetime import timedelta
import json
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounts.models import BetaEnrollment
from .. import deepseek, house_context
from ..models import Automation, DeviceCommand, HomeAssistantCommand, HomeAssistantConnection, HomeAssistantEntity, HomeDevice


@override_settings(HINDSIGHT_URL="")
class HouseContextTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("house-snapshot-owner", email="snapshot@example.com")
        BetaEnrollment.objects.create(user=self.user, email=self.user.email, verified_at=timezone.now())
        self.connection = HomeAssistantConnection.objects.create(user=self.user,
            installation_id=uuid4(), instance_id="fixture", name="Fixture server", last_seen_at=timezone.now(),
            services={"light": {"turn_on": {"target": True, "fields": {"brightness_pct": {"required": False,
                "selector": {"number": {"min": 0, "max": 100}}}}},
                "turn_off": {"target": True, "fields": {}}, "untargeted": {"target": False, "fields": {}}}})
        self.entity = HomeAssistantEntity.objects.create(connection=self.connection,
            entity_id="light.fixture", name="Fixture light", domain="light", state="on",
            attributes={"brightness": 128}, observed_at=timezone.now())
        self.matter = HomeDevice.objects.create(user=self.user, installation_id=uuid4(),
            node_id="1", name="Desk lamp", is_on=False, observed_at=timezone.now())

    def snapshot(self, **kwargs):
        return json.loads(house_context.snapshot_for_turn(self.user.pk, **kwargs))

    def test_fresh_owned_reports_and_advertised_schemas_share_one_snapshot(self):
        other = get_user_model().objects.create_user("house-snapshot-foreign")
        HomeDevice.objects.create(user=other, installation_id=uuid4(), node_id="2", name="Secret lamp")
        snapshot = self.snapshot()
        self.assertEqual(snapshot["source"], "account_owned_backend_reports")
        self.assertFalse(snapshot["partial"])
        self.assertTrue(snapshot["matter"]["complete"])
        self.assertTrue(snapshot["home_assistant"]["complete"])
        self.assertEqual([item["id"] for item in snapshot["matter"]["items"]], [str(self.matter.pk)])
        item = snapshot["home_assistant"]["items"][0]
        self.assertEqual(item["id"], str(self.entity.pk))
        self.assertTrue(item["state_fresh"])
        self.assertEqual(item["attributes"]["brightness"], 128)
        schemas = snapshot["service_groups"][item["service_group"]]
        self.assertTrue(schemas["complete"])
        self.assertEqual(set(schemas["schemas"]), {"turn_on", "turn_off"})
        self.assertNotIn("Secret", json.dumps(snapshot))

    def test_new_command_invalidates_pre_command_state_without_a_bridge_request(self):
        HomeAssistantCommand.objects.create(entity=self.entity, service="turn_off", status="queued",
            expires_at=timezone.now() + timedelta(seconds=60))
        DeviceCommand.objects.create(device=self.matter, action="power", value=1,
            status=DeviceCommand.Status.ACCEPTED, accepted_at=timezone.now(), claimed_at=timezone.now(),
            expires_at=timezone.now() + timedelta(seconds=60))
        snapshot = self.snapshot()
        ha = snapshot["home_assistant"]["items"][0]
        self.assertFalse(ha["state_fresh"])
        self.assertEqual(ha["state"], "unknown")
        self.assertNotIn("attributes", ha)
        matter = snapshot["matter"]["items"][0]
        self.assertFalse(matter["state_fresh"])
        self.assertEqual(matter["power"], "unknown")

    def test_offline_or_future_bridge_observation_cannot_be_used_as_fresh_state(self):
        for observed, seen in ((timezone.now() - timedelta(minutes=2), timezone.now()),
                               (timezone.now(), timezone.now() - timedelta(minutes=2)),
                               (timezone.now() + timedelta(minutes=2), timezone.now()),
                               (timezone.now(), timezone.now() + timedelta(minutes=2))):
            HomeAssistantEntity.objects.filter(pk=self.entity.pk).update(observed_at=observed)
            HomeAssistantConnection.objects.filter(pk=self.connection.pk).update(last_seen_at=seen)
            item = self.snapshot()["home_assistant"]["items"][0]
            self.assertFalse(item["state_fresh"])
            self.assertEqual(item["state"], "unknown")

    def test_large_inventory_is_partial_and_large_schemas_remain_explicitly_missing(self):
        for index in range(house_context.ENTITY_LIMIT):
            HomeAssistantEntity.objects.create(connection=self.connection, entity_id=f"light.fixture{index}",
                name=f"Fixture light {index}", domain="light", state="off", observed_at=timezone.now())
        services = self.connection.services
        services["light"]["oversized"] = {"target": True, "fields": {"huge": {"description": "x" * 3000}}}
        HomeAssistantConnection.objects.filter(pk=self.connection.pk).update(services=services)
        snapshot = self.snapshot()
        self.assertTrue(snapshot["partial"])
        self.assertFalse(snapshot["home_assistant"]["complete"])
        self.assertEqual(snapshot["home_assistant"]["total"], house_context.ENTITY_LIMIT + 1)
        self.assertEqual(len(snapshot["home_assistant"]["items"]), house_context.ENTITY_LIMIT)
        group = next(iter(snapshot["service_groups"].values()))
        self.assertFalse(group["complete"])
        self.assertNotIn("oversized", group["schemas"])

    def test_size_budget_never_truncates_json_or_claims_a_complete_omitted_inventory(self):
        for index in range(8):
            HomeAssistantEntity.objects.create(connection=self.connection, entity_id=f"light.long{index}",
                name="n" * 190, area="a" * 190, domain="light", state="off", observed_at=timezone.now())
        value = house_context.snapshot_for_turn(self.user.pk, max_chars=2000)
        self.assertLessEqual(len(value), 2000)
        snapshot = json.loads(value)
        self.assertTrue(snapshot["partial"])
        self.assertFalse(snapshot["home_assistant"]["complete"])

    def test_snapshot_query_count_does_not_grow_per_entity_or_repeat_shared_schemas(self):
        for index in range(house_context.ENTITY_LIMIT - 1):
            HomeAssistantEntity.objects.create(connection=self.connection, entity_id=f"light.shared{index}",
                name=f"Light {index}", domain="light", state="off", observed_at=timezone.now())
        with self.assertNumQueries(8):
            snapshot = self.snapshot()
        self.assertEqual(len(snapshot["home_assistant"]["items"]), house_context.ENTITY_LIMIT)
        self.assertEqual(len(snapshot["service_groups"]), 1)

    def test_large_sensor_inventory_does_not_displace_controls_or_hide_domain_completeness(self):
        for index in range(30):
            HomeAssistantEntity.objects.create(connection=self.connection, entity_id=f"sensor.reading{index}",
                name=f"Sensor {index}", domain="sensor", state="0", observed_at=timezone.now())
        tv = HomeAssistantEntity.objects.create(connection=self.connection, entity_id="media_player.tv",
            name="TV", domain="media_player", state="off", observed_at=timezone.now())
        snapshot = self.snapshot()
        ha = snapshot["home_assistant"]
        self.assertFalse(ha["complete"])
        self.assertTrue(ha["domain_inventory_complete"])
        self.assertEqual([item["id"] for item in ha["items"][:2]], [str(self.entity.pk), str(tv.pk)])
        self.assertEqual(ha["domain_inventory"]["light"], {"total": 1, "included": 1, "complete": True})
        self.assertEqual(ha["domain_inventory"]["media_player"], {"total": 1, "included": 1, "complete": True})
        self.assertEqual(ha["domain_inventory"]["sensor"], {"total": 30, "included": 14, "complete": False})

    def test_domain_metadata_is_bounded_and_never_claims_an_omitted_domain_is_absent(self):
        for index in range(40):
            HomeAssistantEntity.objects.create(connection=self.connection, entity_id=f"domain{index}.fixture",
                name="Fixture", domain=f"domain{index}", state="unknown")
        text = house_context.snapshot_for_turn(self.user.pk, max_chars=2000)
        self.assertLessEqual(len(text), 2000)
        self.assertFalse(json.loads(text)["home_assistant"]["domain_inventory_complete"])

    def test_active_rule_context_is_owned_complete_and_carries_actual_timing_and_actions(self):
        other = get_user_model().objects.create_user("foreign-rule-owner")
        Automation.objects.create(user=other, title="Foreign rule", trigger="at_time",
                                  due_at=timezone.now() + timedelta(minutes=1))
        rule = Automation.objects.create(user=self.user, title="Owned schedule", trigger="at_time",
            due_at=timezone.now() + timedelta(minutes=2), actions=[{
                "tool": "control_home_assistant_entity", "entity_id": str(self.entity.pk),
                "service": "turn_off", "data": {}}])
        snapshot = self.snapshot()
        rules = snapshot["active_automations"]
        self.assertTrue(rules["complete"])
        self.assertEqual([item["id"] for item in rules["items"]], [str(rule.pk)])
        self.assertEqual(rules["items"][0]["actions"], rule.actions)
        self.assertEqual(rules["items"][0]["due_at"], rule.due_at.isoformat())
        self.assertNotIn("Foreign rule", json.dumps(snapshot))

    def test_partial_or_oversized_rule_listing_cannot_certify_complete_discovery(self):
        for index in range(7):
            Automation.objects.create(user=self.user, title=f"Schedule {index}", trigger="at_time",
                                      due_at=timezone.now() + timedelta(minutes=1))
        self.assertFalse(self.snapshot()["active_automations"]["complete"])
        for page in ({"error": "One item exceeds the page limit.", "next_offset": None},
                     {"items": [{"title": "x" * 20000}], "next_offset": None}):
            with patch("apps.charm.automations.list_active", return_value=json.dumps(page)):
                rules = self.snapshot()["active_automations"]
            self.assertFalse(rules["complete"])
            self.assertEqual(rules["items"], [])

    def test_large_service_catalog_cannot_crowd_out_complete_active_rules(self):
        rule = Automation.objects.create(user=self.user, title="Off later", trigger="at_time",
            due_at=timezone.now() + timedelta(minutes=2), actions=[{
                "tool": "control_home_assistant_entity", "entity_id": str(self.entity.pk),
                "service": "turn_off", "data": {}}])
        services = self.connection.services
        for index in range(24):
            services["light"][f"other_{index}"] = {"target": True,
                "fields": {"option": {"required": False, "description": "x" * 1000}}}
        HomeAssistantConnection.objects.filter(pk=self.connection.pk).update(services=services)
        text = house_context.snapshot_for_turn(self.user.pk, max_chars=4000)
        self.assertLessEqual(len(text), 4000)
        snapshot = json.loads(text)
        self.assertTrue(snapshot["active_automations"]["complete"])
        self.assertEqual([item["id"] for item in snapshot["active_automations"]["items"]], [str(rule.pk)])
        group = next(iter(snapshot["service_groups"].values()))
        self.assertFalse(group["complete"])
        self.assertIn("turn_off", group["schemas"])

    @patch.object(deepseek, "stream_completion")
    def test_complete_prepared_rules_skip_discovery_round_trip_but_not_semantic_review(self, provider):
        call = {"id": "fixture-schedule", "type": "function", "function": {
            "name": "schedule_action", "arguments": json.dumps({"title": "Fixture off later",
                "delay_seconds": 5, "actions": [{"tool": "control_home_assistant_entity",
                    "entity_id": str(self.entity.pk), "service": "turn_off", "data": {}}]})}}
        steps = []
        def model(messages, *_args, **kwargs):
            if kwargs.get("json_output"):
                steps.append("review")
                return iter([{"type": "complete", "completion": deepseek.Completion(
                    '{"decision":"deny","reason":"not_requested","request_complete":false}', 10, 5)}])
            if not any(item.get("role") == "tool" for item in messages):
                steps.append("plan")
                self.assertIn('"active_automations":{"items":[],"complete":true}', messages[-2]["content"])
                return iter([{"type": "tool_calls", "calls": [call], "usage": (10, 5), "reasoning_content": ""}])
            steps.append("reply")
            return iter([{"type": "complete", "completion": deepseek.Completion("No action taken.", 10, 5)}])
        provider.side_effect = model
        with patch.object(deepseek, "run_agent_tool") as execute:
            deepseek.agent_answer([{"role": "user", "content": "Is the fixture light on?"}],
                                 500, user_id=self.user.pk)
        self.assertEqual(steps, ["plan", "review", "reply"])
        execute.assert_not_called()

    def test_two_full_families_and_large_attributes_keep_valid_bounded_partial_json(self):
        for index in range(house_context.ENTITY_LIMIT - 1):
            HomeDevice.objects.create(user=self.user, installation_id=uuid4(), node_id=str(index + 2),
                name="m" * 100, kind="light", is_on=True, observed_at=timezone.now())
            HomeAssistantEntity.objects.create(connection=self.connection, entity_id=f"light.bounded{index}",
                name="h" * 200, area="a" * 200, domain="light", state="on",
                attributes={"supported_features": 40, "brightness": 128, "label": "v" * 700},
                observed_at=timezone.now())
        value = house_context.snapshot_for_turn(self.user.pk)
        self.assertLessEqual(len(value), house_context.CONTEXT_LIMIT)
        snapshot = json.loads(value)
        self.assertTrue(snapshot["partial"])
        self.assertTrue(not snapshot["matter"]["complete"] or not snapshot["home_assistant"]["complete"])
        self.assertEqual(snapshot["matter"]["total"], house_context.ENTITY_LIMIT)
        self.assertEqual(snapshot["home_assistant"]["total"], house_context.ENTITY_LIMIT)

    @patch.object(deepseek, "stream_completion")
    def test_first_model_step_has_snapshot_but_every_write_still_requires_review_and_executor(self, provider):
        context = [{"role": "user", "content": "Turn the fixture light off"}]
        call = {"id": "fixture-control", "type": "function", "function": {
            "name": "control_home_assistant_entity", "arguments": json.dumps({"entity_id": str(self.entity.pk),
                "service": "turn_off", "data": {}})}}
        inspected = []
        def model(messages, *_args, **kwargs):
            inspected.append([dict(item) for item in messages])
            if kwargs.get("json_output"):
                return iter([{"type": "complete", "completion": deepseek.Completion(
                    '{"decision":"deny","reason":"not_requested"}', 10, 5)}])
            if not any(item.get("role") == "tool" for item in messages):
                self.assertIn("<household_snapshot>", messages[-2]["content"])
                self.assertIn(str(self.entity.pk), messages[-2]["content"])
                self.assertIn('"turn_off"', messages[-2]["content"])
                return iter([{"type": "tool_calls", "calls": [call], "usage": (10, 5), "reasoning_content": ""}])
            return iter([{"type": "complete", "completion": deepseek.Completion("Done", 10, 5)}])
        provider.side_effect = model
        with patch.object(deepseek, "run_agent_tool") as executor:
            result = deepseek.agent_answer(context, 500, user_id=self.user.pk)
        executor.assert_not_called()
        self.assertEqual(provider.call_count, 3)  # initial planner, independent review, reply
        self.assertIn("haven't made", result.text)
        self.assertEqual(context, [{"role": "user", "content": "Turn the fixture light off"}])
        self.assertTrue(all(call.kwargs["thinking"] for call in provider.call_args_list))

    @patch.object(deepseek, "stream_completion")
    def test_snapshot_cannot_ground_an_unselected_live_state_claim(self, provider):
        provider.return_value = iter([{"type": "complete", "completion": deepseek.Completion(
            "The fixture light is on.", 10, 5)}])
        result = deepseek.agent_answer([{"role": "user", "content": "Is the fixture light on?"}],
            500, user_id=self.user.pk)
        self.assertIn("couldn't verify", result.text)
        provider.assert_called_once()

    @patch.object(house_context, "snapshot_for_turn")
    @patch.object(deepseek, "stream_completion")
    def test_revoked_account_cannot_read_snapshot_or_call_provider(self, provider, snapshot):
        get_user_model().objects.filter(pk=self.user.pk).update(is_active=False)
        with self.assertRaises(deepseek.DeepSeekError) as caught:
            deepseek.agent_answer([{"role": "user", "content": "Fixture"}], 500, user_id=self.user.pk)
        self.assertEqual(caught.exception.code, "access_revoked")
        provider.assert_not_called()
        snapshot.assert_not_called()
