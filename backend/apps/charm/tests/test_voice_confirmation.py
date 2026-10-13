"""Confirmation handoff and stale-turn checks, with no provider/device calls."""
from concurrent.futures import Future
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from .. import deepseek, live, live_monitor
from .test_live_monitor import FakeSocket


class VoiceConfirmationTests(SimpleTestCase):
    def setUp(self):
        self.executor = MagicMock()
        self.calls = []

        def submit(function, *args):
            future = Future()
            future.set_running_or_notify_cancel()
            self.calls.append((args, future))
            return future

        self.executor.submit.side_effect = submit
        with patch.object(live_monitor, "ThreadPoolExecutor", return_value=self.executor):
            self.handler = live_monitor.ClientDelegation(dispatch_all_inputs=False)
        self.addCleanup(self.handler.close)
        self.socket = FakeSocket([])
        self.clock = patch.object(live_monitor.time, "monotonic", return_value=0).start()
        self.addCleanup(patch.stopall)

    def user(self, text, start=0, end=800):
        self.handler.receive({"type": "session.input_transcript.delta", "delta": text,
                              "start_ms": start, "end_ms": end})

    def assistant(self, text):
        self.handler.receive({"type": "session.output_transcript.delta", "delta": text,
                              "start_ms": 800, "end_ms": 1000})

    def delegate(self, identifier):
        self.handler.receive({"type": "session.delegation.created", "delegation": {
            "id": identifier, "target": "client"}})

    def poll(self, moment=None):
        if moment is not None:
            self.clock.return_value = moment
        self.handler.poll(self.socket)

    def finish(self, text, *, needs_confirmation=False):
        self.calls[-1][1].set_result(deepseek.Completion(
            text, 1, 1, needs_confirmation=needs_confirmation))
        self.poll()

    def acknowledge_results(self):
        for delivery in self.handler.result_deliveries[:]:
            for event_id in tuple(delivery["pending_events"]):
                self.handler.receive({"type": "session.thinking.appended", "client_event_id": event_id})
        self.poll()

    def quiet_result(self, identifier):
        parts = [event["content"].split("\n", 1)[1] for event in self.socket.sent
                 if event["type"] == "session.thinking.append"
                 and event["delegation_id"] == identifier]
        return "".join(parts)

    def clarify(self):
        self.user("Turn the light on for five seconds, then off.")
        self.delegate("original-request")
        self.poll(0.36)
        self.finish("Do you mean the living room light for five seconds?",
                    needs_confirmation=True)
        self.assertEqual(len(self.calls), 1)

    def confirmation(self, response="Nam, nam"):
        self.clock.return_value = 1
        self.user(response, start=1200, end=1800)
        self.poll(1.36)
        self.assertEqual(len(self.calls), 1)
        self.poll(3.5)
        self.assertEqual(len(self.calls), 2)

    def test_short_confirmation_reaches_reasoning_with_original_request_and_question(self):
        self.clarify()
        self.assistant("Okay, I will turn it on.")  # Unverified frontend prose.
        self.confirmation()
        context = self.calls[1][0][0]
        self.assertEqual(context[-1], {"role": "user", "content": "Nam, nam"})
        self.assertEqual(context[-2], {"role": "assistant", "content":
                                      "Do you mean the living room light for five seconds?"})
        self.assertIn("Turn the light on for five seconds, then off.",
                      [turn["content"] for turn in context if turn["role"] == "user"])
        self.assertIn("not an execution receipt or user permission", context[0]["content"])
        # The bridge has only submitted reasoning; it never operates a device.
        self.assertFalse(self.handler.active_run["write_started"])

    def test_confirmation_refusal_and_correction_are_not_parsed_as_permission(self):
        for response in ("Yes", "No, leave it off", "Actually, make it ten seconds", "شكراً"):
            with self.subTest(response=response):
                self.handler.confirmation = {"request": "Turn the light on for five seconds.",
                                             "question": "Which light?", "expires": 120}
                self.clock.return_value += 1
                self.user(response, start=10000 + self.handler.input_serial * 3000,
                          end=11000 + self.handler.input_serial * 3000)
                self.poll(self.clock.return_value + live_monitor.TRANSCRIPT_SETTLE_SECONDS)
                self.assertEqual(self.calls[-1][0][0][-1]["content"], response)
                self.assertFalse(self.handler.active_run["write_started"])
                self.finish("No change was made.")

    def test_question_words_without_backend_flag_do_not_arm_continuation(self):
        self.user("What can you do?")
        self.delegate("ordinary-question")
        self.poll(0.36)
        self.finish("Would you like to discuss your setup?")
        self.user("Yes", start=2000, end=2500)
        self.poll(1)
        self.assertIsNone(self.handler.confirmation)
        self.assertEqual(len(self.calls), 1)

    def test_frontend_speech_alone_cannot_trigger_confirmation(self):
        self.clarify()
        self.assistant("Yes, I will switch it on and then off.")
        self.poll(1)
        self.assertEqual(len(self.calls), 1)
        self.assertIsNone(self.handler.pending)

    def test_confirmation_window_expires_without_reusing_the_old_request(self):
        self.clarify()
        self.clock.return_value = 121
        self.user("Yes", start=120000, end=120500)
        self.poll(122)
        self.assertIsNone(self.handler.confirmation)
        self.assertIsNone(self.handler.pending)
        self.assertEqual(len(self.calls), 1)

    def test_idle_poll_discards_expired_clarification(self):
        self.clarify()
        self.poll(121)
        self.assertIsNone(self.handler.confirmation)
        self.assertEqual(len(self.calls), 1)

    def test_invalidation_clears_pending_clarification(self):
        self.clarify()
        self.handler.invalidate()
        self.user("Yes", start=2500, end=3000)
        self.poll(1)
        self.assertIsNone(self.handler.confirmation)
        self.assertEqual(len(self.calls), 1)

    def test_closed_bridge_accepts_no_new_confirmation_or_tool_admission(self):
        self.clarify()
        self.confirmation()
        current, begin_mutation = self.calls[1][0][1:3]
        self.handler.close()
        self.assertFalse(current())
        with self.assertRaises(deepseek.DeepSeekError) as rejected:
            begin_mutation()
        self.assertEqual(rejected.exception.code, "stale_turn")
        self.user("Yes", start=4000, end=4500)
        self.delegate("after-close")
        self.poll(4)
        self.assertEqual(len(self.calls), 2)

    def test_frontend_handoff_before_reasoning_coalesces_same_request(self):
        self.clarify()
        self.clock.return_value = 1
        self.user("Yes", start=1200, end=1800)
        automatic_id = self.handler.pending[0]
        request_id = self.handler.request_identifiers[automatic_id]
        self.delegate("front-confirmation")
        self.poll(1.36)
        self.assertEqual(len(self.calls), 1)
        self.poll(3.5)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[1][0][3], request_id)
        self.finish("The command is queued; its result is unconfirmed.")
        self.assertEqual(self.socket.sent[-1]["delegation_id"], "front-confirmation")

    def test_frontend_handoff_during_reasoning_does_not_invalidate_or_repeat(self):
        self.clarify()
        self.confirmation()
        current = self.calls[1][0][1]
        request_id = self.calls[1][0][3]
        self.delegate("late-front-confirmation")
        self.assertTrue(current())
        self.poll(6)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.handler.request_identifiers["late-front-confirmation"], request_id)
        self.finish("The timer is waiting for a confirmed ON result.")
        self.assertEqual(self.socket.sent[-1]["delegation_id"], "late-front-confirmation")

    def test_automatic_answer_reconciles_before_output_transcript_arrives(self):
        self.clarify()
        self.confirmation()
        self.finish("No action was approved.")
        self.assertEqual(self.socket.sent[-1]["type"], "session.thinking.append")
        self.assertTrue(self.socket.sent[-1]["content"].endswith("No action was approved."))
        self.acknowledge_results()
        result = self.socket.sent[-1]
        self.assertEqual(result["type"], "session.instructions.append")
        self.assertIn("stay quiet", result["content"])
        self.assertIsNone(result["delegation_id"])
        self.assertTrue(result["event_id"].startswith("charm_delegation_complete_charm_confirmation_"))

    def test_automatic_confirmation_waits_full_settle_window_before_write_admission(self):
        self.clarify()
        self.clock.return_value = 1
        self.user("Yes", start=1200, end=1800)
        self.poll(1.35)
        self.assertEqual(len(self.calls), 1)
        self.assertIsNone(self.handler.future)
        self.poll(3.49)
        self.assertEqual(len(self.calls), 1)
        self.poll(3.5)
        self.assertEqual(len(self.calls), 2)
        self.calls[1][0][2]()
        self.assertTrue(self.handler.active_run["write_started"])

    def test_continuation_near_settle_deadline_fails_without_prefix_execution(self):
        self.clarify()
        self.clock.return_value = 1
        self.user("Yes", start=1200, end=1800)
        self.poll(1.36)
        self.clock.return_value = 3.4  # 2.4 seconds after the first fragment.
        self.user(" but leave it off", start=1800, end=2600)
        self.poll(3.5)
        self.poll(3.76)
        self.assertEqual(len(self.calls), 1)
        self.assertIsNone(self.handler.pending)
        self.assertIn("repeat it in full", self.socket.sent[-1]["content"])

    def test_coalesced_frontend_handoff_cannot_shorten_automatic_settling(self):
        self.clarify()
        self.clock.return_value = 1
        self.user("Yes", start=1200, end=1800)
        self.clock.return_value = 1.2
        self.delegate("early-front-confirmation")
        self.poll(1.6)
        self.poll(3.5)
        self.assertEqual(len(self.calls), 1)
        self.poll(3.7)
        self.assertEqual(len(self.calls), 2)
        self.finish("The timer is saved and waiting for the ON receipt.")
        self.assertEqual(self.socket.sent[-1]["delegation_id"], "early-front-confirmation")

    def test_completed_auto_handoff_before_distinct_transcript_preserves_new_request(self):
        for offset in (5000, None):
            with self.subTest(offset=offset):
                if offset is None:
                    # Finish the preceding new turn before constructing another
                    # independent automatic confirmation scenario.
                    self.finish("The bedroom OFF request is unconfirmed.")
                    self.handler.confirmation = {"request": "Turn the light on for five seconds.",
                                                 "question": "Which light?", "expires": 120}
                    self.clock.return_value = 5
                    self.user("Yes", start=7000, end=7500)
                    self.poll(7.5)
                    self.finish("OLD-AUTO-RECEIPT")
                    event_time, start, end = 8, 10000, 10500
                else:
                    self.clarify()
                    self.confirmation()
                    self.finish("OLD-AUTO-RECEIPT")
                    event_time, start, end = 4, 4000, 4500
                count = len(self.calls)
                delivered = len(self.socket.sent)
                self.clock.return_value = event_time
                identifier = f"new-before-transcript-{offset}"
                self.handler.receive({"type": "session.delegation.created", "offset_ms": offset,
                                      "delegation": {"id": identifier, "target": "client"}})
                self.user("Turn the bedroom light off", start=start, end=end)
                self.poll(event_time + 0.36)
                self.assertEqual(len(self.calls), count + 1)
                self.assertEqual(self.handler.pending[0], identifier)
                self.assertEqual(self.calls[-1][0][0][-1]["content"], "Turn the bedroom light off")
                self.assertEqual(len(self.socket.sent), delivered)

    def test_active_auto_handoff_before_distinct_transcript_keeps_provider_id_and_new_key(self):
        self.clarify()
        self.confirmation()
        old_guard, old_key = self.calls[1][0][1], self.calls[1][0][3]
        self.clock.return_value = 4
        self.handler.receive({"type": "session.delegation.created", "offset_ms": 5000,
                              "delegation": {"id": "next-before-transcript", "target": "client"}})
        self.user("Turn the bedroom light off", start=4000, end=4500)
        self.assertFalse(old_guard())
        self.poll(4.36)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.handler.pending[0], "next-before-transcript")
        self.assertNotEqual(self.calls[2][0][3], old_key)
        self.assertEqual(self.calls[2][0][0][-1]["content"], "Turn the bedroom light off")

    def test_same_turn_receipt_waits_for_late_transcript_window_before_emission(self):
        self.clarify()
        self.confirmation()
        self.finish("The saved timer is awaiting ON confirmation.")
        self.clock.return_value = 4
        self.handler.receive({"type": "session.delegation.created", "offset_ms": 1800,
                              "delegation": {"id": "same-turn-late", "target": "client"}})
        delivered = len(self.socket.sent)
        self.poll(4.36)
        self.assertEqual(len(self.socket.sent), delivered)
        self.poll(6.5)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.socket.sent[-1]["delegation_id"], "same-turn-late")
        self.assertIn("awaiting ON confirmation", self.socket.sent[-1]["content"])

    def test_late_frontend_handoff_reuses_receipt_and_never_reexecutes(self):
        self.clarify()
        self.confirmation()
        self.finish("The timer is saved, waiting for the confirmed ON result.")
        request_id = self.calls[1][0][3]
        self.delegate("after-result")
        self.poll(6)
        self.assertEqual(len(self.calls), 2)
        self.assertIsNone(self.handler.pending)
        self.assertEqual(self.handler.request_identifiers["after-result"], request_id)
        self.assertEqual(self.socket.sent[-1]["delegation_id"], "after-result")
        self.assertIn("waiting for the confirmed ON result", self.socket.sent[-1]["content"])

    def test_late_receipt_is_withheld_if_account_access_is_revoked(self):
        self.clarify()
        self.confirmation()
        self.finish("PRIVATE-DEVICE-RECEIPT")
        self.delegate("after-revocation")
        self.handler.user_id = 42
        with patch.object(deepseek, "account_access_allowed", return_value=False):
            self.poll(6)
        self.assertNotIn("PRIVATE-DEVICE-RECEIPT", self.socket.sent[-1]["content"])

    def test_distinct_request_after_completed_confirmation_is_not_deduplicated(self):
        self.clarify()
        self.confirmation()
        self.finish("No change was made.")
        earlier_id = self.calls[1][0][3]
        self.clock.return_value = 4
        self.user("Turn the bedroom light off", start=4000, end=4500)
        self.delegate("distinct-action")
        self.poll(4.36)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.calls[2][0][0][-1]["content"], "Turn the bedroom light off")
        self.assertNotEqual(self.calls[2][0][3], earlier_id)

    def test_duplicate_delegation_events_do_not_cancel_an_admitted_write(self):
        self.user("Turn the light on for five seconds, then off.")
        self.delegate("same-provider-event")
        self.poll(0.36)
        current, begin_mutation = self.calls[0][0][1:3]
        begin_mutation()
        self.delegate("same-provider-event")
        self.assertTrue(current())
        self.poll()
        self.assertEqual(len(self.calls), 1)
        self.finish("The timer is saved and awaiting the ON receipt.")
        self.delegate("same-provider-event")
        self.poll(1)
        self.assertEqual(len(self.calls), 1)
        self.assertIsNone(self.handler.pending)

    def test_unique_provider_handoff_for_same_active_utterance_does_not_restart_reasoning(self):
        self.user("Turn the desk light on")
        self.delegate("ordinary-primary")
        self.poll(0.36)
        current, begin_mutation = self.calls[0][0][1:3]
        begin_mutation()
        request_id = self.calls[0][0][3]
        self.delegate("ordinary-alias")
        self.assertTrue(current())
        self.poll(3)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.handler.request_identifiers["ordinary-alias"], request_id)
        self.finish("Home Assistant reports that the desk light is on.")
        self.assertEqual({item["delegation_id"] for item in self.socket.sent[-2:]},
                         {"ordinary-primary", "ordinary-alias"})
        self.delegate("ordinary-after-result")
        self.poll(6)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.socket.sent[-1]["delegation_id"], "ordinary-after-result")
        self.assertIn("desk light is on", self.socket.sent[-1]["content"])

    def test_fragment_during_settling_is_included_before_automatic_reasoning(self):
        self.clarify()
        self.clock.return_value = 1
        self.user("Yes, but", start=1200, end=1800)
        request_id = self.handler.request_identifiers[self.handler.pending[0]]
        self.poll(1.36)
        self.assertEqual(len(self.calls), 1)
        self.clock.return_value = 1.5
        self.user(" make it ten seconds", start=1800, end=2600)
        self.poll(1.86)
        self.assertEqual(len(self.calls), 1)
        self.poll(3.5)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[1][0][0][-1]["content"], "Yes, but make it ten seconds")
        self.assertEqual(self.calls[1][0][3], request_id)
        self.assertTrue(self.calls[1][0][1]())

    def test_continuous_late_words_after_write_cannot_replay_the_action(self):
        self.clarify()
        self.confirmation("Yes")
        begin_mutation = self.calls[1][0][2]
        begin_mutation()
        self.clock.return_value = 3.6
        self.user(" but make it ten seconds", start=1800, end=2600)
        with self.assertRaises(deepseek.DeepSeekError):
            begin_mutation()
        self.poll()
        self.poll(4)
        self.assertEqual(len(self.calls), 2)
        self.assertIsNone(self.handler.confirmation)
        self.assertIsNone(self.handler.pending)
        self.assertIn("may already have been submitted", self.socket.sent[-1]["content"])
        self.assertNotIn("repeat", self.socket.sent[-1]["content"])

    def test_distinct_correction_during_automatic_reasoning_gets_a_new_guarded_turn(self):
        self.clarify()
        self.confirmation("Yes")
        previous_guard = self.calls[1][0][1]
        previous_request = self.calls[1][0][3]
        self.clock.return_value = 3.6
        self.user("No, leave it off", start=2300, end=3000)
        self.assertFalse(previous_guard())
        self.poll()
        self.poll(6.1)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.calls[2][0][0][-1]["content"], "No, leave it off")
        self.assertNotEqual(self.calls[2][0][3], previous_request)
        self.assertTrue(self.calls[2][0][1]())

    def test_distinct_correction_after_admitted_write_warns_then_reasons_separately(self):
        self.clarify()
        self.confirmation("Yes")
        self.calls[1][0][2]()
        earlier_id = self.calls[1][0][3]
        self.clock.return_value = 3.6
        self.user("Cancel that timer", start=2300, end=3000)
        self.poll()
        self.assertIn("may already have been submitted", self.socket.sent[-1]["content"])
        self.poll(6.1)
        self.assertEqual(len(self.calls), 3)
        self.assertNotEqual(self.calls[2][0][3], earlier_id)
        self.assertEqual(self.calls[2][0][0][-1]["content"], "Cancel that timer")

    def test_more_clarification_preserves_original_request(self):
        self.clarify()
        self.confirmation("Which one did you mean?")
        self.finish("Would you like the living room light?", needs_confirmation=True)
        self.assertIsNone(self.handler.confirmation)
        self.acknowledge_results()
        self.clock.return_value = 4
        self.user("Yes", start=4000, end=4500)
        self.poll(6.5)
        context = self.calls[2][0][0]
        self.assertIn("Turn the light on for five seconds, then off.",
                      [turn["content"] for turn in context if turn["role"] == "user"])
        self.assertEqual(context[-2]["content"], "Would you like the living room light?")

    def test_original_request_is_available_after_transient_history_is_trimmed(self):
        self.clarify()
        original = self.handler.confirmation["request"]
        self.handler.turns.clear()
        self.confirmation("Yes")
        context = self.calls[1][0][0]
        self.assertEqual(context[-3], {"role": "user", "content": original})
        self.assertEqual(context[-1]["content"], "Yes")

    def test_provider_failure_clears_pending_confirmation(self):
        self.clarify()
        self.confirmation("Yes")
        self.calls[1][1].set_exception(deepseek.DeepSeekError("connection"))
        self.poll()
        self.assertIsNone(self.handler.confirmation)
        self.assertIn("couldn't verify", self.socket.sent[-1]["content"])

    def test_stale_completed_question_cannot_arm_confirmation(self):
        self.user("Turn the light on for five seconds, then off.")
        self.delegate("old-clarification")
        self.poll(0.36)
        self.calls[0][1].set_result(deepseek.Completion("Which light?", 1, 1,
                                                       needs_confirmation=True))
        self.user("Forget it", start=2200, end=3000)
        self.poll(1)
        self.assertIsNone(self.handler.confirmation)
        self.assertNotIn("Which light?", self.socket.sent[-1]["content"])

    @patch.object(deepseek, "agent_answer")
    def test_server_request_identifier_reaches_reasoning(self, answer):
        answer.return_value = deepseek.Completion("No change was made.", 1, 1)
        self.handler._answer([{"role": "user", "content": "Check the timer"}],
                             request_id="voice-test-owned-request")
        self.assertEqual(answer.call_args.kwargs["request_id"], "voice-test-owned-request")

    def test_request_identity_is_stable_for_same_session_and_delegation(self):
        with patch.object(live_monitor, "ThreadPoolExecutor", return_value=MagicMock()):
            first = live_monitor.ClientDelegation(7, "same-owned-session")
            second = live_monitor.ClientDelegation(7, "same-owned-session")
            other = live_monitor.ClientDelegation(8, "same-owned-session")
        for handler in (first, second, other):
            self.addCleanup(handler.close)
        key = first._request_identifier("provider-delegation")
        self.assertEqual(second._request_identifier("provider-delegation"), key)
        self.assertNotEqual(other._request_identifier("provider-delegation"), key)
        self.assertNotEqual(first._request_identifier("other-turn"), key)
        self.assertLessEqual(len(key), 256)

    def test_frontend_instructions_require_backend_confirmation_and_separate_receipts(self):
        self.assertIn("short confirmation, refusal, or correction", live.LIVE_INSTRUCTIONS)
        self.assertIn("an ON receipt does not confirm an OFF timer", live.LIVE_INSTRUCTIONS)
        self.assertIn("A pending command is unconfirmed", live.LIVE_INSTRUCTIONS)

    def test_long_success_prefix_cannot_hide_a_later_rejected_timer(self):
        self.user("Turn the light on for five seconds, then off.")
        self.delegate("partial-outcome")
        self.poll(0.36)
        full = ("The ON state was observed. " + "Additional verified details. " * 60
                + "The OFF timer was rejected and has not been saved.")
        self.assertGreater(full.index("The OFF timer"), 1400)
        self.finish(full)
        self.assertEqual(self.quiet_result("partial-outcome"), full)
        self.assertTrue(all(event["type"] == "session.thinking.append" for event in self.socket.sent))
        self.assertTrue(all(event["content"].startswith("CHARM_RESULT_SEGMENT ") for event in self.socket.sent))
        self.assertIn("CHARM_RESULT_SEGMENT", live.LIVE_INSTRUCTIONS)
        self.assertIn("CHARM_RESULT_COMPLETE", live.LIVE_INSTRUCTIONS)
        self.assertTrue(all(len(event["content"].encode("utf-8")) <= 480 for event in self.socket.sent))
        self.acknowledge_results()
        self.assertEqual(self.socket.sent[-1]["type"], "session.commentary.append")
        self.assertIn("CHARM_RESULT_COMPLETE", self.socket.sent[-1]["content"])
        self.assertIn("failed, rejected or pending", self.socket.sent[-1]["content"])
        self.assertIn("requested language, length and format", self.socket.sent[-1]["content"])
        self.assertNotIn("briefly", self.socket.sent[-1]["content"])
        self.assertLessEqual(len(self.socket.sent[-1]["content"].encode("utf-8")), 480)

    def test_multibyte_commentary_is_bounded_by_utf8_bytes_not_characters(self):
        for content in ("ا" * 240, "ا" * 241, "💡" * 120, "💡" * 121):
            with self.subTest(bytes=len(content.encode("utf-8"))):
                socket = FakeSocket([])
                delivery = live_monitor.send_delegation_reply(socket, "bounded-arabic", content)
                self.assertTrue(all(len(event["content"].encode("utf-8")) <= 480 for event in socket.sent))
                actual = ("".join(event["content"].split("\n", 1)[1] for event in socket.sent)
                          if delivery else socket.sent[-1]["content"])
                self.assertEqual(actual, content)

    def test_early_live_speech_does_not_force_a_second_spoken_answer(self):
        self.user("How are things?")
        self.delegate("early-live")
        self.poll(0.36)
        self.assistant("Good, thanks.")
        self.finish("Going well, thanks.")
        self.assertEqual(self.quiet_result("early-live"), "Going well, thanks.")
        self.assertTrue(all(event["type"] == "session.thinking.append" for event in self.socket.sent))
        self.acknowledge_results()
        event = self.socket.sent[-1]
        self.assertEqual(event["type"], "session.instructions.append")
        self.assertIn("complete answer", event["content"])
        self.assertIn("stay quiet", event["content"])
        self.assertIn("new verified outcomes", event["content"])
        self.assertLessEqual(len(event["content"].encode()), 480)

    def test_early_preface_keeps_later_failed_command_result_available(self):
        self.user("Turn the light on.")
        self.delegate("unverified-preface")
        self.poll(0.36)
        self.assistant("Okay.")
        self.finish("The command failed; the bridge is offline.")
        self.assertEqual(self.quiet_result("unverified-preface"), "The command failed; the bridge is offline.")
        self.acknowledge_results()
        self.assertIn("correct unsupported claims", self.socket.sent[-1]["content"])
        self.assertIn("failed, rejected or pending", self.socket.sent[-1]["content"])

    def test_old_assistant_turn_does_not_suppress_new_direct_result(self):
        self.assistant("Earlier response.")
        self.user("What about now?", start=2000, end=3000)
        self.delegate("fresh-question")
        self.poll(0.36)
        self.finish("Current answer.")
        self.assertEqual(self.socket.sent[-1]["type"], "session.commentary.append")
        self.assertEqual(self.socket.sent[-1]["content"], "Current answer.")

    def test_invalid_unicode_uses_safe_fallback_without_transport_error(self):
        live_monitor.send_delegation_reply(self.socket, "invalid-text", "\ud800")
        self.assertEqual(self.socket.sent[-1]["content"], live_monitor.INCOMPLETE_VOICE_REPLY)

    def test_long_backend_question_arms_only_after_all_quiet_parts_are_acknowledged(self):
        self.user("Turn the light on for five seconds, then off.")
        self.delegate("long-clarification")
        self.poll(0.36)
        full = "تفاصيل " * 100 + "Which paired light should change?"
        self.finish(full, needs_confirmation=True)
        self.assertEqual(self.quiet_result("long-clarification"), full)
        self.assertIsNone(self.handler.confirmation)
        self.acknowledge_results()
        self.assertEqual(self.handler.confirmation["question"], full)
        self.clock.return_value = 1
        self.user("Yes", start=4000, end=4500)
        self.poll(4)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[-1][0][0][-2]["content"], full)

    def test_automatic_and_alias_replies_keep_complete_multi_action_outcomes(self):
        self.clarify()
        self.confirmation()
        self.delegate("automatic-primary")
        self.delegate("automatic-alias")
        self.poll(6)
        full = "The initial state was observed. " + "تفاصيل " * 100 + "The final command failed."
        self.finish(full)
        self.assertEqual(self.handler.completed_confirmation["receipt"], full)
        for identifier in ("automatic-primary", "automatic-alias"):
            self.assertEqual(self.quiet_result(identifier), full)
        self.acknowledge_results()
        self.assertEqual({item["delegation_id"] for item in self.socket.sent[-2:]},
                         {"automatic-primary", "automatic-alias"})
        self.delegate("automatic-late-alias")
        self.poll(8.5)
        self.assertEqual(self.socket.sent[-1]["delegation_id"], "automatic-late-alias")
        self.assertEqual(self.quiet_result("automatic-late-alias"), full)
        self.acknowledge_results()
        self.assertIn("CHARM_RESULT_COMPLETE", self.socket.sent[-1]["content"])
        self.assertEqual(len(self.calls), 2)

    def test_interrupted_admitted_write_does_not_slice_off_later_failure(self):
        self.user("Turn the light on for five seconds, then off.")
        self.delegate("late-write-outcome")
        self.poll(0.36)
        self.calls[0][0][2]()
        full = "The ON state was observed. " + "Receipt detail. " * 80 + "The OFF timer was rejected."
        self.assertGreater(full.index("The OFF timer"), 1100)
        self.calls[0][1].set_result(deepseek.Completion(full, 1, 1))
        self.clock.return_value = 0.5
        self.user(" but use ten seconds", start=800, end=1600)
        self.poll()
        self.assertEqual(len(self.calls), 1)
        self.assertIsNone(self.handler.pending)
        actual = self.quiet_result("late-write-outcome")
        self.assertIn(full, actual)
        self.assertIn("check recent actions before retrying", actual)
        self.acknowledge_results()
        self.assertIn("CHARM_RESULT_COMPLETE", self.socket.sent[-1]["content"])

    def test_whole_receipt_that_cannot_fit_with_interruption_warning_is_not_truncated(self):
        self.user("Turn the light on for five seconds, then off.")
        self.delegate("bounded-write-outcome")
        self.poll(0.36)
        self.calls[0][0][2]()
        full = "The ON state was observed. " + "Details. " * 40 + "The OFF timer failed."
        self.assertLessEqual(len(full.encode("utf-8")), 480)
        self.assertGreater(len(full.encode("utf-8")) + 94, 480)
        self.calls[0][1].set_result(deepseek.Completion(full, 1, 1))
        self.clock.return_value = 0.5
        self.user(" but use ten seconds", start=800, end=1600)
        self.poll()
        self.assertIn(full, self.quiet_result("bounded-write-outcome"))
        self.assertIn("before retrying", self.quiet_result("bounded-write-outcome"))

    def test_partial_or_unknown_acknowledgments_do_not_release_a_result(self):
        self.user("Which light?")
        self.delegate("ack-bound")
        self.poll(0.36)
        self.finish("Details. " * 100 + "Which light should change?", needs_confirmation=True)
        delivery = self.handler.result_deliveries[0]
        event_id = next(iter(delivery["pending_events"]))
        self.handler.receive({"type": "session.thinking.appended", "client_event_id": event_id})
        self.handler.receive({"type": "session.thinking.appended", "client_event_id": event_id})
        self.handler.receive({"type": "session.thinking.appended", "client_event_id": "unknown"})
        self.handler.receive({"type": "error", "error": "malformed"})
        self.handler.receive({"type": "error", "client_event_id": {"malformed": True}})
        self.poll(1)
        self.assertIsNone(self.handler.confirmation)
        self.assertEqual(self.socket.sent[-1]["type"], "session.thinking.append")
        self.acknowledge_results()
        self.assertIsNotNone(self.handler.confirmation)

    def test_missing_ack_or_append_error_never_arms_incomplete_clarification(self):
        for failure in ("timeout", "error"):
            with self.subTest(failure=failure):
                self.socket.sent.clear()
                self.handler._reply(self.socket, failure, "تفاصيل " * 100 + "Which light?")
                self.handler.result_deliveries[-1]["confirmation"] = {"question": "Which light?", "expires": 120}
                if failure == "error":
                    event_id = next(iter(self.handler.result_deliveries[-1]["pending_events"]))
                    self.handler.receive({"type": "error", "error": {"client_event_id": event_id}})
                self.poll(self.clock.return_value + live_monitor.RESULT_RELAY_TIMEOUT_SECONDS)
                self.assertEqual(self.socket.sent[-1]["content"], live_monitor.INCOMPLETE_VOICE_REPLY)
                self.assertIsNone(self.handler.confirmation)

    def test_new_human_input_discards_a_result_waiting_for_acknowledgments(self):
        self.user("Which light?")
        self.delegate("stale-parts")
        self.poll(0.36)
        self.finish("تفاصيل " * 100 + "Which light?", needs_confirmation=True)
        sent = len(self.socket.sent)
        self.user("Forget it", start=2000, end=2500)
        self.acknowledge_results()
        self.assertEqual(len(self.socket.sent), sent)
        self.assertIsNone(self.handler.confirmation)
        self.assertEqual(self.handler.result_deliveries, [])

    def test_oversized_whole_reply_fails_closed_without_relaying_a_success_prefix(self):
        content = "The light is on. " + "x" * live_monitor.MAX_BACKEND_REPLY_UTF8_BYTES
        live_monitor.send_delegation_reply(self.socket, "too-large", content)
        self.assertEqual(self.socket.sent[-1]["content"], live_monitor.INCOMPLETE_VOICE_REPLY)

    def test_turn_change_during_chunk_submission_stops_without_a_completion_marker(self):
        self.socket.send = MagicMock(side_effect=lambda _event: self.handler.invalidate())
        result = self.handler._reply(self.socket, "cancel-parts", "Details. " * 200)
        self.assertEqual(result, {"cancelled": True})
        self.assertEqual(self.socket.send.call_count, 1)
        self.assertEqual(self.handler.result_deliveries, [])

    def test_ordinary_timed_phase_receipts_fit_and_are_relayed_in_full(self):
        for phase in ("waiting", "armed", "finishing", "completed", "cancelled", "failed"):
            with self.subTest(phase=phase):
                data = {"phase": phase, "countdown_started": phase != "waiting",
                        "initial_observed": phase != "waiting", "initial_status": "queued",
                        "final_observed": phase == "completed", "final_status": "queued",
                        "due_at": "2026-10-03T06:00:05+00:00"}
                full = deepseek._timed_receipt_answer(data)
                self.assertLessEqual(len(full.encode("utf-8")), 480)
                live_monitor.send_delegation_reply(self.socket, "short-timer-receipt", full)
                self.assertEqual(self.socket.sent[-1]["content"], full)
                self.handler.future = Future()
                self.handler.future.set_result(deepseek.Completion(full, 1, 1))
                wrapped = self.handler._submitted_write_reply()
                self.assertLessEqual(len(wrapped.encode("utf-8")), 480)
                self.assertIn(full, wrapped)
        self.handler.future = None


