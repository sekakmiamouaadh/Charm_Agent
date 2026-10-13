"""Transport retries retain the persisted human request's effect identity."""
from unittest.mock import patch

from django.test import TestCase, override_settings

from .. import deepseek
from ..models import Conversation, Message


@override_settings(DEBUG=True, DEEPSEEK_API_KEY="fixture-never-sent",
                   DEEPSEEK_API_KEY_FILE="", HINDSIGHT_URL="")
class ChatRequestIdentityTests(TestCase):
    @patch("apps.charm.views.has_charm_access", return_value=True)
    @patch("apps.charm.views.deepseek.stream_agent_completion")
    def test_failed_reply_retry_has_same_identity_and_new_human_message_has_new_identity(self, stream, _access):
        stream.side_effect = [
            deepseek.DeepSeekError("unavailable"),
            iter([{"type": "complete", "completion": deepseek.Completion("Saved.", 0, 0)}]),
            iter([{"type": "complete", "completion": deepseek.Completion("Saved again.", 0, 0)}]),
        ]
        detail = self.client.post("/design-preview/charm/conversations/",
                                  {"message": "Remind me shortly"}).json()
        conversation = Conversation.objects.get()
        original = Message.objects.get(role="user")
        failed = self.client.post(detail["reply_url"])
        self.assertIn(b"event: failed", b"".join(failed.streaming_content))
        retry = self.client.post(detail["reply_url"])
        self.assertIn(b"event: complete", b"".join(retry.streaming_content))
        expected = f"chat:{conversation.pk}:{original.pk}"
        self.assertEqual([call.kwargs["request_id"] for call in stream.call_args_list],
                         [expected, expected])
        self.assertEqual(self.client.post(detail["messages_url"],
                                         {"message": "Make a new reminder"}).status_code, 201)
        next_message = conversation.messages.last()
        another = self.client.post(detail["reply_url"])
        self.assertIn(b"event: complete", b"".join(another.streaming_content))
        self.assertEqual(stream.call_args.kwargs["request_id"],
                         f"chat:{conversation.pk}:{next_message.pk}")
        self.assertNotEqual(stream.call_args.kwargs["request_id"], expected)
