"""Valid complete plans survive the SSE boundary before semantic authorization."""
from io import BytesIO
import json
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from .. import automations, deepseek
from ..models import HomeAssistantConnection, HomeAssistantEntity


@override_settings(DEEPSEEK_API_KEY="fixture-key-never-sent", DEEPSEEK_API_KEY_FILE="")
class StreamToolArgumentBoundsTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("stream-plan-bound-owner")
        connection = HomeAssistantConnection.objects.create(
            user=self.user, installation_id=uuid4(), instance_id="fixture", name="Fixture",
            last_seen_at=timezone.now(), services={"media_player": {"play_media": {
                "target": True, "fields": {"media_content_id": {"required": True}}}}})
        self.entity = HomeAssistantEntity.objects.create(connection=connection,
            entity_id="media_player.fixture", name="Fixture player", domain="media_player")

    def wire(self, arguments):
        # Streaming can split a single argument document over several frames.
        chunks = []
        for start in range(0, len(arguments), 731):
            call = {"index": 0, "function": {"arguments": arguments[start:start + 731]}}
            if start == 0:
                call.update(id="fixture-plan", type="function")
                call["function"]["name"] = "schedule_action"
            chunks.append({"choices": [{"delta": {"tool_calls": [call]}, "finish_reason": None}]})
        chunks.append({"choices": [{"delta": {}, "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}})
        return BytesIO(b"".join(b"data: " + json.dumps(item).encode() + b"\n\n" for item in chunks)
                       + b"data: [DONE]\n\n")

    @patch("apps.charm.deepseek.build_opener")
    def test_valid_large_automation_reaches_review_intact(self, opener):
        proposed = {"title": "Play both items later", "delay_seconds": 60, "actions": [
            {"tool": "control_home_assistant_entity", "entity_id": str(self.entity.pk),
             "service": "play_media", "data": {"media_content_id": "https://fixture.invalid/" + "a" * 1700}},
            {"tool": "control_home_assistant_entity", "entity_id": str(self.entity.pk),
             "service": "play_media", "data": {"media_content_id": "https://fixture.invalid/" + "b" * 1700}},
        ]}
        # This was accepted by the executor's plan validator but rejected by the
        # transport's unrelated 3000-character ceiling, before any reasoning.
        prepared, error = automations._prepare_automation(self.user.pk, {**proposed, "trigger": "at_time"})
        self.assertIsNone(error)
        self.assertEqual(len(prepared["actions"]), 2)
        arguments = json.dumps(proposed)
        self.assertGreater(len(arguments), 3000)
        opener.return_value.open.return_value = self.wire(arguments)
        events = list(deepseek.stream_completion([{"role": "user", "content": "Schedule both items"}],
            2400, thinking=True, tools=automations.AUTOMATION_TOOLS))
        self.assertEqual(events[-1]["calls"][0]["function"]["arguments"], arguments)
        self.assertEqual(json.loads(events[-1]["calls"][0]["function"]["arguments"]), proposed)

    @patch("apps.charm.deepseek.build_opener")
    def test_oversized_fragmented_arguments_still_fail_closed(self, opener):
        opener.return_value.open.return_value = self.wire("x" * (deepseek.MAX_TOOL_ARGUMENT_CHARS + 1))
        with self.assertRaises(deepseek.DeepSeekError) as caught:
            list(deepseek.stream_completion([{"role": "user", "content": "Fixture"}],
                2400, thinking=True, tools=automations.AUTOMATION_TOOLS))
        self.assertEqual(caught.exception.code, "invalid_response")

    @patch("apps.charm.diagnostics.emit")
    @patch("apps.charm.deepseek.build_opener")
    def test_provider_diagnostics_measure_stream_phases_without_saving_content(self, opener, emit):
        chunks = [{"choices": [{"delta": {"reasoning_content": "PRIVATE_REASONING"}, "finish_reason": None}]},
            {"choices": [{"delta": {"content": "PRIVATE_ANSWER"}, "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}}]
        opener.return_value.open.return_value = BytesIO(b"".join(
            b"data: " + json.dumps(item).encode() + b"\n\n" for item in chunks) + b"data: [DONE]\n\n")
        token = deepseek._DIAGNOSTIC_SPAN.set((self.user.pk, "b" * 64))
        try:
            list(deepseek.stream_completion([{"role": "user", "content": "PRIVATE_HUMAN"}], 500, thinking=True))
        finally:
            deepseek._DIAGNOSTIC_SPAN.reset(token)
        event = next(call for call in emit.call_args_list if call.args[1:3] == ("agent", "completed"))
        details = event.kwargs["details"]
        self.assertEqual(details["reasoning_chars"], len("PRIVATE_REASONING"))
        self.assertEqual(details["answer_chars"], len("PRIVATE_ANSWER"))
        self.assertGreaterEqual(details["first_answer_ms"], details["first_delta_ms"])
        self.assertNotIn("PRIVATE_", repr(emit.call_args_list))