class VoiceAllTurnDispatchTests(SimpleTestCase):
    """Production dispatch, independent of the voice model's routing decision."""
    setUp = VoiceConfirmationTests.setUp
    user = VoiceConfirmationTests.user
    assistant = VoiceConfirmationTests.assistant
    delegate = VoiceConfirmationTests.delegate
    poll = VoiceConfirmationTests.poll
    finish = VoiceConfirmationTests.finish

    def setUp(self):
        VoiceConfirmationTests.setUp(self)
        self.handler.dispatch_all_inputs = True

    def test_assistant_echoes_between_words_do_not_split_a_human_command_or_its_memory(self):
        # Production Live streams input/output concurrently. Assistant echoes
        # are not boundaries in the independent human transcript stream.
        fragments = ("Can", " you switch", " it", " off")
        with patch.object(self.handler, "_record_transcript_turn") as record:
            for index, fragment in enumerate(fragments):
                moment = index * 0.55
                self.clock.return_value = moment
                self.user(fragment, start=index * 550, end=index * 550 + 400)
                self.assistant(fragment)
                self.poll(moment + 0.36)
                self.assertEqual(self.calls, [])
            humans = [turn for turn in self.handler.turns if turn["role"] == "user"]
            self.assertEqual([turn["content"] for turn in humans], ["Can you switch it off"])
            self.assertFalse(any(call.args[0]["role"] == "user" for call in record.call_args_list))
            self.poll(4.15)
            self.assertEqual(len(self.calls), 1)
            self.assertEqual(self.calls[0][0][0][-1],
                             {"role": "user", "content": "Can you switch it off"})
            self.assertEqual([call.args[0]["content"] for call in record.call_args_list
                              if call.args[0]["role"] == "user"], ["Can you switch it off"])
            current = self.calls[0][0][1]
            self.assistant("Okay")
            self.assertTrue(current())
            self.calls[0][0][2]()
            self.assertTrue(self.handler.active_run["write_started"])

    def test_interleaved_speech_does_not_merge_a_new_correction_into_a_consumed_command(self):
        self.user("Turn on the light", end=800)
        self.poll(2.5)
        current = self.calls[0][0][1]
        self.assistant("I'll do that")
        self.clock.return_value = 2.6
        self.user("No, leave it off", start=950, end=1600)
        self.assertFalse(current())
        self.poll(2.6)
        self.poll(5.1)
        self.assertEqual(self.calls[-1][0][0][-1],
                         {"role": "user", "content": "No, leave it off"})

    def test_greeting_reaches_reasoning_once_after_full_settle_without_provider_handoff(self):
        self.user("Hello, how are you?")
        self.poll(0.36)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.socket.sent, [])
        self.poll(2.5)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.calls[0][0][1]())
        self.assertEqual(self.calls[0][0][0][-1]["content"], "Hello, how are you?")
        self.finish("I'm here and ready to help.")
        self.assertIsNone(self.socket.sent[-1]["delegation_id"])
        self.poll(20)
        self.assertEqual(len(self.calls), 1)

    def test_provider_handoff_before_or_during_fallback_shares_one_request(self):
        self.user("Remember my favorite color is violet")
        key = self.handler.request_identifiers[self.handler.pending[0]]
        self.delegate("early-provider")
        self.poll(2.5)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0][3], key)
        current = self.calls[0][0][1]
        self.delegate("second-provider")
        self.assertTrue(current())
        self.poll(5)
        self.assertEqual(len(self.calls), 1)
        self.finish("I'll remember that you prefer violet.")
        self.assertEqual({item["delegation_id"] for item in self.socket.sent},
                         {"early-provider", "second-provider"})

    def test_provider_handoff_preceding_transcript_cannot_shorten_settling(self):
        self.delegate("before-words")
        self.clock.return_value = 0.2
        self.user("Turn on the desk light")
        self.poll(0.56)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.socket.sent, [])
        self.poll(2.69)
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.handler.active_run["settled"]())
        self.assertFalse(self.handler.active_run["write_started"])
        self.poll(2.7)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.handler.active_run["settled"]())
        self.assertEqual(self.calls[0][0][0][-1]["content"], "Turn on the desk light")

    def test_long_utterance_settles_after_last_fragment_without_asking_for_a_repeat(self):
        self.user("Turn the desk light on", end=1000)
        self.clock.return_value = 2.4
        self.user(" for ten minutes", start=1100, end=3000)
        self.poll(2.8)
        self.assertEqual(self.calls, [])
        self.poll(4.9)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0][0][-1]["content"],
                         "Turn the desk light on for ten minutes")
        self.assertEqual(self.socket.sent, [])

    def test_late_condition_before_settle_reaches_one_reasoning_turn_without_paid_prefix(self):
        self.user("Turn on the desk light", end=1000)
        self.poll(0.36)
        self.assertEqual(self.calls, [])
        self.clock.return_value = 0.5
        self.user(" only if I confirm later", start=1100, end=2000)
        self.poll(0.86)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.socket.sent, [])
        self.poll(3)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0][0][-1]["content"],
                         "Turn on the desk light only if I confirm later")
        self.finish("I will wait for your approval.")
        self.assertEqual(len(self.socket.sent), 1)
        self.assertIn("wait for your approval", self.socket.sent[0]["content"])

    def test_mutation_has_no_executor_before_full_settle_and_late_negation_invalidates_it(self):
        self.user("Turn on the desk light", end=1000)
        self.poll(0.36)
        self.assertEqual(self.calls, [])
        self.poll(2.5)
        admit = self.calls[0][0][2]
        self.clock.return_value = 2.6
        self.user(" only if I confirm", start=1000, end=1800)
        with self.assertRaises(deepseek.DeepSeekError) as rejected:
            admit()
        self.assertEqual(rejected.exception.code, "stale_turn")
        self.assertFalse(self.handler.active_run["write_started"])

    def test_mutation_admitted_only_after_full_settle_window(self):
        self.user("Turn on the desk light")
        self.poll(2.49)
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.handler.active_run["settled"]())
        self.assertFalse(self.handler.active_run["write_started"])
        self.poll(2.5)
        self.assertEqual(len(self.calls), 1)
        with patch.object(live_monitor.time, "sleep") as wait:
            self.calls[0][0][2]()
        wait.assert_not_called()
        self.assertTrue(self.handler.active_run["write_started"])

    def test_many_continuous_fragments_defer_one_final_run_without_losing_request(self):
        self.user("Turn", end=400)
        self.poll(0.36)
        for moment, words, start, end in ((0.5, " the desk", 400, 800),
                                           (1.0, " light on", 800, 1200),
                                           (1.5, " for ten", 1200, 1600),
                                           (2.0, " minutes", 1600, 2000)):
            self.clock.return_value = moment
            self.user(words, start=start, end=end)
            self.poll(moment + 0.36)
            self.assertEqual(self.socket.sent, [])
            self.assertEqual(self.calls, [])
        self.poll(4.5)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0][0][-1]["content"],
                         "Turn the desk light on for ten minutes")
        self.calls[0][0][2]()
        self.assertTrue(self.handler.active_run["write_started"])

    def test_real_word_fragment_pattern_with_missing_or_gapped_timing_never_starts_per_word_attempts(self):
        # The live smoke test emitted ten short fragments from one utterance.
        # Once a prefix was consumed, absent/non-overlapping timing made the
        # next fragment a false new turn and reset the same-turn replay bound.
        fragments = ("My", " test", ' phrase is "violet', " comet", " Please",
                     " remember it", ". Then", " repeat the", " full", " phrase")
        for timed in (False, True):
            with self.subTest(timed=timed):
                if self.calls:
                    self.finish("The full phrase is violet comet.")
                    self.socket.sent.clear()
                with patch.object(live_monitor, "ThreadPoolExecutor", return_value=self.executor):
                    self.handler = live_monitor.ClientDelegation()
                self.addCleanup(self.handler.close)
                self.calls.clear()
                with patch.object(self.handler, "_record_transcript_turn") as record:
                    for index, fragment in enumerate(fragments):
                        moment = index * 0.55
                        self.clock.return_value = moment
                        self.user(fragment, start=index * 550 if timed else None,
                                  end=index * 550 + 400 if timed else None)
                        if index in (2, 5, 8):
                            self.delegate("provider-alias-" + str(index))
                        self.poll(moment + 0.36)
                        self.assertEqual(self.calls, [])
                        self.assertEqual(self.socket.sent, [])
                    self.assertEqual(len(self.handler.turns), 1)
                    record.assert_not_called()
                    self.assertEqual(self.handler.replay_count, 0)
                    self.poll(7.44)
                    self.assertEqual(len(self.calls), 1)
                    self.assertFalse(self.handler.active_run["settled"]())
                    self.poll(7.45)
                    self.assertEqual(len(self.calls), 1)
                    self.assertEqual(self.calls[0][0][0][-1]["content"], "".join(fragments))
                    self.assertTrue(self.calls[0][0][1]())
                    self.assertFalse(self.handler.active_run["write_started"])

    def test_reasoning_overlaps_settling_but_write_admission_waits_for_full_window(self):
        self.user("Turn on the desk light")
        self.poll(0.84)
        self.assertEqual(self.calls, [])
        self.poll(0.85)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.calls[0][0][1]())
        waits = []
        def advance(_seconds):
            self.assertFalse(self.handler.active_run["write_started"])
            waits.append(self.clock.return_value)
            self.clock.return_value = 2.49 if len(waits) == 1 else 2.5
        with patch.object(live_monitor.time, "sleep", side_effect=advance):
            self.calls[0][0][2]()
        self.assertEqual(waits, [0.85, 2.49])
        self.assertTrue(self.handler.active_run["write_started"])
        self.assertEqual(self.socket.sent, [])

    def test_early_completed_answer_is_not_delivered_or_saved_before_settling(self):
        self.user("What color do I prefer?")
        with patch.object(self.handler, "_record_transcript_turn") as record:
            self.poll(0.85)
            self.finish("You prefer violet.")
            self.assertEqual(self.socket.sent, [])
            record.assert_not_called()
            self.poll(2.5)
            self.assertEqual(len(self.calls), 1)
            record.assert_called_once()
            self.assertIn("violet", self.socket.sent[-1]["content"])

    def test_grounded_short_action_results_use_direct_commentary_after_settling(self):
        for outcome in ("The light reported on after the command.",
                        "The command was accepted; its device effect is unconfirmed.",
                        "No action was taken: the requested target was ambiguous."):
            with self.subTest(outcome=outcome):
                self.clock.return_value += 10
                self.user("Turn on the desk light", start=self.clock.return_value * 1000,
                          end=self.clock.return_value * 1000 + 800)
                self.poll(self.clock.return_value + 0.85)
                self.assistant("Okay")
                self.calls[-1][1].set_result(deepseek.Completion(outcome, 1, 1, action_result=True))
                before = len(self.socket.sent)
                self.poll()
                self.assertEqual(len(self.socket.sent), before)
                self.poll(self.clock.return_value + 2.5)
                self.assertEqual(len(self.socket.sent), before + 1)
                self.assertEqual(self.socket.sent[-1]["type"], "session.commentary.append")
                self.assertEqual(self.socket.sent[-1]["content"], outcome)
                self.assertEqual(self.handler.result_deliveries, [])

    def test_action_marker_does_not_deliver_an_outdated_result_after_correction(self):
        self.user("Turn on the desk light")
        self.poll(0.85)
        self.calls[-1][1].set_result(deepseek.Completion("The light is on.", 1, 1, action_result=True))
        self.clock.return_value = 1
        self.user(" only if I confirm", start=950, end=1800)
        self.poll(1)
        self.poll(3.5)
        self.assertEqual(self.socket.sent, [])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[-1][0][0][-1]["content"], "Turn on the desk light only if I confirm")

    def test_long_action_result_keeps_every_outcome_and_waits_for_context_acknowledgments(self):
        self.user("Turn on the light and save its timer")
        self.poll(2.5)
        text = "The ON command is pending. " + "Verified detail. " * 80 + "The OFF timer was rejected."
        self.calls[-1][1].set_result(deepseek.Completion(text, 1, 1, action_result=True))
        self.poll()
        parts = self.socket.sent[:]
        self.assertTrue(all(event["type"] == "session.thinking.append" for event in parts))
        self.assertEqual("".join(event["content"].split("\n", 1)[1] for event in parts), text)
        for event in parts[:-1]:
            self.handler.receive({"type": "session.thinking.appended", "client_event_id": event["event_id"]})
        self.poll()
        self.assertEqual(self.socket.sent, parts)
        self.handler.receive({"type": "session.thinking.appended", "client_event_id": parts[-1]["event_id"]})
        self.poll()
        self.assertEqual(self.socket.sent[-1]["type"], "session.commentary.append")
        self.assertIn("each failed, rejected or pending outcome", self.socket.sent[-1]["content"])

    def test_late_condition_discards_early_attempt_and_debounces_one_complete_retry(self):
        for timed in (True, False):
            with self.subTest(timed=timed):
                if self.calls:
                    self.finish("I will wait for confirmation.")
                    self.socket.sent.clear()
                with patch.object(live_monitor, "ThreadPoolExecutor", return_value=self.executor):
                    self.handler = live_monitor.ClientDelegation()
                self.addCleanup(self.handler.close)
                self.calls.clear()
                self.clock.return_value = 0
                self.user("Turn on the desk light", start=0 if timed else None,
                          end=800 if timed else None)
                with patch.object(self.handler, "_record_transcript_turn") as record:
                    self.poll(0.85)
                    old_guard, old_write = self.calls[0][0][1:3]
                    self.calls[0][1].set_result(deepseek.Completion("The light is on.", 1, 1))
                    self.clock.return_value = 1
                    self.user(" only if", start=950 if timed else None, end=1300 if timed else None)
                    self.assistant("Okay")
                    self.delegate("condition-provider")
                    self.assertFalse(old_guard())
                    with self.assertRaises(deepseek.DeepSeekError):
                        old_write()
                    self.poll(1)
                    self.clock.return_value = 1.5
                    self.user(" I confirm later", start=1400 if timed else None, end=2000 if timed else None)
                    self.poll(2.36)
                    self.assertEqual(len(self.calls), 1)
                    self.assertEqual(self.socket.sent, [])
                    self.assertFalse(any(c.args[0]["role"] == "user" for c in record.call_args_list))
                    self.poll(4)
                    self.assertEqual(len(self.calls), 2)
                    self.assertEqual(self.calls[-1][0][0][-1]["content"],
                        "Turn on the desk light only if I confirm later")
                    self.assertEqual(self.handler.replay_count, 1)
                    self.assertTrue(self.calls[-1][0][1]())
                    self.assertFalse(self.handler.active_run["write_started"])
                    self.assertFalse(old_guard())

    def test_early_preparation_keeps_provider_handoff_and_memory_on_one_request(self):
        self.user("Turn on the desk light")
        self.poll(0.85)
        key = self.calls[0][0][3]
        self.clock.return_value = 1
        self.delegate("provider-during-preparation")
        self.assertTrue(self.calls[0][0][1]())
        with patch.object(self.handler, "_record_transcript_turn") as record:
            self.assistant("Okay")
            self.poll(3.49)
            self.assertFalse(self.handler.active_run["settled"]())
            self.assertFalse(any(c.args[0]["role"] == "user" for c in record.call_args_list))
            self.poll(3.5)
            self.assertTrue(self.handler.active_run["settled"]())
            self.finish("The command is queued, unconfirmed.")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.handler.request_identifiers["provider-during-preparation"], key)
        self.assertEqual(self.socket.sent[-1]["delegation_id"], "provider-during-preparation")

    def test_close_during_preparation_revokes_pending_write(self):
        self.user("Turn on the desk light")
        self.poll(0.85)
        current, write = self.calls[0][0][1:3]
        self.handler.close()
        self.assertFalse(current())
        with self.assertRaises(deepseek.DeepSeekError):
            write()

    def test_every_followup_reaches_reasoning_without_needing_a_clarification_flag(self):
        self.user("Hello")
        self.poll(2.5)
        self.finish("Hello.")
        self.clock.return_value = 3
        self.user("What color do I prefer?", start=3000, end=4000)
        self.poll(5.5)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[-1][0][0][-1]["content"], "What color do I prefer?")
        self.assertIsNone(self.handler.confirmation)

    def test_distinct_correction_cancels_old_reasoning_and_gets_its_own_request(self):
        self.user("Turn on the desk light")
        self.poll(2.5)
        old_guard, old_mutation, old_key = self.calls[0][0][1:4]
        self.clock.return_value = 3
        self.user("No, leave it off", start=2500, end=3500)
        self.assertFalse(old_guard())
        with self.assertRaises(deepseek.DeepSeekError):
            old_mutation()
        self.poll(3)
        self.poll(5.5)
        self.assertEqual(len(self.calls), 2)
        self.assertNotEqual(self.calls[-1][0][3], old_key)
        self.assertEqual(self.calls[-1][0][0][-1]["content"], "No, leave it off")

    def test_late_fragment_after_admitted_write_is_never_automatically_replayed(self):
        self.user("Turn on the desk light")
        self.poll(2.5)
        self.calls[0][0][2]()
        self.clock.return_value = 3
        self.user(" but use the bedroom", start=800, end=1600)
        self.poll(3)
        self.poll(10)
        self.assertEqual(len(self.calls), 1)
        self.assertIsNone(self.handler.pending)
        self.assertIn("may already have been submitted", self.socket.sent[-1]["content"])

    def test_silence_and_assistant_transcripts_do_not_dispatch_reasoning(self):
        self.user(" ")
        self.assistant("Hello")
        self.poll(10)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.socket.sent, [])

    def test_same_session_transcript_replay_keeps_request_identity_after_reconnection(self):
        with patch.object(live_monitor, "ThreadPoolExecutor", return_value=MagicMock()):
            first = live_monitor.ClientDelegation(7, "owned-session")
            reconnected = live_monitor.ClientDelegation(7, "owned-session")
            other = live_monitor.ClientDelegation(8, "other-session")
        for handler in (first, reconnected, other):
            # No persistence or account reads are needed for this identity test.
            self.addCleanup(handler.executor.shutdown, wait=False)
            event = {"type": "session.input_transcript.delta", "delta": "Turn on the desk light",
                     "start_ms": 2000, "end_ms": 2800, "event_id": "provider-input-123"}
            handler.receive(event)
        keys = [handler.request_identifiers[handler.pending[0]] for handler in (first, reconnected, other)]
        self.assertEqual(keys[0], keys[1])
        self.assertNotEqual(keys[0], keys[2])
        first.receive(event)
        self.assertEqual(first.input_serial, 1)
        self.assertEqual(first.turns[-1]["content"], "Turn on the desk light")

    def test_intentionally_repeated_words_at_a_new_timeline_position_get_a_new_request(self):
        self.user("Turn on the desk light", start=0, end=800)
        first = self.handler.request_identifiers[self.handler.pending[0]]
        self.poll(2.5)
        self.finish("The command is pending.")
        self.clock.return_value = 3
        self.user("Turn on the desk light", start=3000, end=3800)
        second = self.handler.request_identifiers[self.handler.pending[0]]
        self.assertNotEqual(first, second)

    def test_reconnect_with_provider_first_arrival_keeps_the_transcript_first_request_key(self):
        self.handler.user_id = 7
        self.handler.request_scope = "owned-reconnect-session"
        self.user("Turn on the desk light", start=1000, end=1800)
        self.poll(2.5)
        canonical = self.calls[0][0][3]
        with patch.object(live_monitor, "ThreadPoolExecutor", return_value=self.executor):
            reconnected = live_monitor.ClientDelegation(7, "owned-reconnect-session")
        self.addCleanup(reconnected.executor.shutdown, wait=False)
        reconnected.receive({"type": "session.delegation.created", "delegation": {
            "id": "new-provider-id", "target": "client"}})
        reconnected.receive({"type": "session.input_transcript.delta", "delta": "Turn on the desk light",
                             "start_ms": 1000, "end_ms": 1800})
        self.clock.return_value = 5
        reconnected.poll(self.socket)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[-1][0][3], canonical)
        self.assertEqual(reconnected.request_identifiers["new-provider-id"], canonical)
