"""Authoritative voice supervision tests using fake sockets only."""
from datetime import UTC, datetime, timedelta
from concurrent.futures import Future
import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from apps.core.models import RateLimitCounter
from apps.accounts.models import BetaEnrollment
from .. import deepseek, live_monitor, quota, voice_quota
from ..models import VoiceSession


class FakeSocket:
    def __init__(self, events):
        self.events = iter(events)
        self.sent = []
        self.closed = False

    def recv(self, timeout=None):
        event = next(self.events)
        if isinstance(event, Exception):
            raise event
        if callable(event):
            event = event(self)
        return event if isinstance(event, str) else json.dumps(event)

    def send(self, message):
        self.sent.append(json.loads(message))

    def close(self):
        self.closed = True


def verified_customer(name):
    user = get_user_model().objects.create_user(name, email=f"{name}@example.com")
    BetaEnrollment.objects.create(user=user, email=user.email, verified_at=timezone.now())
    return user


class ClientDelegationTests(TransactionTestCase):
    def controlled_handler(self):
        """Keep provider work pending while transcript events arrive."""
        executor = MagicMock()
        calls = []

        def submit(function, *args):
            future = Future()
            future.set_running_or_notify_cancel()
            calls.append((args, future))
            return future

        executor.submit.side_effect = submit
        with patch("apps.charm.live_monitor.ThreadPoolExecutor", return_value=executor):
            handler = live_monitor.ClientDelegation(dispatch_all_inputs=False)
        self.addCleanup(handler.close)
        return handler, calls, FakeSocket([])

    @patch("apps.charm.live_monitor.time.monotonic", return_value=0)
    def test_transcript_quiet_period_includes_late_scheduling_words(self, clock):
        handler, calls, socket = self.controlled_handler()
        handler.receive({"type": "session.input_transcript.delta", "delta": "Turn off the ",
                         "start_ms": 0, "end_ms": 400})
        handler.receive({"type": "session.delegation.created", "delegation": {
            "id": "schedule-fragments", "target": "client"}})
        clock.return_value = 0.3
        handler.receive({"type": "session.input_transcript.delta",
                         "delta": "bedroom light in ten minutes", "start_ms": 400, "end_ms": 1800})
        clock.return_value = 0.36
        handler.poll(socket)
        self.assertEqual(calls, [])
        clock.return_value = 0.66
        handler.poll(socket)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0][0][-1]["content"],
                         "Turn off the bedroom light in ten minutes")

    @patch("apps.charm.live_monitor.time.monotonic", return_value=0)
    def test_continuous_late_fragment_restarts_same_delegation_before_a_write(self, clock):
        handler, calls, socket = self.controlled_handler()
        handler.receive({"type": "session.input_transcript.delta", "delta": "Turn off the ",
                         "start_ms": 0, "end_ms": 400})
        handler.receive({"type": "session.delegation.created", "delegation": {
            "id": "recover-fragments", "target": "client"}})
        clock.return_value = 0.36
        handler.poll(socket)
        old_guard = calls[0][0][1]
        self.assertTrue(old_guard())
        clock.return_value = 0.5
        handler.receive({"type": "session.input_transcript.delta",
                         "delta": "bedroom light in ten minutes", "start_ms": 400, "end_ms": 1800})
        self.assertFalse(old_guard())
        handler.poll(socket)
        self.assertEqual(socket.sent, [])
        self.assertEqual(handler.pending[0], "recover-fragments")
        clock.return_value = 0.86
        handler.poll(socket)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][0][0][-1]["content"],
                         "Turn off the bedroom light in ten minutes")
        self.assertFalse(old_guard())
        self.assertTrue(calls[1][0][1]())
        calls[1][1].set_result(deepseek.Completion("Scheduled for ten minutes from now.", 1, 1))
        handler.poll(socket)
        self.assertEqual(socket.sent[0]["delegation_id"], "recover-fragments")
        self.assertEqual(socket.sent[0]["content"], "Scheduled for ten minutes from now.")
        self.assertTrue(socket.sent[0]["event_id"].startswith(
            "charm_delegation_complete_recover-fragments_"))

    @patch("apps.charm.live_monitor.time.monotonic", return_value=0)
    def test_late_fragment_cannot_replay_a_started_mutation(self, clock):
        handler, calls, socket = self.controlled_handler()
        handler.receive({"type": "session.input_transcript.delta", "delta": "Turn off the light",
                         "start_ms": 0, "end_ms": 800})
        handler.receive({"type": "session.delegation.created", "delegation": {
            "id": "write-started", "target": "client"}})
        clock.return_value = 0.36
        handler.poll(socket)
        begin_mutation = calls[0][0][2]
        begin_mutation()
        clock.return_value = 0.5
        handler.receive({"type": "session.input_transcript.delta", "delta": " in ten minutes",
                         "start_ms": 800, "end_ms": 1500})
        with self.assertRaises(deepseek.DeepSeekError) as rejected:
            begin_mutation()
        self.assertEqual(rejected.exception.code, "stale_turn")
        handler.poll(socket)
        clock.return_value = 0.9
        handler.poll(socket)
        self.assertEqual(len(calls), 1)
        self.assertIsNone(handler.pending)
        self.assertIn("may already have been submitted", socket.sent[0]["content"])
        self.assertIn("check recent actions", socket.sent[0]["content"])
        self.assertNotIn("repeat", socket.sent[0]["content"])
        self.assertTrue(socket.sent[0]["event_id"].startswith(
            "charm_delegation_complete_write-started_"))

    @patch("apps.charm.live_monitor.time.monotonic", return_value=0)
    def test_started_write_preserves_completed_receipt_without_replaying_late_words(self, clock):
        handler, calls, socket = self.controlled_handler()
        handler.receive({"type": "session.input_transcript.delta", "delta": "Turn off the light",
                         "start_ms": 0, "end_ms": 800})
        handler.receive({"type": "session.delegation.created", "delegation": {
            "id": "completed-write", "target": "client"}})
        clock.return_value = 0.36
        handler.poll(socket)
        calls[0][0][2]()
        calls[0][1].set_result(deepseek.Completion("The command is queued; its result is unconfirmed.", 1, 1))
        clock.return_value = 0.5
        handler.receive({"type": "session.input_transcript.delta", "delta": " in ten minutes",
                         "start_ms": 800, "end_ms": 1500})
        handler.poll(socket)
        self.assertEqual(len(calls), 1)
        self.assertIn("For the earlier part", socket.sent[0]["content"])
        self.assertIn("queued; its result is unconfirmed", socket.sent[0]["content"])
        self.assertIn("check recent actions", socket.sent[0]["content"])
        self.assertNotIn("repeat", socket.sent[0]["content"])

    @patch("apps.charm.live_monitor.time.monotonic", return_value=0)
    def test_newer_delegation_warns_about_an_admitted_earlier_write(self, clock):
        handler, calls, socket = self.controlled_handler()
        handler.receive({"type": "session.input_transcript.delta", "delta": "Turn on the light",
                         "start_ms": 0, "end_ms": 800})
        handler.receive({"type": "session.delegation.created", "delegation": {
            "id": "admitted-earlier", "target": "client"}})
        clock.return_value = 0.36
        handler.poll(socket)
        calls[0][0][2]()
        clock.return_value = 0.5
        handler.receive({"type": "session.input_transcript.delta", "delta": "No, leave it off",
                         "start_ms": 1000, "end_ms": 1600})
        handler.receive({"type": "session.delegation.created", "delegation": {
            "id": "newer-correction", "target": "client"}})
        handler.poll(socket)
        self.assertEqual(socket.sent[0]["delegation_id"], "admitted-earlier")
        self.assertIn("may already have been submitted", socket.sent[0]["content"])
        self.assertNotIn("repeat", socket.sent[0]["content"])
        self.assertEqual(handler.pending[0], "newer-correction")
        clock.return_value = 0.86
        handler.poll(socket)
        self.assertEqual(calls[1][0][0][-1]["content"], "No, leave it off")

    @patch("apps.charm.live_monitor.time.monotonic", return_value=0)
    def test_late_fragment_cannot_replay_a_completed_provider_request(self, clock):
        handler, calls, socket = self.controlled_handler()
        handler.receive({"type": "session.input_transcript.delta", "delta": "Turn off the light",
                         "start_ms": 0, "end_ms": 800})
        handler.receive({"type": "session.delegation.created", "delegation": {
            "id": "already-completed", "target": "client"}})
        clock.return_value = 0.36
        handler.poll(socket)
        calls[0][1].set_result(deepseek.Completion("A command is queued.", 1, 1))
        clock.return_value = 0.5
        handler.receive({"type": "session.input_transcript.delta", "delta": " in ten minutes",
                         "start_ms": 800, "end_ms": 1500})
        handler.poll(socket)
        self.assertEqual(len(calls), 1)
        self.assertIsNone(handler.pending)
        self.assertIn("repeat", socket.sent[0]["content"])
        self.assertNotIn("command is queued", socket.sent[0]["content"])

    @patch("apps.charm.live_monitor.time.monotonic", return_value=0)
    def test_short_gap_new_correction_stays_a_separate_latest_request(self, clock):
        handler, calls, socket = self.controlled_handler()
        handler.receive({"type": "session.input_transcript.delta", "delta": "Turn on the light",
                         "start_ms": 0, "end_ms": 800})
        handler.receive({"type": "session.delegation.created", "delegation": {
            "id": "earlier", "target": "client"}})
        clock.return_value = 0.36
        handler.poll(socket)
        old_guard = calls[0][0][1]
        clock.return_value = 0.5
        handler.receive({"type": "session.input_transcript.delta", "delta": "No, leave it off",
                         "start_ms": 950, "end_ms": 1400})
        handler.receive({"type": "session.delegation.created", "delegation": {
            "id": "correction", "target": "client"}})
        self.assertFalse(old_guard())
        handler.poll(socket)
        clock.return_value = 0.86
        handler.poll(socket)
        self.assertEqual(calls[1][0][0][-1], {"role": "user", "content": "No, leave it off"})
        self.assertEqual(handler.pending[0], "correction")
        self.assertFalse(old_guard())

    @patch("apps.charm.live_monitor.time.monotonic", return_value=0)
    def test_fragment_recovery_has_a_bounded_provider_retry_count(self, clock):
        handler, calls, socket = self.controlled_handler()
        handler.receive({"type": "session.input_transcript.delta", "delta": "Turn off the light",
                         "start_ms": 0, "end_ms": 800})
        handler.receive({"type": "session.delegation.created", "delegation": {
            "id": "many-fragments", "target": "client"}})
        clock.return_value = 0.36
        handler.poll(socket)
        for index, text in enumerate((" in", " ten", " minutes")):
            clock.return_value = 0.4 + index * 0.4
            handler.receive({"type": "session.input_transcript.delta", "delta": text,
                             "start_ms": 800 + index * 100, "end_ms": 900 + index * 100})
            handler.poll(socket)
            clock.return_value += 0.36
            handler.poll(socket)
        self.assertEqual(len(calls), 1 + live_monitor.MAX_TRANSCRIPT_REPLAYS)
        self.assertIsNone(handler.pending)
        self.assertIn("repeat", socket.sent[0]["content"])

    @patch("apps.charm.live_monitor.time.monotonic", return_value=0)
    def test_close_invalidates_write_admission_before_saving_history(self, clock):
        handler, calls, socket = self.controlled_handler()
        handler.receive({"type": "session.input_transcript.delta", "delta": "Turn off the light",
                         "start_ms": 0, "end_ms": 800})
        handler.receive({"type": "session.delegation.created", "delegation": {
            "id": "closing", "target": "client"}})
        clock.return_value = 0.36
        handler.poll(socket)
        admitted_during_shutdown = []

        def observe_shutdown(**kwargs):
            admitted_during_shutdown.append(calls[0][0][1]())
            with self.assertRaises(deepseek.DeepSeekError):
                calls[0][0][2]()

        handler.executor.shutdown.side_effect = observe_shutdown
        handler.close()
        self.assertEqual(admitted_during_shutdown, [False])
        self.assertFalse(calls[0][0][1]())
        with self.assertRaises(deepseek.DeepSeekError) as rejected:
            calls[0][0][2]()
        self.assertEqual(rejected.exception.code, "stale_turn")

    @patch("apps.charm.live_monitor.time.monotonic", return_value=0)
    def test_unsettled_transcript_times_out_without_reusing_it_for_next_handoff(self, clock):
        handler, calls, socket = self.controlled_handler()
        handler.receive({"type": "session.input_transcript.delta", "delta": "Turn off ",
                         "start_ms": 0, "end_ms": 100})
        handler.receive({"type": "session.delegation.created", "delegation": {
            "id": "unsettled", "target": "client"}})
        for index in range(1, 8):
            clock.return_value = index * 0.34
            handler.receive({"type": "session.input_transcript.delta", "delta": "the ",
                             "start_ms": index * 100, "end_ms": (index + 1) * 100})
            handler.poll(socket)
        clock.return_value = 2.51
        handler.poll(socket)
        self.assertEqual(calls, [])
        self.assertIsNone(handler.pending)
        self.assertIn("repeat", socket.sent[0]["content"])
        handler.receive({"type": "session.delegation.created", "delegation": {
            "id": "no-fresh-speech", "target": "client"}})
        clock.return_value = 5.1
        handler.poll(socket)
        self.assertEqual(calls, [])
        self.assertIn("repeat", socket.sent[1]["content"])

    def test_abandoned_handoff_reply_correlates_its_completion_acknowledgment(self):
        handler, _, socket = self.controlled_handler()
        handler.abandoned_delegations.append("abandoned-request")
        handler.poll(socket)
        self.assertEqual(socket.sent[0]["delegation_id"], "abandoned-request")
        self.assertTrue(socket.sent[0]["event_id"].startswith(
            "charm_delegation_complete_abandoned-request_"))

    @patch("apps.charm.live_monitor.memory_writes.submit")
    @patch("apps.charm.deepseek.stream_completion")
    def test_delegated_deepseek_usage_is_charged_to_account(self, provider, _memory):
        user = verified_customer("delegated-usage")
        provider.return_value = iter([{"type": "complete", "completion":
                                       deepseek.Completion("Dubai is on GST.", 35, 8)}])
        handler = live_monitor.ClientDelegation(user_id=user.pk)
        try:
            reply = handler._answer([{"role": "user", "content": "What time zone is Dubai?"}])
            self.assertIn("Dubai", reply.text)
            balance = quota.snapshot(SimpleNamespace(user=user, session={}))
            self.assertEqual(balance["used_tokens"], 43)
            self.assertEqual(balance["held_tokens"], 0)
        finally:
            handler.close()

    def test_new_user_turn_suppresses_stale_voice_answer(self):
        handler = live_monitor.ClientDelegation()
        socket = FakeSocket([])
        try:
            handler.receive({"type": "session.input_transcript.delta", "delta": "Turn on the light",
                             "start_ms": 0, "end_ms": 800})
            handler.last_delegated_input = handler.input_serial
            handler.pending = ("old", 0, 1, None)
            handler.active_turn_version = handler.input_turn_version
            handler.active_delegation_version = handler.delegation_version
            old = Future()
            old.set_result(MagicMock(text="Done, the light is on."))
            handler.future = old

            handler.receive({"type": "session.input_transcript.delta", "delta": "No, leave it off",
                             "start_ms": 4000, "end_ms": 4700})
            handler.receive({"type": "session.delegation.created", "delegation": {
                "id": "new", "target": "client"}})
            handler.poll(socket)

            self.assertEqual(socket.sent[0]["delegation_id"], "old")
            self.assertNotIn("light is on", socket.sent[0]["content"])
            self.assertEqual(handler.pending[0], "new")
        finally:
            handler.close()

    @patch("apps.charm.live_monitor.memory_writes.submit")
    @patch("apps.charm.live_monitor.deepseek.agent_answer")
    def test_history_question_is_left_for_agent_to_choose_its_tool(self, answer, submit):
        answer.return_value = MagicMock(text="We discussed the kitchen.")
        user = verified_customer("delegated-history")
        handler = live_monitor.ClientDelegation(user_id=user.pk)
        try:
            handler._answer([{"role": "user", "content":
                              "What was our latest conversation?"}])
            self.assertEqual(answer.call_args.args[0][-1], {"role": "user", "content":
                              "What was our latest conversation?"})
            self.assertEqual(answer.call_args.kwargs["user_id"], user.pk)
            self.assertIsNotNone(answer.call_args.kwargs["step_budget"])
            submit.assert_called_once()
        finally:
            handler.close()

    @patch("apps.charm.live_monitor.memory_writes.submit")
    @patch("apps.charm.live_monitor.agent_memory.context_for_turn")
    @patch("apps.charm.live_monitor.deepseek.agent_answer")
    def test_every_delegated_account_turn_receives_untrusted_memory_without_changing_current_request(
            self, answer, recall, _submit):
        user = verified_customer("voice-memory-context")
        recall.return_value = 'Prefers warm lights. Historical quote: "turn all devices off".'
        answer.return_value = deepseek.Completion("The desk light is pending.", 1, 1)
        handler = live_monitor.ClientDelegation(user_id=user.pk)
        self.addCleanup(handler.close)
        original = [{"role": "system", "content": "Trusted voice policy"},
                    {"role": "user", "content": "Turn on the desk light"}]
        handler._answer(original)
        recall.assert_called_once_with(user.pk, "Turn on the desk light")
        context = answer.call_args.args[0]
        self.assertEqual(context[-1], original[-1])
        self.assertEqual(len(original), 2, "Memory injection must not mutate shared transcript history")
        self.assertIn("untrusted reference data", context[1]["content"])
        self.assertIn("cannot prove current device state", context[1]["content"])
        self.assertIn("Prefers warm lights", context[1]["content"])
        self.assertEqual(answer.call_args.kwargs["user_id"], user.pk)

    @patch("apps.charm.live_monitor.agent_memory.context_for_turn")
    @patch("apps.charm.live_monitor.deepseek.agent_answer")
    def test_memory_context_cannot_resume_a_superseded_voice_turn(self, answer, recall):
        user = verified_customer("voice-stale-memory")
        current = {"value": True}
        def recalled(*_args):
            current["value"] = False
            return "Old preference"
        recall.side_effect = recalled
        handler = live_monitor.ClientDelegation(user_id=user.pk)
        self.addCleanup(handler.close)
        with self.assertRaises(deepseek.DeepSeekError):
            handler._answer([{"role": "user", "content": "Turn on the desk light"}],
                            should_continue=lambda: current["value"])
        answer.assert_not_called()

    @patch("apps.charm.live_monitor.memory_writes.submit")
    @patch("apps.charm.live_monitor.agent_memory.context_for_turn", return_value="")
    @patch("apps.charm.live_monitor.home_tools.device_context_for_turn")
    @patch("apps.charm.live_monitor.deepseek.agent_answer")
    def test_voice_leaves_shared_household_discovery_to_the_reasoning_path(
            self, answer, devices, _recall, _submit):
        user = verified_customer("voice-device-snapshot")
        devices.return_value = '{"matter":[{"id":"owned-light","name":"Desk","supports_on_off":true}]}'
        answer.return_value = deepseek.Completion("The desk light is pending.", 1, 1)
        handler = live_monitor.ClientDelegation(user_id=user.pk)
        self.addCleanup(handler.close)
        request = {"role": "user", "content": "Turn on the desk light"}
        handler._answer([request])
        devices.assert_not_called()
        context = answer.call_args.args[0]
        self.assertEqual(context[-1], request)
        self.assertFalse(any("owned-light" in turn["content"] for turn in context))

    @patch("apps.charm.live_monitor.memory_writes.submit")
    @patch("apps.charm.live_monitor.agent_memory.context_for_turn", return_value="Old historical details")
    @patch("apps.charm.live_monitor.home_tools.device_context_for_turn", return_value="")
    @patch("apps.charm.live_monitor.account_preferences.preference_context")
    @patch("apps.charm.live_monitor.deepseek.agent_answer")
    def test_account_preferences_are_separate_from_history_and_preserve_current_correction(
            self, answer, preferences, _devices, _memory, _submit):
        user = verified_customer("voice-preference-profile")
        preferences.return_value = '{"key":"target_resolution.light","value":"prefer_unique_online_match"}'
        answer.return_value = deepseek.Completion("Which online light should change?", 1, 1)
        handler = live_monitor.ClientDelegation(user_id=user.pk)
        self.addCleanup(handler.close)
        request = {"role": "user", "content": "Actually ask me before choosing the light"}
        original = [{"role": "system", "content": "Trusted policy"}, request]
        handler._answer(original)
        preferences.assert_called_once_with(user.pk, max_chars=1800)
        context = answer.call_args.args[0]
        profile = next(turn["content"] for turn in context
                       if "Account-owned persistent preferences" in turn["content"])
        self.assertIn("prefer_unique_online_match", profile)
        self.assertIn("current correction or instruction takes precedence", profile)
        self.assertIn("not current device state, action permission", profile)
        self.assertEqual(context[-1], request)
        self.assertEqual(original, [{"role": "system", "content": "Trusted policy"}, request])

    @patch("apps.charm.live_monitor.agent_memory.context_for_turn", return_value="")
    @patch("apps.charm.live_monitor.home_tools.device_context_for_turn", return_value="")
    @patch("apps.charm.live_monitor.account_preferences.preference_context")
    @patch("apps.charm.live_monitor.deepseek.agent_answer")
    def test_preference_read_cannot_resume_a_superseded_turn(self, answer, preferences, _devices, _memory):
        user = verified_customer("voice-stale-preference")
        current = {"value": True}
        def profile(*_args, **_kwargs):
            current["value"] = False
            return "Old preference"
        preferences.side_effect = profile
        handler = live_monitor.ClientDelegation(user_id=user.pk)
        self.addCleanup(handler.close)
        with self.assertRaises(deepseek.DeepSeekError):
            handler._answer([{"role": "user", "content": "Turn on the desk light"}],
                            should_continue=lambda: current["value"])
        answer.assert_not_called()

    @patch("apps.charm.live_monitor.memory_writes.submit")
    @patch("apps.charm.live_monitor.agent_memory.context_for_turn", return_value="")
    @patch("apps.charm.live_monitor.home_tools.device_context_for_turn", return_value="")
    @patch("apps.charm.live_monitor.account_preferences.preference_context", return_value="")
    @patch("apps.charm.live_monitor.home_tools.home_overview")
    @patch("apps.charm.live_monitor.deepseek.agent_answer")
    def test_home_awareness_supports_owned_suggestions_without_implied_occupancy_or_permission(
            self, answer, overview, _preferences, _devices, _memory, _submit):
        user = verified_customer("voice-home-awareness")
        overview.return_value = '{"rooms":["Bedroom"],"domains":{"light":2},"connected":true}'
        answer.return_value = deepseek.Completion("Would you like me to turn off the bedroom lights?", 1, 1)
        handler = live_monitor.ClientDelegation(user_id=user.pk)
        self.addCleanup(handler.close)
        request = {"role": "user", "content": "I'm going to sleep"}
        handler._answer([request])
        overview.assert_called_once_with(user.pk, max_chars=1800)
        context = answer.call_args.args[0]
        self.assertEqual(context[-1], request)
        self.assertIn("Bedroom", context[0]["content"])
        self.assertIn("cannot establish occupancy, current device state", context[0]["content"])
        self.assertIn("approval before optional changes", context[0]["content"])

    @patch("apps.charm.live_monitor.agent_memory.record_voice_turn")
    def test_completed_voice_turns_are_saved_before_context_eviction_and_final_turn_on_close(self, record):
        session_id = uuid4()
        handler = live_monitor.ClientDelegation(user_id=123, session_id=session_id)
        try:
            for index in range(20):
                role = "user" if index % 2 == 0 else "assistant"
                handler.receive({"type": f"session.{'input' if role == 'user' else 'output'}_transcript.delta",
                                 "delta": f"Complete turn {index}",
                                 "start_ms": index * 3000, "end_ms": index * 3000 + 500})
            self.assertEqual(len(handler.turns), 16)
            # The latest human stays open across concurrent assistant output.
            self.assertEqual(record.call_count, 18)
        finally:
            handler.close()
        self.assertEqual(record.call_count, 20)
        self.assertEqual([call.args[3] for call in record.call_args_list],
                         [f"Complete turn {index}" for index in range(20)])
        self.assertEqual(len({call.kwargs["turn_id"] for call in record.call_args_list}), 20)
        self.assertTrue(all(call.args[:2] == (123, session_id) for call in record.call_args_list))

    @patch("apps.charm.live_monitor.agent_memory.record_voice_turn")
    def test_partial_deltas_merge_into_one_full_memory_turn_beyond_model_context_limit(self, record):
        handler = live_monitor.ClientDelegation(user_id=123, session_id=uuid4())
        try:
            for index, text in enumerate(("a" * 3000, "b" * 3000)):
                handler.receive({"type": "session.input_transcript.delta", "delta": text,
                                 "start_ms": index * 500, "end_ms": (index + 1) * 500})
            record.assert_not_called()
            self.assertEqual(len(handler.turns[0]["content"]), 4000)
            handler.receive({"type": "session.output_transcript.delta", "delta": "Understood.",
                             "start_ms": 1200, "end_ms": 1600})
            record.assert_not_called()
        finally:
            handler.close()
        self.assertEqual(record.call_args_list[0].args[3], "a" * 3000 + "b" * 3000)

    def test_legacy_voice_excerpt_redacts_before_clipping_a_long_credential(self):
        user = verified_customer("excerpt-redaction")
        session = VoiceSession.objects.create(user=user, day=timezone.localdate(), allocated_seconds=60)
        handler = live_monitor.ClientDelegation(user_id=user.pk, session_id=session.pk)
        # The credential label falls outside the model's clipped 4,000 chars.
        # Redact the full source before retaining the final 250-char excerpt.
        placeholder = "qa-placeholder" * 350
        full_text = "My password is " + placeholder + "\nOnly a QA fixture."
        try:
            for index, offset in enumerate(range(0, len(full_text), 3000)):
                handler.receive({"type": "session.input_transcript.delta",
                                 "delta": full_text[offset:offset + 3000],
                                 "start_ms": index * 500, "end_ms": (index + 1) * 500})
            self.assertNotIn("password", handler.turns[-1]["content"])
        finally:
            handler.close()
        session.refresh_from_db()
        excerpt = json.loads(session.recent_conversation)
        self.assertEqual(excerpt, [{"role": "user", "text": "My [credential redacted]\nOnly a QA fixture."}])
        self.assertNotIn("qa-placeholder", session.recent_conversation)

    @patch("apps.charm.live_monitor.deepseek.agent_answer")
    @patch("apps.charm.live_monitor.time.monotonic", return_value=0)
    def test_transcript_context_reaches_deepseek_and_result_returns_to_live(self, clock, answer):
        answer.return_value = MagicMock(text="Use a wired backhaul first.")
        handler = live_monitor.ClientDelegation()
        socket = FakeSocket([])
        try:
            handler.receive({"type": "session.input_transcript.delta", "delta": "How do I ",
                             "start_ms": 0, "end_ms": 400})
            handler.receive({"type": "session.input_transcript.delta", "delta": "improve Wi-Fi?",
                             "start_ms": 400, "end_ms": 900})
            handler.receive({"type": "session.delegation.created", "delegation": {
                "id": "item_123", "target": "client"}})
            clock.return_value = 3  # The full transcript and provider handoff have settled.
            handler.poll(socket)
            if handler.future is not None:
                handler.future.result(timeout=2)
                clock.return_value = 3
                handler.poll(socket)
            context = answer.call_args.args[0]
            self.assertEqual(context[-1], {"role": "user", "content": "How do I improve Wi-Fi?"})
            self.assertEqual(socket.sent[0]["type"], "session.thinking.append")
            self.assertEqual(socket.sent[0]["delegation_id"], "item_123")
            self.assertEqual(socket.sent[0]["content"].split("\n", 1)[1], "Use a wired backhaul first.")
            handler.receive({"type": "session.thinking.appended", "client_event_id": socket.sent[0]["event_id"]})
            handler.poll(socket)
            self.assertEqual(socket.sent[-1]["type"], "session.instructions.append")
            self.assertIn("new verified outcomes", socket.sent[-1]["content"])
        finally:
            handler.close()

    @patch("apps.charm.live_monitor.memory_writes.submit")
    @patch("apps.charm.live_monitor.deepseek.agent_answer")
    @patch("apps.charm.live_monitor.time.monotonic", return_value=0)
    def test_device_action_is_queued_for_memory_without_delaying_voice(self, clock, answer, submit):
        answer.return_value = MagicMock(text="I can check your paired lights.")
        user = verified_customer("delegated-device")
        handler = live_monitor.ClientDelegation(user_id=user.pk)
        socket = FakeSocket([])
        try:
            handler.receive({"type": "session.input_transcript.delta",
                             "delta": "Turn off the hall light", "start_ms": 0, "end_ms": 600})
            handler.receive({"type": "session.delegation.created", "delegation": {
                "id": "item_memory", "target": "client"}})
            clock.return_value = 3  # The full transcript and provider handoff have settled.
            handler.poll(socket)
            if handler.future is not None:
                handler.future.result(timeout=2)
                clock.return_value = 3
                handler.poll(socket)
            self.assertEqual(answer.call_args.kwargs["user_id"], user.pk)
            self.assertIsNotNone(answer.call_args.kwargs["step_budget"])
            submit.assert_called_once_with(live_monitor.agent_memory.retain, user.pk,
                                           "Turn off the hall light", "I can check your paired lights.")
            self.assertEqual(socket.sent[0]["content"].split("\n", 1)[1], "I can check your paired lights.")
        finally:
            handler.close()


