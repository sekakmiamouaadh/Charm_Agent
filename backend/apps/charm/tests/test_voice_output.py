"""Controlled voice uses only current reasoner text and completed-playback ACKs."""
from concurrent.futures import Future
from datetime import timedelta
from unittest.mock import MagicMock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import BetaEnrollment
from .. import deepseek, live_monitor, voice_output, voice_quota, voice_speech
from ..models import VoiceReply, VoiceSession, VoiceTurn


@override_settings(OPENAI_API_KEY="test-only-key", OPENAI_API_KEY_FILE="")
class ControlledVoiceTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("controlled-owner", email="controlled-owner@example.test")
        self.other = get_user_model().objects.create_user("controlled-other", email="controlled-other@example.test")
        for user in (self.owner, self.other):
            BetaEnrollment.objects.create(user=user, email=user.email, verified_at=timezone.now())
        self.session = VoiceSession.objects.create(user=self.owner, day=timezone.now().date(),
            status="active", provider_id="live-fictional", started_at=timezone.now(),
            output_mode=voice_output.CONTROLLED_MODE)
        self.client.force_login(self.owner)
        self.memory = patch("apps.charm.agent_memory.enqueue_voice_turn", return_value=True).start()
        self.addCleanup(patch.stopall)

    def begin(self, key="a", end=1000):
        return voice_output.begin_turn(self.owner.pk, self.session.pk, key * 64,
            input_end_ms=end, input_event_id="event-" + key)

    def finish(self, reply, text="The answer is verified.", **kwargs):
        return voice_output.finish_reply(self.owner.pk, self.session.pk, reply.pk, reply.turn_revision,
            text, **kwargs)

    def claims_ready(self, reply):
        VoiceReply.objects.filter(pk=reply.pk).update(speech_claims={str(index): {"status": "ready"}
            for index, _ in enumerate(voice_speech.reply_segments(reply.text))})

    def metadata(self):
        return self.client.get(reverse("charm:voice_replies", args=[self.session.pk]))

    def ack(self, reply, *, revision=None, client=None):
        return (client or self.client).post(reverse("charm:voice_reply_ack", args=[self.session.pk, reply.pk]),
            {"turn_revision": revision if revision is not None else reply.turn_revision, "status": "played"},
            content_type="application/json")

    def test_new_turn_immediately_retires_audio_and_replayed_older_input_cannot_win(self):
        first = self.finish(self.begin())
        second = self.begin("b", end=2000)
        first.refresh_from_db()
        self.assertEqual(first.status, "cancelled")
        self.assertEqual(second.turn_revision, 2)
        self.assertIsNone(self.finish(first, "Stale result"))
        self.assertIsNone(voice_output.begin_turn(self.owner.pk, self.session.pk, "a" * 64))
        self.session.refresh_from_db()
        self.assertEqual(self.session.turn_revision, 2)
        payload = self.metadata().json()
        self.assertEqual(payload["input_end_ms"], 2000)
        self.assertEqual(payload["input_event_id"], "event-b")
        self.assertEqual(payload["reply"]["status"], "pending")

    def test_fragment_markers_advance_without_allocating_duplicate_revision(self):
        first = self.begin()
        same = voice_output.begin_turn(self.owner.pk, self.session.pk, "a" * 64,
            input_end_ms=1500, input_event_id="event-later-fragment")
        self.assertEqual(same.pk, first.pk)
        self.assertEqual(same.turn_revision, 1)
        self.assertEqual(self.metadata().json()["input_event_id"], "event-later-fragment")
        self.assertEqual(VoiceReply.objects.count(), 1)

    @patch("apps.charm.voice_speech.synthesize")
    def test_metadata_is_owned_read_only_and_preserves_complete_long_result(self, synthesize):
        text = "The robot planted another tree. " * 110 + "The garden was finally home."
        reply = self.finish(self.begin(), text)
        response = self.metadata()
        data = response.json()["reply"]
        self.assertEqual(data["text"], text)
        self.assertGreater(len(data["segments"]), 1)
        self.assertTrue(all(part["audio_url"].startswith("/design-preview/charm/voice/sessions/") for part in data["segments"]))
        self.assertEqual(response["Cache-Control"], "private, no-store")
        synthesize.assert_not_called()
        self.client.force_login(self.other)
        self.assertEqual(self.metadata().status_code, 404)
        self.assertEqual(self.ack(reply).status_code, 404)
        self.assertEqual(Client().get(reverse("charm:voice_replies", args=[self.session.pk])).status_code, 404)

    def test_complete_playback_ack_requires_every_segment_and_is_idempotent(self):
        reply = self.finish(self.begin(), "A sentence with an ending. " * 110)
        self.assertEqual(self.ack(reply).json()["code"], "audio_not_ready")
        self.assertFalse(VoiceTurn.objects.filter(role="assistant").exists())
        VoiceReply.objects.filter(pk=reply.pk).update(speech_claims={"0": {"status": "ready"}})
        self.assertEqual(self.ack(reply).status_code, 409)
        self.claims_ready(reply)
        self.assertEqual(self.ack(reply).status_code, 200)
        self.assertEqual(self.ack(reply).status_code, 200)
        self.assertEqual(VoiceTurn.objects.filter(role="assistant").count(), 1)
        self.assertEqual(VoiceTurn.objects.get(role="assistant").text, reply.text)
        self.assertEqual(self.memory.call_count, 1)
        self.assertTrue(self.metadata().json()["reply"]["delivered"])
        self.assertEqual(self.metadata().json()["reply"]["segments"], [])

    def test_stale_revision_and_foreign_reply_never_acknowledge(self):
        reply = self.finish(self.begin())
        self.claims_ready(reply)
        self.assertEqual(self.ack(reply, revision=2).status_code, 409)
        self.begin("b")
        self.assertEqual(self.ack(reply).status_code, 409)
        self.assertFalse(VoiceTurn.objects.filter(role="assistant").exists())

    def test_ack_requires_csrf_json_exact_played_status_and_post(self):
        reply = self.finish(self.begin())
        url = reverse("charm:voice_reply_ack", args=[self.session.pk, reply.pk])
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.owner)
        self.assertEqual(self.ack(reply, client=strict).status_code, 403)
        self.assertEqual(self.client.get(url).status_code, 405)
        for body in ({"turn_revision": True, "status": "played"}, {"turn_revision": 1, "status": "started"}, []):
            self.assertEqual(self.client.post(url, body, content_type="application/json").status_code, 400)

    def test_close_immediately_invalidates_replies_before_monitor_observes_it(self):
        reply = self.finish(self.begin())
        self.claims_ready(reply)
        closed = self.client.post(reverse("charm:voice_close", args=[self.session.pk]))
        self.assertEqual(closed.status_code, 202)
        self.assertTrue(self.metadata().json()["closed"])
        self.assertIsNone(self.metadata().json()["reply"])
        self.assertEqual(self.ack(reply).status_code, 409)
        self.assertIsNone(self.finish(reply, "Late answer"))

    def test_failed_reasoner_is_error_text_without_speech_or_confirmation(self):
        reply = self.finish(self.begin(), "Please try again.", error_code="reasoning_failed", needs_confirmation=True)
        self.assertEqual(reply.status, "error")
        data = self.metadata().json()["reply"]
        self.assertEqual(data["segments"], [])
        self.assertEqual(data["error_code"], "reasoning_failed")
        self.assertFalse(reply.needs_confirmation)

    def test_limited_session_expiry_blocks_metadata_delivery_and_late_publication(self):
        reply = self.finish(self.begin())
        self.claims_ready(reply)
        VoiceSession.objects.filter(pk=self.session.pk).update(allocated_seconds=30,
            started_at=timezone.now() - timedelta(seconds=31))
        self.assertTrue(self.metadata().json()["closed"])
        self.assertIsNone(self.metadata().json()["reply"])
        self.assertEqual(self.ack(reply).status_code, 409)
        self.assertIsNone(self.finish(reply, "Expired answer"))

    @override_settings(CHARM_LIVE_DELEGATION_MODE="responses")
    def test_controlled_readiness_requires_attached_reasoning_worker(self):
        self.assertFalse(live_monitor.session_reasoning_ready(self.session))
        lease = live_monitor.claim_session(self.session.pk)
        self.assertTrue(live_monitor.publish_reasoning_ready(lease))
        self.session.refresh_from_db()
        self.assertTrue(live_monitor.session_reasoning_ready(self.session))

    @patch("apps.charm.live.create_session")
    @patch("apps.charm.live_monitor.monitor_available", return_value=True)
    @patch("apps.charm.agent_memory.context_for_turn", return_value="")
    def test_offer_negotiation_is_persisted_before_activation(self, memory, monitor, create):
        VoiceSession.objects.filter(pk=self.session.pk).update(status="closed", ended_at=timezone.now())
        live_monitor.publish_heartbeat(16)
        offer = "v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n"
        def provider(sdp, language, **kwargs):
            reserved = VoiceSession.objects.get(status="pending")
            self.assertEqual(reserved.output_mode, voice_output.CONTROLLED_MODE)
            self.assertEqual(kwargs["output_mode"], voice_output.CONTROLLED_MODE)
            return {"session": {"id": "live-controlled-test"}, "transport": {"type": "webrtc", "sdp": offer}}
        create.side_effect = provider
        response = self.client.post(reverse("charm:voice_sessions"),
            {"sdp": offer, "output_mode": voice_output.CONTROLLED_MODE}, content_type="application/json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["output_mode"], voice_output.CONTROLLED_MODE)
        self.assertEqual(response.json()["turn_revision"], 0)
        self.assertTrue(response.json()["replies_url"].endswith("/replies/"))

    def controlled_monitor(self):
        executor, calls = MagicMock(), []
        def submit(function, *args):
            future = Future()
            future.set_running_or_notify_cancel()
            calls.append((args, future))
            return future
        executor.submit.side_effect = submit
        with patch("apps.charm.live_monitor.ThreadPoolExecutor", return_value=executor):
            handler = live_monitor.ClientDelegation(self.owner.pk, self.session.pk, controlled_output=True)
        self.addCleanup(handler.close)
        return handler, calls, MagicMock()

    @patch("apps.charm.live_monitor.time.monotonic", return_value=10)
    def test_reasoner_reply_has_no_live_speech_and_confirmation_waits_for_playback(self, clock):
        handler, calls, socket = self.controlled_monitor()
        handler.receive({"type": "session.input_transcript.delta", "event_id": "input-question",
            "delta": "Can you suggest a plan?", "start_ms": 0, "end_ms": 900})
        handler.receive({"type": "session.output_transcript.delta", "delta": "Invented immediate answer.",
            "start_ms": 1000, "end_ms": 2000})
        self.assertEqual([turn["role"] for turn in handler.turns], ["user"])
        self.assertEqual(self.metadata().json()["reply"]["status"], "pending")
        clock.return_value = 13
        handler.poll(socket)
        answer = "I can switch the reading light off. Would you like me to do that?"
        calls[0][1].set_result(deepseek.Completion(answer, 1, 1, needs_confirmation=True))
        handler.poll(socket)
        socket.send.assert_not_called()
        reply = VoiceReply.objects.get(session=self.session, turn_revision=1)
        self.assertEqual(reply.text, answer)
        self.assertEqual(reply.status, "ready")
        self.assertIsNone(handler.confirmation)
        self.assertFalse(VoiceTurn.objects.filter(role="assistant").exists())
        self.claims_ready(reply)
        self.assertEqual(self.ack(reply).status_code, 200)
        clock.return_value = 14
        handler.poll(socket)
        self.assertEqual(handler.confirmation["question"], answer)
        self.assertEqual(handler.turns[-1]["role"], "assistant")
        self.assertFalse(any("Invented" in turn["content"] for turn in handler.turns))

    @patch("apps.charm.live_monitor.time.monotonic", return_value=10)
    def test_new_turn_discards_completed_old_reasoner_result_before_publication(self, clock):
        handler, calls, socket = self.controlled_monitor()
        handler.receive({"type": "session.input_transcript.delta", "event_id": "first-input",
            "delta": "Tell me a story", "start_ms": 0, "end_ms": 900})
        clock.return_value = 13
        handler.poll(socket)
        calls[0][1].set_result(deepseek.Completion("Old answer", 1, 1))
        handler.receive({"type": "session.input_transcript.delta", "event_id": "new-input",
            "delta": "Actually, just say hello", "start_ms": 3000, "end_ms": 3900})
        handler.poll(socket)
        old, new = VoiceReply.objects.filter(session=self.session).order_by("turn_revision")
        self.assertEqual(old.status, "cancelled")
        self.assertEqual(new.status, "pending")
        self.assertEqual(new.text, "")
        self.assertFalse(calls[0][0][1]())
        socket.send.assert_not_called()

    @patch("apps.charm.live_monitor.time.monotonic", return_value=10)
    def test_late_continuation_cannot_publish_completed_prefix_same_revision(self, clock):
        handler, calls, socket = self.controlled_monitor()
        handler.receive({"type": "session.input_transcript.delta", "event_id": "prefix",
            "delta": "Tell me a story", "start_ms": 0, "end_ms": 900})
        clock.return_value = 13
        handler.poll(socket)
        calls[0][1].set_result(deepseek.Completion("Incomplete prefix answer", 1, 1))
        handler.receive({"type": "session.input_transcript.delta", "event_id": "continuation",
            "delta": " with a detailed ending", "start_ms": 900, "end_ms": 1800})
        handler.poll(socket)
        self.assertFalse(VoiceReply.objects.filter(status="ready").exists())
        socket.send.assert_not_called()
