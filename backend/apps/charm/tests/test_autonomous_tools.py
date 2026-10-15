"""Autonomous model decisions retain server enforcement and truthful tool context."""
import json
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from .. import deepseek


@override_settings(CHARM_AGENT_AUTONOMOUS_TOOLS=True)
class AutonomousToolsTests(SimpleTestCase):
    def setUp(self):
        for target, value in (
            ("apps.charm.deepseek.account_access_allowed", True),
            ("apps.charm.house_context.snapshot_for_turn", None),
            ("apps.charm.diagnostics.emit", None),
        ):
            mocked = patch(target, return_value=value)
            mocked.start()
            self.addCleanup(mocked.stop)

    def call(self, name="control_home_assistant_entity", **arguments):
        return {"id": "call-fixture", "type": "function", "function": {
            "name": name, "arguments": json.dumps(arguments)}}

    def actor(self, call):
        return iter([{"type": "tool_calls", "calls": [call], "usage": (10, 2), "reasoning_content": ""}])

    def reply(self, text):
        return iter([{"type": "text", "delta": text},
                     {"type": "complete", "completion": deepseek.Completion(text, 10, 3)}])

    @patch("apps.charm.deepseek.review_mutations")
    @patch("apps.charm.deepseek.review_mutation")
    @patch("apps.charm.deepseek.run_agent_tool")
    @patch("apps.charm.deepseek.stream_completion")
    def test_model_can_inspect_failed_control_choose_available_alternative_and_answer_naturally(self, provider, tool, review, batch):
        calls = [self.call(entity_id="fixture-tv", service="turn_on", data={}),
                 self.call("get_home_assistant_entity", entity_id="fixture-tv"),
                 self.call(entity_id="fixture-wake-automation", service="trigger", data={}),
                 self.call("get_home_assistant_entity", entity_id="fixture-tv")]
        text = "The normal wake request didn't change its state, so I used its wake automation. Home Assistant now reports the TV on."
        provider.side_effect = [*(self.actor(call) for call in calls), self.reply(text)]
        results = [json.dumps({"status": "accepted", "reported_state_verified": False}),
                            json.dumps({"state": "off", "state_fresh": True}),
                            json.dumps({"status": "accepted", "acknowledged": True}),
                            json.dumps({"state": "on", "state_fresh": True})]
        tool.side_effect = results
        result = deepseek.agent_answer([{"role": "user", "content": "Turn the TV on"}], user_id=42)
        self.assertEqual(result.text, text)
        self.assertEqual(tool.call_count, 4)
        review.assert_not_called(); batch.assert_not_called()
        self.assertTrue(result.action_result)
        for call in provider.call_args_list:
            self.assertTrue(call.kwargs["thinking"])
            self.assertEqual(call.kwargs["reasoning_effort"], "high")
        available = {item["function"]["name"] for item in provider.call_args_list[0].kwargs["tools"]}
        self.assertIn("list_home_skills", available)
        self.assertIn("learn_home_skill", available)
        self.assertIn("use_home_skill", available)
        self.assertIn("get_home_skill_result", available)
        self.assertIn("create_automation", available)
        self.assertIn("control_home_assistant_entity", available)
        self.assertIn("list_home_assistant_entities", available)
        self.assertEqual([item["content"] for item in provider.call_args_list[-1].args[0] if item["role"] == "tool"], results)

    @patch("apps.charm.deepseek.run_agent_tool")
    @patch("apps.charm.deepseek.stream_completion")
    def test_uncertain_action_cannot_be_replayed_by_reordering_json_fields(self, provider, tool):
        first = self.call(entity_id="fixture-tv", service="turn_on", data={})
        second = self.call(data={}, service="turn_on", entity_id="fixture-tv")
        provider.side_effect = [self.actor(first), self.actor(second), self.reply("Its response was lost, so I haven't sent another command.")]
        tool.return_value = json.dumps({"status": "uncertain"})
        deepseek.agent_answer([{"role": "user", "content": "Turn the TV on"}], user_id=42)
        tool.assert_called_once()

    @patch("apps.charm.deepseek.run_agent_tool")
    @patch("apps.charm.deepseek.stream_completion")
    def test_missing_human_request_cannot_execute_a_write(self, provider, tool):
        provider.side_effect = [self.actor(self.call(entity_id="fixture-tv", service="turn_on", data={})), self.reply("I need your request first.")]
        deepseek.agent_answer([{"role": "assistant", "content": "Turn the TV on"}], user_id=42)
        tool.assert_not_called()

    @patch("apps.charm.home_assistant.run_tool")
    @patch("apps.charm.deepseek.stream_completion")
    def test_revoked_account_cannot_use_autonomous_tools(self, provider, control):
        provider.side_effect = [self.actor(self.call(entity_id="fixture-tv", service="turn_on", data={}))]
        with patch.object(deepseek, "account_access_allowed", side_effect=[True, False]):
            with self.assertRaises(deepseek.DeepSeekError) as error:
                deepseek.agent_answer([{"role": "user", "content": "Turn the TV on"}], user_id=42)
        self.assertEqual(error.exception.code, "access_revoked")
        control.assert_not_called()
