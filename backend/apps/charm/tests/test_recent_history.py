"""Private, bounded retrieval of saved chat and recent voice text."""
import json
import uuid
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from .. import recent_history
from ..models import Automation, AutomationEvent, Conversation, DeviceCommand, HomeDevice, Message, VoiceSession, VoiceTurn


class RecentHistoryTests(TestCase):
    def test_explicit_previous_conversation_question_is_recognized(self):
        self.assertTrue(recent_history.asks_for_history(
            "Hey Charm, what was the latest conversation between us?"))
        self.assertTrue(recent_history.asks_for_history("شو حكينا في آخر محادثة؟"))
        self.assertFalse(recent_history.asks_for_history("Remember my warm lighting preference"))

    def test_only_the_signed_in_accounts_history_is_returned(self):
        user = get_user_model().objects.create_user("history-owner")
        other = get_user_model().objects.create_user("history-other")
        chat = Conversation.objects.create(user=user, title="Kitchen lights")
        Message.objects.create(conversation=chat, role="user", text="Did we choose warm lighting?")
        Message.objects.create(conversation=chat, role="assistant", text="Yes, warm lighting.")
        VoiceSession.objects.create(user=user, day=timezone.localdate(),
            recent_conversation=json.dumps([{"role": "user", "text": "How about the hallway?"}]))
        self.assertIn("warm lighting", recent_history.recent_conversations(user.pk))
        self.assertIn("hallway", recent_history.recent_conversations(user.pk))
        self.assertEqual(json.loads(recent_history.recent_conversations(other.pk)),
                         {"items": [], "next_offset": None})

    def test_voice_transcript_excerpt_is_saved_at_session_close(self):
        from ..live_monitor import ClientDelegation

        user = get_user_model().objects.create_user("voice-history-owner")
        call = VoiceSession.objects.create(user=user, day=timezone.localdate())
        handler = ClientDelegation(user.pk, call.pk)
        handler.receive({"type": "session.input_transcript.delta", "delta": "Turn on the hall",
                         "start_ms": 0, "end_ms": 500})
        handler.receive({"type": "session.output_transcript.delta", "delta": "I will check.",
                         "start_ms": 600, "end_ms": 1000})
        handler.close()
        call.refresh_from_db()
        self.assertEqual(json.loads(call.recent_conversation), [
            {"role": "user", "text": "Turn on the hall"},
            {"role": "assistant", "text": "I will check."}])

    def test_voice_call_without_transcript_is_listed_as_such(self):
        user = get_user_model().objects.create_user("voice-without-transcript")
        call = VoiceSession.objects.create(user=user, day=timezone.localdate())
        history = json.loads(recent_history.recent_conversations(user.pk))
        self.assertEqual(history["items"][0]["id"], str(call.pk))
        self.assertFalse(history["items"][0]["transcript_available"])

    def test_recent_actions_use_confirmed_account_records(self):
        user = get_user_model().objects.create_user("actions-owner")
        other = get_user_model().objects.create_user("actions-other")
        for owner, name in ((user, "Hall light"), (other, "Private light")):
            device = HomeDevice.objects.create(
                user=owner, installation_id=uuid.uuid4(), node_id="1", name=name,
                last_seen_at=timezone.now(),
            )
            DeviceCommand.objects.create(
                device=device, action="power", value=1,
                status=DeviceCommand.Status.SUCCEEDED,
                expires_at=timezone.now() + timedelta(minutes=1),
                finished_at=timezone.now(),
            )
        rule = Automation.objects.create(
            user=user, title="Wake up", trigger=Automation.Trigger.AT_TIME,
            due_at=timezone.now() + timedelta(hours=1),
        )
        AutomationEvent.objects.create(automation=rule, title="Wake up")
        command = DeviceCommand.objects.filter(device__user=user).first()
        AutomationEvent.objects.create(automation=rule, title="Hall light command",
                                       command=command,
                                       outcome=AutomationEvent.Outcome.COMMAND_SUCCEEDED)
        actions = json.loads(recent_history.recent_actions(user.pk))
        self.assertIn("Hall light", json.dumps(actions))
        self.assertNotIn("Private light", json.dumps(actions))
        self.assertEqual(next(item for item in actions if item["type"] == "device_command")["status"],
                         DeviceCommand.Status.SUCCEEDED)
        self.assertIn("Hall light command", [item["title"] for item in actions
                                             if item["type"] == "automation_event"])

    def test_older_conversations_are_reachable_and_private_search_finds_text(self):
        user = get_user_model().objects.create_user("history-search-owner")
        other = get_user_model().objects.create_user("history-search-other")
        first = None
        for index in range(30):
            chat = Conversation.objects.create(user=user, title=f"Topic {index}")
            Message.objects.create(conversation=chat, role="user",
                                   text=f"Discuss orchid room number {index}")
            if index == 0:
                first = chat
        old_page = json.loads(recent_history.recent_conversations(user.pk, 28))
        self.assertEqual(len(old_page["items"]), 2)
        self.assertIn(str(first.pk), {item["id"] for item in old_page["items"]})
        found = json.loads(recent_history.search_conversations(user.pk, "orchid room number 0"))
        self.assertEqual(found["items"][0]["conversation_id"], str(first.pk))
        self.assertEqual(json.loads(recent_history.search_conversations(other.pk,
            "orchid room number 0"))["items"], [])
        detail = json.loads(recent_history.get_conversation(user.pk, str(first.pk)))
        self.assertEqual(detail["items"][0]["text"], "Discuss orchid room number 0")
        denied = json.loads(recent_history.get_conversation(other.pk, str(first.pk)))
        self.assertIn("error", denied)


class DurableVoiceHistoryTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("durable-history-owner")
        self.other = get_user_model().objects.create_user("durable-history-other")
        self.call = VoiceSession.objects.create(user=self.user, day=timezone.localdate(),
            recent_conversation=json.dumps([{"role": "user", "text": "Old legacy excerpt"}]))

    def turn(self, number, text=None, *, call=None):
        return VoiceTurn.objects.create(session=call or self.call, turn_key=f"turn-{number}",
            role="user" if number % 2 == 0 else "assistant", text=text or f"Saved turn number {number}")

    def test_recent_preview_prefers_finalized_owned_turns_in_conversation_order(self):
        for index in range(8):
            self.turn(index)
        with self.assertNumQueries(4):
            history = json.loads(recent_history.recent_conversations(self.user.pk))
        row = history["items"][0]
        self.assertEqual(row["transcript_source"], "finalized_turns")
        self.assertEqual([item["text"] for item in row["turns"]], [f"Saved turn number {i}" for i in range(4, 8)])
        self.assertNotIn("Old legacy excerpt", json.dumps(history))
        self.assertEqual(json.loads(recent_history.recent_conversations(self.other.pk))["items"], [])

    def test_durable_text_outside_legacy_excerpt_and_snippet_prefix_is_searchable(self):
        self.turn(0, "Earlier conversation. " * 1000 + "Please remember the orchid breakfast room")
        with self.assertNumQueries(3):
            found = json.loads(recent_history.search_conversations(self.user.pk, "orchid breakfast"))
        row = found["items"][0]
        self.assertEqual(row["session_id"], str(self.call.pk))
        self.assertEqual(row["conversation_id"], str(self.call.pk))
        self.assertIn("orchid breakfast", row["text"])
        self.assertLessEqual(len(row["text"]), 320)
        self.assertEqual(row["transcript_source"], "finalized_turns")
        self.assertEqual(json.loads(recent_history.search_conversations(self.other.pk, "orchid breakfast"))["items"], [])
        self.assertIn("error", json.loads(recent_history.get_conversation(self.other.pk, str(self.call.pk))))

    def test_search_returns_each_voice_session_once_and_reaches_older_matching_calls(self):
        calls = [self.call] + [VoiceSession.objects.create(user=self.user, day=timezone.localdate()) for _ in range(8)]
        for index, call in enumerate(calls):
            call.recent_conversation = json.dumps([{"role": "user", "text": "orchid duplicate legacy"}])
            call.save(update_fields=["recent_conversation"])
            self.turn(index * 2, "orchid matching first turn", call=call)
            self.turn(index * 2 + 1, "orchid matching second turn", call=call)
        found = []
        offset = 0
        for _ in range(10):
            result = recent_history.search_conversations(self.user.pk, "orchid", offset)
            self.assertLess(len(result), 3500)
            page = json.loads(result)
            found.extend(item["session_id"] for item in page["items"])
            if page["next_offset"] is None:
                break
            self.assertGreater(page["next_offset"], offset)
            offset = page["next_offset"]
        self.assertEqual(len(found), len(calls))
        self.assertEqual(len(set(found)), len(calls))

    def test_voice_detail_pages_reach_every_older_turn_and_are_bounded_json(self):
        for index in range(17):
            self.turn(index, f"Saved turn {index}: " + "long transcript words " * 200)
        found = []
        offset = 0
        for _ in range(20):
            result = recent_history.get_conversation(self.user.pk, str(self.call.pk), offset)
            self.assertLess(len(result), 3500)
            page = json.loads(result)
            self.assertEqual(page["type"], "voice")
            self.assertEqual(page["order"], "newest_first")
            self.assertTrue(page["transcript_available"])
            for item in page["items"]:
                self.assertLessEqual(len(item["text"]), 1000)
                self.assertTrue(item["text_truncated"])
                found.append(int(item["text"].split(":", 1)[0].split()[-1]))
            if page["next_offset"] is None:
                break
            self.assertGreater(page["next_offset"], offset)
            offset = page["next_offset"]
        self.assertEqual(found, list(reversed(range(17))))
        beyond = json.loads(recent_history.get_conversation(self.user.pk, str(self.call.pk), 100))
        self.assertEqual(beyond["items"], [])
        self.assertEqual(beyond["transcript_source"], "finalized_turns")
        self.assertIsNone(beyond["next_offset"])

    def test_legacy_voice_excerpt_remains_available_in_preview_detail_and_search(self):
        self.call.recent_conversation = json.dumps([
            {"role": "user", "text": "Tell me about the orchid room"},
            {"role": "assistant", "text": "We discussed warm lighting"}])
        self.call.save()
        preview = json.loads(recent_history.recent_conversations(self.user.pk))["items"][0]
        self.assertEqual(preview["transcript_source"], "legacy_excerpt")
        detail = json.loads(recent_history.get_conversation(self.user.pk, str(self.call.pk)))
        self.assertEqual(detail["transcript_source"], "legacy_excerpt")
        self.assertEqual(detail["items"][0]["role"], "assistant")
        self.assertIsNone(detail["items"][0]["at"])
        result = json.loads(recent_history.search_conversations(self.user.pk, "orchid"))
        self.assertEqual(result["items"][0]["session_id"], str(self.call.pk))
        self.assertEqual(result["items"][0]["transcript_source"], "legacy_excerpt")

    def test_empty_or_malformed_voice_history_reports_no_transcript(self):
        for excerpt in ("", "bad json", '{"role":"user","text":"not a turn list"}', '["not a turn"]'):
            self.call.recent_conversation = excerpt
            self.call.save()
            detail = json.loads(recent_history.get_conversation(self.user.pk, str(self.call.pk)))
            self.assertEqual(detail["items"], [])
            self.assertFalse(detail["transcript_available"])
            self.assertEqual(detail["transcript_source"], "unavailable")
            self.assertEqual(json.loads(recent_history.search_conversations(self.user.pk, "turn"))["items"], [])

    def test_chat_detail_long_message_pages_also_fit_tool_result_limit(self):
        chat = Conversation.objects.create(user=self.user, title="A detailed chat")
        for index in range(8):
            Message.objects.create(conversation=chat, text=f"Message {index}: " + "x" * 1200)
        first = recent_history.get_conversation(self.user.pk, str(chat.pk))
        self.assertLess(len(first), 3500)
        page = json.loads(first)
        self.assertEqual(page["type"], "chat")
        self.assertIsNotNone(page["next_offset"])
        second = json.loads(recent_history.get_conversation(self.user.pk, str(chat.pk), page["next_offset"]))
        self.assertNotEqual(page["items"][0]["text"], second["items"][0]["text"])