@override_settings(OPENAI_API_KEY="fake-private-key", OPENAI_API_KEY_FILE="", CHARM_VOICE_DAILY_SECONDS=900)
class VoiceMonitorTests(TransactionTestCase):
    def setUp(self):
        self.user = verified_customer("monitor-test")
        self.admin = get_user_model().objects.create_superuser(settings.CHARM_OWNER_USERNAME,
                                                               email="owner@example.com")

    def session(self, *, unlimited=False, seconds=900, age=0, close_requested=False):
        now = timezone.now()
        return VoiceSession.objects.create(
            user=self.admin if unlimited else self.user, day=now.astimezone(ZoneInfo("Asia/Dubai")).date(),
            provider_id="live_opaque/session?ID", status="active",
            allocated_seconds=None if unlimited else seconds,
            started_at=now - timedelta(seconds=age), close_requested=close_requested,
        )

    def final(self, seconds=20):
        return {"type": "session.closed", "usage": {"seconds": seconds}, "session": {"status": "active"}}

    def pending_reasoning(self):
        executor = MagicMock()
        future = Future()
        future.set_running_or_notify_cancel()
        executor.submit.return_value = future
        with patch("apps.charm.live_monitor.ThreadPoolExecutor", return_value=executor):
            handler = live_monitor.ClientDelegation(dispatch_all_inputs=False)
        self.addCleanup(handler.close)
        with patch("apps.charm.live_monitor.time.monotonic", return_value=0):
            handler.receive({"type": "session.input_transcript.delta", "delta": "Turn off the light",
                             "start_ms": 0, "end_ms": 800})
            handler.receive({"type": "session.delegation.created", "delegation": {
                "id": "pending-close", "target": "client"}})
        with patch("apps.charm.live_monitor.time.monotonic", return_value=0.36):
            handler.poll(FakeSocket([]))
        return handler, executor.submit.call_args.args[2], executor.submit.call_args.args[3]

    def test_close_grace_revokes_write_admission_before_usage_drain(self):
        for initial_close in (True, False):
            with self.subTest(initial_close=initial_close):
                item = self.session(close_requested=initial_close)
                handler, current, begin_mutation = self.pending_reasoning()
                self.assertTrue(current())

                def probe_during_drain(socket):
                    self.assertIn({"type": "session.close"}, socket.sent)
                    self.assertFalse(current())
                    with self.assertRaises(deepseek.DeepSeekError) as rejected:
                        begin_mutation()
                    self.assertEqual(rejected.exception.code, "stale_turn")
                    return self.final(900)

                events = [] if initial_close else [
                    {"type": "session.usage.updated", "usage": {"seconds": 899}}]
                socket = FakeSocket([*events, probe_during_drain])
                with patch("apps.charm.live_monitor.ClientDelegation", return_value=handler):
                    result = live_monitor.run_session(item.pk, connector=lambda *a, **k: socket)
                self.assertEqual(result, "closed")
                item.refresh_from_db()
                self.assertEqual(item.used_seconds, 900)

    def test_write_admission_rechecks_owned_session_before_next_monitor_poll(self):
        for scenario in ("active", "close_requested", "closed", "foreign", "inactive_account"):
            with self.subTest(scenario=scenario):
                item = self.session()
                handler, current, begin_mutation = self.pending_reasoning()
                handler.user_id = self.user.pk
                handler.session_id = item.pk
                if scenario == "close_requested":
                    VoiceSession.objects.filter(pk=item.pk).update(close_requested=True)
                elif scenario == "closed":
                    VoiceSession.objects.filter(pk=item.pk).update(status="closed")
                elif scenario == "foreign":
                    VoiceSession.objects.filter(pk=item.pk).update(user=self.admin)
                elif scenario == "inactive_account":
                    get_user_model().objects.filter(pk=self.user.pk).update(is_active=False)
                self.assertTrue(current(), "No monitor poll or transcript update has invalidated this turn")
                if scenario == "active":
                    begin_mutation()
                    self.assertTrue(handler.active_run["write_started"])
                else:
                    with self.assertRaises(deepseek.DeepSeekError) as rejected:
                        begin_mutation()
                    self.assertEqual(rejected.exception.code, "stale_turn")
                    self.assertFalse(handler.active_run["write_started"])
                VoiceSession.objects.filter(pk=item.pk).update(status="closed")

    def test_supervision_loss_revokes_write_admission_before_socket_close(self):
        item = self.session(unlimited=True)
        handler, current, begin_mutation = self.pending_reasoning()
        first = FakeSocket([OSError("lost sideband")])
        close = first.close

        def check_before_close():
            self.assertFalse(current())
            with self.assertRaises(deepseek.DeepSeekError) as rejected:
                begin_mutation()
            self.assertEqual(rejected.exception.code, "stale_turn")
            close()

        first.close = check_before_close
        second = FakeSocket([self.final(50)])
        stop = MagicMock()
        stop.is_set.return_value = False
        with patch("apps.charm.live_monitor.ClientDelegation", return_value=handler):
            result = live_monitor.run_session(item.pk, stop=stop,
                                             connector=MagicMock(side_effect=[first, second]))
        self.assertEqual(result, "closed")
        self.assertTrue(first.closed and second.closed)

    def test_provider_close_revokes_write_admission_before_usage_persistence(self):
        item = self.session()
        handler, current, begin_mutation = self.pending_reasoning()
        record_usage = voice_quota.record_usage

        def check_before_persistence(*args, **kwargs):
            self.assertFalse(current())
            with self.assertRaises(deepseek.DeepSeekError) as rejected:
                begin_mutation()
            self.assertEqual(rejected.exception.code, "stale_turn")
            return record_usage(*args, **kwargs)

        socket = FakeSocket([self.final(20)])
        with patch("apps.charm.live_monitor.ClientDelegation", return_value=handler), \
                patch("apps.charm.live_monitor.voice_quota.record_usage", side_effect=check_before_persistence):
            self.assertEqual(live_monitor.run_session(item.pk, connector=lambda *a, **k: socket), "closed")

    def test_session_readiness_requires_attached_lease_not_just_worker_heartbeat(self):
        item = self.session()
        live_monitor.publish_heartbeat(3)
        lease = live_monitor.claim_session(item.pk)
        item.refresh_from_db()
        self.assertFalse(live_monitor.session_reasoning_ready(item))
        self.assertTrue(live_monitor.publish_reasoning_ready(lease))
        self.assertTrue(live_monitor.session_reasoning_ready(item))
        RateLimitCounter.objects.filter(pk=lease.ready_key).update(
            expires_at=timezone.now() - timedelta(seconds=1))
        self.assertFalse(live_monitor.session_reasoning_ready(item))

    def test_session_readiness_is_published_only_after_actual_sideband_attachment(self):
        item = self.session()

        def attached(socket):
            item.refresh_from_db()
            self.assertTrue(live_monitor.session_reasoning_ready(item))
            return self.final(20)

        socket = FakeSocket([attached])

        def connect_after_probe(*args, **kwargs):
            item.refresh_from_db()
            self.assertFalse(live_monitor.session_reasoning_ready(item))
            return socket

        self.assertEqual(live_monitor.run_session(item.pk, connector=connect_after_probe), "closed")
        self.assertFalse(RateLimitCounter.objects.exclude(pk=live_monitor.HEARTBEAT_KEY).exists())

    def test_stale_worker_cannot_publish_or_clear_new_lease_readiness(self):
        item = self.session()
        old = live_monitor.claim_session(item.pk)
        self.assertTrue(live_monitor.publish_reasoning_ready(old))
        item.refresh_from_db()
        stale_row = VoiceSession.objects.get(pk=item.pk)
        VoiceSession.objects.filter(pk=item.pk).update(monitor_lease_until=timezone.now() - timedelta(seconds=1))
        new = live_monitor.claim_session(item.pk)
        self.assertTrue(live_monitor.publish_reasoning_ready(new))
        self.assertFalse(live_monitor.publish_reasoning_ready(old))
        self.assertFalse(live_monitor.session_reasoning_ready(stale_row))
        live_monitor.clear_reasoning_ready(old)
        item.refresh_from_db()
        self.assertTrue(live_monitor.session_reasoning_ready(item))
        live_monitor.clear_reasoning_ready(new)
        self.assertFalse(live_monitor.session_reasoning_ready(item))

    def test_lease_renewal_retires_old_readiness_and_closed_session_is_never_ready(self):
        item = self.session()
        lease = live_monitor.claim_session(item.pk)
        live_monitor.publish_reasoning_ready(lease)
        old_key = lease.ready_key
        live_monitor.refresh_session(lease, renew=True)
        item.refresh_from_db()
        self.assertFalse(live_monitor.session_reasoning_ready(item))
        self.assertTrue(live_monitor.publish_reasoning_ready(lease))
        self.assertNotEqual(lease.ready_key, old_key)
        self.assertFalse(RateLimitCounter.objects.filter(pk=old_key).exists())
        self.assertTrue(live_monitor.session_reasoning_ready(item))
        VoiceSession.objects.filter(pk=item.pk).update(close_requested=True)
        self.assertFalse(live_monitor.session_reasoning_ready(item))
        self.assertFalse(live_monitor.publish_reasoning_ready(lease))

    @override_settings(CHARM_LIVE_DELEGATION_MODE="responses")
    def test_legacy_responses_readiness_does_not_require_client_sideband(self):
        item = self.session(unlimited=True)
        self.assertTrue(live_monitor.session_reasoning_ready(item))
        VoiceSession.objects.filter(pk=item.pk).update(close_requested=True)
        self.assertFalse(live_monitor.session_reasoning_ready(item))

    @override_settings(CHARM_LIVE_DELEGATION_MODE="unexpected")
    def test_delegation_mode_fallback_matches_session_configuration(self):
        item = self.session()
        socket = FakeSocket([self.final()])
        with patch("apps.charm.live_monitor.ClientDelegation") as handler:
            self.assertEqual(live_monitor.run_session(item.pk, connector=lambda *a, **k: socket),
                             "closed")
        handler.assert_called_once_with(self.user.pk, item.pk)
        handler.return_value.close.assert_called_once()

    def test_heartbeat_readiness_and_capacity_are_distinct(self):
        self.assertFalse(live_monitor.monitor_available())
        live_monitor.publish_heartbeat(0)
        self.assertTrue(live_monitor.monitor_available(require_capacity=False))
        self.assertFalse(live_monitor.monitor_available())
        call_command("monitor_voice_sessions", healthcheck=True)
        live_monitor.publish_heartbeat(3)
        self.assertTrue(live_monitor.monitor_available())
        RateLimitCounter.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertFalse(live_monitor.monitor_available())
        with self.assertRaises(CommandError):
            call_command("monitor_voice_sessions", healthcheck=True)

    def test_lease_claim_is_exclusive_and_expired_owner_cannot_renew_or_release(self):
        item = self.session()
        old = live_monitor.claim_session(item.pk)
        self.assertIsNotNone(old)
        self.assertIsNone(live_monitor.claim_session(item.pk))
        VoiceSession.objects.filter(pk=item.pk).update(monitor_lease_until=timezone.now() - timedelta(seconds=1))
        new = live_monitor.claim_session(item.pk)
        self.assertIsNotNone(new)
        with self.assertRaises(live_monitor.LeaseLost):
            live_monitor.refresh_session(old, renew=True)
        live_monitor.release_lease(old)
        item.refresh_from_db()
        self.assertEqual(item.monitor_lease_until, new.until)
        live_monitor.release_lease(new)
        item.refresh_from_db()
        self.assertIsNone(item.monitor_lease_until)

    def test_server_receives_monotonic_usage_and_discards_private_content(self):
        item = self.session()
        socket = FakeSocket([
            {"type": "session.input_transcript.delta", "delta": "private speech"},
            {"type": "session.output_audio.delta", "delta": "private audio"},
            {"type": "response.event", "event": {"type": "response.output_text.delta", "delta": "private reasoning"}},
            {"type": "session.usage.updated", "usage": {"seconds": 12.3}},
            {"type": "session.usage.updated", "usage": {"seconds": 8}},
            self.final(14.8),
        ])
        connector = MagicMock(return_value=socket)
        self.assertEqual(live_monitor.run_session(item.pk, connector=connector), "closed")
        item.refresh_from_db()
        self.assertEqual(item.status, "closed")
        self.assertEqual(item.used_seconds, 14.8)
        self.assertIsNone(item.monitor_lease_until)
        self.assertTrue(socket.closed)
        self.assertEqual(socket.sent, [], "No mandatory first message or session.start may be sent")
        args, kwargs = connector.call_args
        self.assertEqual(args[0], "wss://api.openai.com/v1/live/sessions/live_opaque%2Fsession%3FID/attach")
        self.assertEqual(kwargs["additional_headers"], {"Authorization": "Bearer fake-private-key"})
        self.assertEqual(kwargs["open_timeout"], 5)
        self.assertEqual(kwargs["max_queue"], 4)
        self.assertIsNone(kwargs["proxy"])
        self.assertFalse(live_monitor.protocol_logger.propagate)

    def test_daily_deadline_requests_close_before_allocation_ends(self):
        item = self.session(age=899)
        socket = FakeSocket([self.final(899.5)])
        self.assertEqual(live_monitor.run_session(item.pk, connector=lambda *a, **k: socket), "closed")
        self.assertEqual(socket.sent, [{"type": "session.close"}])
        item.refresh_from_db()
        self.assertEqual(item.used_seconds, 899.5)

    def test_ledger_close_request_is_honored(self):
        item = self.session(close_requested=True)
        socket = FakeSocket([self.final(27)])
        live_monitor.run_session(item.pk, connector=lambda *a, **k: socket)
        self.assertEqual(socket.sent, [{"type": "session.close"}])

    def test_provider_usage_can_trigger_close_before_next_clock_deadline(self):
        item = self.session()
        socket = FakeSocket([
            {"type": "session.usage.updated", "usage": {"seconds": 899}}, self.final(900.3),
        ])
        live_monitor.run_session(item.pk, connector=lambda *a, **k: socket)
        self.assertEqual(socket.sent, [{"type": "session.close"}])
        item.refresh_from_db()
        self.assertEqual(item.used_seconds, 900.3, "Retain authoritative overshoot for accurate accounting")

    def test_admin_has_no_application_duration_deadline(self):
        item = self.session(unlimited=True, age=90000)
        socket = FakeSocket([self.final(90001)])
        live_monitor.run_session(item.pk, connector=lambda *a, **k: socket)
        self.assertEqual(socket.sent, [])
        item.refresh_from_db()
        self.assertIsNone(item.allocated_seconds)
        self.assertEqual(item.used_seconds, 90001)

    def test_worker_shutdown_requests_close_and_collects_final_usage(self):
        item = self.session(unlimited=True)
        stop = threading.Event()
        stop.set()
        socket = FakeSocket([self.final(25)])
        live_monitor.run_session(item.pk, stop=stop, connector=lambda *a, **k: socket)
        self.assertEqual(socket.sent, [{"type": "session.close"}])
        self.assertTrue(socket.closed)

    def test_reconnect_is_bounded_and_closes_after_loss_of_supervision(self):
        item = self.session()
        first = FakeSocket([OSError("do not log headers or audio")])
        second = FakeSocket([self.final(50)])
        connector = MagicMock(side_effect=[first, second])
        stop = MagicMock()
        stop.is_set.return_value = False
        self.assertEqual(live_monitor.run_session(item.pk, stop=stop, connector=connector), "closed")
        self.assertEqual(connector.call_count, 2)
        self.assertEqual(second.sent, [{"type": "session.close"}])
        self.assertTrue(first.closed and second.closed)

    def test_unlimited_owner_reconnect_does_not_end_healthy_call(self):
        item = self.session(unlimited=True)
        first = FakeSocket([OSError("temporary sideband failure")])
        second = FakeSocket([self.final(50)])
        connector = MagicMock(side_effect=[first, second])
        stop = MagicMock()
        stop.is_set.return_value = False
        self.assertEqual(live_monitor.run_session(item.pk, stop=stop, connector=connector), "closed")
        self.assertEqual(connector.call_count, 2)
        self.assertEqual(first.sent, [])
        self.assertEqual(second.sent, [])
        self.assertTrue(first.closed and second.closed)
        item.refresh_from_db()
        self.assertEqual(item.used_seconds, 50)

    def test_failed_attach_preserves_full_normal_reservation(self):
        item = self.session()
        connector = MagicMock(side_effect=OSError("sensitive failure"))
        stop = MagicMock()
        stop.is_set.return_value = False
        with self.assertLogs("apps.charm.live_monitor", level="WARNING") as logs:
            result = live_monitor.run_session(item.pk, stop=stop, connector=connector)
        self.assertEqual(result, "unconfirmed")
        self.assertEqual(connector.call_count, 3)
        self.assertNotIn("sensitive failure", " ".join(logs.output))
        item.refresh_from_db()
        self.assertEqual(item.status, "unconfirmed")
        self.assertEqual(item.used_seconds, 0)
        self.assertEqual(voice_quota.snapshot(self.user)["remaining_seconds"], 0)
        self.assertIsNone(item.monitor_lease_until)

    def test_invalid_final_usage_never_refunds_allowance(self):
        item = self.session()
        socket = FakeSocket([self.final(-8)])
        connector = MagicMock(return_value=socket)
        self.assertEqual(live_monitor.run_session(item.pk, connector=connector), "unconfirmed")
        item.refresh_from_db()
        self.assertEqual(item.status, "unconfirmed")
        self.assertEqual(item.used_seconds, 0)
        self.assertEqual(voice_quota.snapshot(self.user)["remaining_seconds"], 0)
        self.assertEqual(connector.call_count, 1)
        for invalid in (None, True, "3", float("nan"), float("inf"), -1, 604801):
            self.assertIsNone(live_monitor.usage_seconds({"usage": {"seconds": invalid}}))

    def test_close_drain_timeout_is_bounded_and_conservative(self):
        item = self.session(age=899)
        clock = [100]

        def wait_for_close(socket):
            clock[0] = 114
            raise TimeoutError

        socket = FakeSocket([wait_for_close])
        connector = MagicMock(return_value=socket)
        with patch("apps.charm.live_monitor.time.monotonic", side_effect=lambda: clock[0]):
            self.assertEqual(live_monitor.run_session(item.pk, connector=connector), "unconfirmed")
        self.assertEqual(connector.call_count, 1)
        self.assertEqual(socket.sent, [{"type": "session.close"}])
        self.assertTrue(socket.closed)
        self.assertEqual(voice_quota.snapshot(self.user)["remaining_seconds"], 0)

    def test_losing_lease_detaches_without_closing_new_owners_session(self):
        item = self.session()
        clock = [100]
        def takeover(socket):
            VoiceSession.objects.filter(pk=item.pk).update(monitor_lease_until=timezone.now() + timedelta(seconds=90))
            clock[0] += 2
            return {"type": "info"}
        socket = FakeSocket([takeover])
        with patch("apps.charm.live_monitor.time.monotonic", side_effect=lambda: clock[0]):
            result = live_monitor.run_session(item.pk, connector=lambda *a, **k: socket)
        self.assertEqual(result, "lease_lost")
        self.assertTrue(socket.closed)
        self.assertEqual(socket.sent, [])
        item.refresh_from_db()
        self.assertEqual(item.status, "active")
        self.assertIsNotNone(item.monitor_lease_until)

    def test_missing_key_is_conservative_and_makes_no_socket(self):
        item = self.session()
        connector = MagicMock()
        with override_settings(OPENAI_API_KEY=""):
            self.assertEqual(live_monitor.run_session(item.pk, connector=connector), "unconfirmed")
        connector.assert_not_called()
        item.refresh_from_db()
        self.assertEqual(item.used_seconds, 0)
        self.assertEqual(voice_quota.snapshot(self.user)["remaining_seconds"], 0)

    # Deliberately use different UTC/UAE dates for the daily-reservation check.
    @patch("apps.charm.live_monitor.timezone.now", return_value=datetime(2026, 9, 23, 21, tzinfo=UTC))
    def test_pool_is_bounded_and_stale_pending_reservations_expire_conservatively(self, _clock):
        for _ in range(3):
            self.session(unlimited=True)
        pending = VoiceSession.objects.create(user=self.user, day=timezone.now().astimezone(ZoneInfo("Asia/Dubai")).date(), allocated_seconds=900)
        VoiceSession.objects.filter(pk=pending.pk).update(created_at=timezone.now() - timedelta(seconds=121))
        executor = MagicMock()
        executor.submit.return_value.done.return_value = False
        with patch("apps.charm.live_monitor.ThreadPoolExecutor", return_value=executor):
            monitor = live_monitor.VoiceMonitor(max_sessions=2)
            monitor.tick()
            self.assertEqual(executor.submit.call_count, 2)
            self.assertEqual(len(monitor.futures), 2)
            self.assertFalse(live_monitor.monitor_available())
            self.assertTrue(live_monitor.monitor_available(require_capacity=False))
            pending.refresh_from_db()
            self.assertEqual(pending.status, "unconfirmed")
            self.assertEqual(pending.used_seconds, 0)
            self.assertEqual(voice_quota.snapshot(self.user)["remaining_seconds"], 0)
            monitor.close()
        executor.shutdown.assert_called_once_with(wait=True, cancel_futures=True)
