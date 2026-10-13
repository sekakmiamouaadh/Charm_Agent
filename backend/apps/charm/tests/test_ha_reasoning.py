"""HA tool context and spoken outcomes preserve complete, qualified evidence."""
import json
from unittest.mock import patch

from django.test import SimpleTestCase

from .. import deepseek


class HomeAssistantReasoningTests(SimpleTestCase):
    def setUp(self):
        snapshot = patch("apps.charm.house_context.snapshot_for_turn", return_value="")
        snapshot.start()
        self.addCleanup(snapshot.stop)

    def receipt(self, **changes):
        value = {"command_id": "fixture-command", "device": "Desk light", "service": "turn_on",
                 "status": "observed", "reported_state_verified": True,
                 "physical_completion_verified": False, "observed_at": "2026-10-12T10:00:00Z",
                 "observation": {"entity_id": "light.desk", "state": "on", "attributes": {"brightness": 128}}}
        value.update(changes)
        return [("control_home_assistant_entity", json.dumps(value))]

    def test_verified_ha_state_is_reported_without_claiming_physical_completion(self):
        result = deepseek._device_receipt_answer(self.receipt())
        self.assertIn("Home Assistant reports Desk light: on at 50% brightness", result)
        self.assertNotIn("couldn't", result)
        self.assertNotIn("physically", result)

    def test_acceptance_or_invalid_observed_flag_cannot_claim_requested_state(self):
        for values in ({"status": "accepted", "reported_state_verified": False},
                       {"reported_state_verified": False}, {"observed_at": None}):
            with self.subTest(values=values):
                result = deepseek._device_receipt_answer(self.receipt(**values))
                self.assertIn("isn't confirmed", result)
                self.assertNotIn("reports Desk light: on", result)

    def test_target_temperature_is_reported_as_target_not_room_temperature(self):
        result = deepseek._device_receipt_answer(self.receipt(service="set_temperature",
            observation={"state": "cool", "attributes": {"temperature": 23, "current_temperature": 29}}))
        self.assertIn("target temperature 23", result)
        self.assertNotIn("29", result)

    @patch.object(deepseek, "account_access_allowed", return_value=True)
    @patch.object(deepseek, "run_agent_tool")
    @patch.object(deepseek, "stream_completion")
    def test_large_bounded_ha_discovery_remains_complete_json_for_the_next_step(self, provider, tool, access):
        payload = {"items": [{"id": str(index), "name": "Fixture " + "x" * 170} for index in range(25)],
                   "next_offset": None}
        serialized = json.dumps(payload)
        self.assertGreater(len(serialized), 3500)
        self.assertLess(len(serialized), 7600)
        call = {"id": "lookup", "type": "function", "function": {
            "name": "list_home_assistant_entities", "arguments": '{"domain":"light"}'}}
        tool.return_value = serialized
        captured = []

        def completion(history, *_args, **_kwargs):
            captured.append(list(history))
            if len(captured) == 1:
                return iter([{"type": "tool_calls", "calls": [call], "usage": (10, 3), "reasoning_content": ""}])
            return iter([{"type": "complete", "completion": deepseek.Completion("Which light?", 20, 4)}])

        provider.side_effect = completion
        list(deepseek.stream_agent_completion([{"role": "user", "content": "List my lights"}], 100, user_id=77))
        returned = next(row["content"] for row in captured[-1] if row["role"] == "tool")
        self.assertEqual(json.loads(returned), payload)
