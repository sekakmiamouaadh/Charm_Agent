"""Mutation replies describe executor outcomes, regardless of model language."""
import json
from unittest.mock import patch

from django.test import SimpleTestCase

from .. import deepseek, intent


class MutationReportingTests(SimpleTestCase):
    def setUp(self):
        snapshot = patch("apps.charm.house_context.snapshot_for_turn", return_value="")
        snapshot.start()
        self.addCleanup(snapshot.stop)
        access = patch("apps.charm.deepseek.account_access_allowed", return_value=True)
        access.start()
        self.addCleanup(access.stop)

    def receipt(self, status="observed", **extra):
        return json.dumps({"command_id": "fixture-command", "device_id": "fixture-device",
            "device": "Desk lamp", "action": "power", "requested_value": 1,
            "status": status, "observed_value": "on" if status == "observed" else None,
            "observed_at": "2026-10-03T10:00:00Z" if status == "observed" else None, **extra})

    def answer(self, receipts, text="Done", request="Change the lamp"):
        return deepseek._grounded_answer(request, deepseek.Completion(text, 1, 1), receipts, set())

    def test_blocked_review_never_preserves_progressive_or_multilingual_promises(self):
        replies = ("Okay, turning it on now.", "Je l'allume maintenant.",
                   "سأشغّلها الآن", "Which lamp? I will turn it on now.")
        blocked = "Action NOT taken: interpretation found ambiguous_target."
        for text in replies:
            with self.subTest(text=text):
                result = self.answer([("control_home_device", blocked)], text)
                self.assertEqual(result, "Which connected device do you want to change?")
                self.assertNotIn(text, result)

    def test_observed_initial_state_does_not_hide_failed_followup(self):
        failures = ("Action NOT taken: interpretation found different_timing.",
                    "The scheduled time must be in the future and within one year.",
                    '{"status":"error","message":"untrusted executor text"}')
        promises = ("The lamp is on and will turn off in five seconds.",
                    "The lamp is on. I'll turn it off in five seconds.",
                    "تم التشغيل وسينطفئ بعد خمس ثوانٍ")
        for failed in failures:
            for text in promises:
                with self.subTest(failed=failed, text=text):
                    result = self.answer([("control_home_device", self.receipt()),
                                          ("schedule_action", failed)], text)
                    self.assertIn("Desk lamp reported on after the command.", result)
                    self.assertIn("couldn't create that schedule", result)
                    self.assertNotIn(text, result)
                    self.assertNotIn("untrusted executor text", result)

    def test_successful_control_cannot_authorize_an_unrecorded_future_promise(self):
        result = self.answer([("control_home_device", self.receipt())],
                             "The lamp is on and will switch off tonight.")
        self.assertEqual(result, "Desk lamp reported on after the command.")

    def test_distinct_plans_are_all_reported_and_exact_receipt_duplicates_collapse(self):
        first = json.dumps({"status": "created", "id": "fixture-one", "title": "First reminder"})
        second = json.dumps({"status": "created", "id": "fixture-two", "title": "Second reminder"})
        result = self.answer([("schedule_action", first), ("schedule_action", second),
                              ("schedule_action", first)], "All devices changed.")
        self.assertEqual(result.count("I saved First reminder."), 1)
        self.assertEqual(result.count("I saved Second reminder."), 1)
        self.assertNotIn("All devices changed", result)

    def test_saved_plan_does_not_hide_a_later_blocked_distinct_plan(self):
        first = json.dumps({"status": "created", "id": "fixture-one", "title": "First reminder"})
        result = self.answer([("schedule_action", first),
            ("schedule_action", "Action NOT taken: interpretation found different_timing.")],
            "Both reminders saved.")
        self.assertIn("I saved First reminder.", result)
        self.assertIn("couldn't create that schedule", result)
        self.assertIn("clarify when", result)
        self.assertNotIn("Both reminders saved", result)

    def test_existing_fired_plan_is_an_attempt_not_an_active_or_successful_action(self):
        receipt = json.dumps({"status": "already_exists", "id": "fixture-fired", "title": "Old timer",
            "enabled": False, "execution_state": "fired", "last_fired_at": "2026-10-03T10:00:05Z"})
        result = self.answer([("schedule_action", receipt)], "It is active and the light is off.")
        self.assertIn("Previously saved: Old timer.", result)
        self.assertIn("recorded an execution attempt", result)
        self.assertIn("14:00:05 +0400", result)
        self.assertIn("does not verify its actions succeeded", result)
        self.assertNotIn("It is active", result)
        self.assertNotIn("light is off", result)

    def test_existing_inactive_or_cancelled_plan_is_not_reported_as_enabled(self):
        for state, expected in (("inactive", "It is inactive."),
                                ("cancelled", "future actions were cancelled")):
            with self.subTest(state=state):
                receipt = json.dumps({"status": "already_exists", "id": "fixture-old", "title": "Old timer",
                                      "enabled": False, "execution_state": state})
                result = self.answer([("schedule_action", receipt)], "The timer is active.")
                self.assertIn(expected, result)
                self.assertNotIn("timer is active", result)

    def test_partial_plan_preserves_failed_initial_and_saved_future(self):
        error = self.receipt("error", message="The home controller for this device is offline. Open Charm on the paired phone and try again.")
        saved = json.dumps({"status": "created", "id": "fixture-rule", "title": "Off timer",
                            "due_at": "2026-10-03T10:05:00+00:00"})
        result = self.answer([("control_home_device", error), ("schedule_action", saved)],
                             "Everything is done.")
        self.assertIn("paired phone is offline", result)
        self.assertIn("I saved Off timer", result)
        self.assertIn("saving it does not verify that its actions ran", result)
        self.assertNotIn("Everything is done", result)

    def test_clock_answer_is_preserved_from_its_tool_receipt(self):
        result = self.answer([("control_home_device", self.receipt("accepted")),
            ("get_current_time", "2026-10-03T14:00:00+04:00 (Asia/Dubai)")],
            "It is on. It is noon.")
        self.assertIn("haven't confirmed", result)
        self.assertIn("14:00:00+04:00", result)
        self.assertNotIn("It is noon", result)

    def test_successful_retry_uses_latest_outcome_and_clears_confirmation(self):
        arguments = '{"device_id":"fixture-device","action":"power","value":1}'
        receipts = [deepseek.ToolReceipt("control_home_device", "Action NOT taken: interpretation found different_action.", arguments),
                    deepseek.ToolReceipt("control_home_device", self.receipt(), arguments)]
        self.assertEqual(self.answer(receipts), "Desk lamp reported on after the command.")
        self.assertFalse(deepseek._needs_confirmation(receipts))

    def test_earlier_distinct_target_clarification_survives_later_control_success(self):
        receipts = [deepseek.ToolReceipt("control_home_device",
            "Action NOT taken: interpretation found ambiguous_target.",
            '{"device_id":"unresolved-target","action":"power","value":1}', True),
            deepseek.ToolReceipt("control_home_device", self.receipt(),
            '{"device_id":"fixture-device","action":"power","value":1}')]
        result = self.answer(receipts, "Both are on.")
        self.assertIn("Desk lamp reported on", result)
        self.assertIn("Which connected device", result)
        self.assertNotIn("Both are on", result)
        self.assertTrue(deepseek._needs_confirmation(receipts, {"control_home_device": False}))

    def test_same_target_distinct_effect_does_not_erase_unresolved_clarification(self):
        receipts = [deepseek.ToolReceipt("control_home_device",
            "Action NOT taken: interpretation found missing_state.",
            '{"device_id":"fixture-device","action":"brightness","value":50}', True),
            deepseek.ToolReceipt("control_home_device", self.receipt(),
            '{"device_id":"fixture-device","action":"power","value":1}')]
        result = self.answer(receipts)
        self.assertIn("Desk lamp reported on", result)
        self.assertIn("What state or level", result)
        self.assertTrue(deepseek._needs_confirmation(receipts))

    def test_identical_effect_success_resolves_its_own_clarification_only(self):
        arguments = '{"device_id":"fixture-device","action":"power","value":1}'
        receipts = [deepseek.ToolReceipt("control_home_device",
            "Action NOT taken: interpretation found ambiguous_target.", arguments, True),
            deepseek.ToolReceipt("control_home_device", self.receipt(), arguments)]
        self.assertEqual(self.answer(receipts), "Desk lamp reported on after the command.")
        self.assertFalse(deepseek._needs_confirmation(receipts))

    def test_legacy_receipts_without_effect_identity_never_drop_an_earlier_failure(self):
        receipts = [("control_home_device", "Command NOT sent: the first selected device is missing."),
                    ("control_home_device", self.receipt())]
        result = self.answer(receipts)
        self.assertIn("Desk lamp reported on", result)
        self.assertIn("couldn't verify that change", result)

    def test_successful_distinct_schedule_does_not_replace_an_earlier_failed_schedule(self):
        failed = deepseek.ToolReceipt("schedule_action",
            "Action NOT taken: interpretation found different_timing.",
            '{"title":"First plan","delay_seconds":60}', True)
        second = deepseek.ToolReceipt("schedule_action",
            '{"status":"created","id":"fixture-second","title":"Second plan"}',
            '{"title":"Second plan","delay_seconds":120}')
        result = self.answer([failed, second])
        self.assertIn("couldn't create that schedule", result)
        self.assertIn("I saved Second plan", result)
        self.assertTrue(deepseek._needs_confirmation([failed, second]))

    def test_command_ids_are_scoped_to_connected_system_when_resolving_latest_status(self):
        matter = self.receipt("accepted", command_id="shared-fixture-id")
        ha = json.dumps({"status": "observed", "command_id": "shared-fixture-id", "device": "Hall climate",
            "service": "turn_off", "reported_state_verified": True, "observed_at": "2026-10-03T10:00:00Z",
            "observation": {"state": "off", "attributes": {}}})
        result = self.answer([("control_home_device", matter), ("control_home_assistant_entity", ha)])
        self.assertIn("Desk lamp accepted", result)
        self.assertIn("Home Assistant reports Hall climate: off", result)

    @patch("apps.charm.deepseek.run_agent_tool")
    @patch("apps.charm.deepseek.review_mutation")
    @patch("apps.charm.deepseek.stream_completion")
    def test_live_agent_keeps_per_call_identity_and_distinct_pending_confirmation(self, provider, reviewer, executor):
        def call(identifier, target):
            return {"id": identifier, "type": "function", "function": {"name": "control_home_device",
                "arguments": json.dumps({"device_id": target, "action": "power", "value": 1})}}
        unresolved, valid = call("first-call", "first-target"), call("second-call", "fixture-device")
        clarification = deepseek.Completion('{"decision":"clarify","reason":"ambiguous_target"}', 1, 1)
        allowed = deepseek.Completion('{"decision":"allow","reason":"matched"}', 1, 1)
        reviewer.side_effect = [(unresolved, clarification, "Action NOT taken: interpretation found ambiguous_target."),
                                (valid, allowed, None)]
        executor.return_value = self.receipt()
        provider.side_effect = [iter([{"type": "tool_calls", "calls": [unresolved, valid],
            "usage": (1, 1), "reasoning_content": ""}]),
            iter([{"type": "complete", "completion": deepseek.Completion("Both are on.", 1, 1)}])]
        result = deepseek.agent_answer([{"role": "user", "content": "Turn both selected devices on"}], 200, user_id=77)
        self.assertIn("Desk lamp reported on", result.text)
        self.assertIn("Which connected device", result.text)
        self.assertTrue(result.needs_confirmation)
        executor.assert_called_once()

    def test_confirmation_is_structural_and_does_not_depend_on_model_words(self):
        self.assertTrue(deepseek._needs_confirmation([
            ("schedule_action", "Action NOT taken: interpretation found different_timing.")], {"schedule_action": True}))
        self.assertFalse(deepseek._needs_confirmation([
            ("schedule_action", "Action NOT taken: interpretation found not_requested.")]))
        self.assertFalse(deepseek._needs_confirmation([
            ("control_home_device", self.receipt("error", message="Which device?"))]))

    def test_structured_cancellation_warns_about_already_admitted_device_command(self):
        for field in ("in_flight_count", "inflight_count"):
            with self.subTest(field=field):
                result = self.answer([("cancel_automation", json.dumps({"status": "cancelled", field: 1}))],
                                     "All stopped, the light won't change.")
                self.assertIn("cancelled", result)
                self.assertIn("already in flight", result)
                self.assertIn("may still change", result)
                self.assertNotIn("won't change", result)

    def test_timed_receipt_phases_do_not_promise_a_premature_state(self):
        phases = {
            "waiting": (False, None, "countdown has not started"),
            "armed": (True, "2026-10-03T10:00:05+00:00", "14:00:05 +0400 (Asia/Dubai)"),
            "finishing": (True, None, "final state is unconfirmed"),
            "completed": (True, None, "final state was verified"),
            "failed": (False, None, "state may be uncertain"),
        }
        for phase, (started, due, expected) in phases.items():
            with self.subTest(phase=phase):
                result = self.answer([("execute_timed_action", json.dumps({"status": "created", "phase": phase,
                    "countdown_started": started, "due_at": due, "initial_observed": started, "final_observed": phase == "completed"}))], "The light is on and will turn off exactly on time.")
                self.assertIn(expected, result)
                self.assertNotIn("The light is on", result)

    def test_ordinary_read_only_answers_remain_model_generated(self):
        self.assertEqual(self.answer([], "A room with two windows."), "A room with two windows.")

    def test_started_ha_command_is_admitted_for_deduplication_but_remains_unconfirmed(self):
        receipt = json.dumps({"status": "started", "command_id": "fixture-started",
                              "device": "Desk lamp", "service": "turn_on"})
        self.assertTrue(deepseek._successful_mutation("control_home_assistant_entity", receipt))
        result = self.answer([("control_home_assistant_entity", receipt)], "The lamp is on.")
        self.assertIn("unconfirmed", result)
        self.assertNotIn("The lamp is on", result)

    def test_corrupt_completed_phase_cannot_claim_unobserved_final_state(self):
        receipt = json.dumps({"status": "already_exists", "phase": "completed", "final_observed": False})
        result = self.answer([("execute_timed_action", receipt)], "The final state is verified.")
        self.assertIn("couldn't verify", result)
        self.assertNotIn("The final state is verified", result)
        self.assertFalse(deepseek._successful_mutation("execute_timed_action", receipt))

    def test_corrupt_armed_phase_cannot_claim_an_unobserved_initial_state(self):
        receipt = json.dumps({"status": "already_exists", "phase": "armed", "countdown_started": True,
                              "initial_observed": False, "due_at": "2026-10-03T10:00:05Z"})
        result = self.answer([("execute_timed_action", receipt)])
        self.assertIn("couldn't verify", result)
        self.assertFalse(deepseek._successful_mutation("execute_timed_action", receipt))

    def test_waiting_initial_observation_does_not_claim_a_live_countdown(self):
        receipt = json.dumps({"status": "created", "phase": "waiting", "initial_observed": True,
                              "initial_status": "observed", "countdown_started": False})
        result = self.answer([("execute_timed_action", receipt)])
        self.assertIn("initial state was observed", result)
        self.assertIn("countdown has not started", result)
        self.assertNotIn("initial command is pending", result)

    def test_waiting_terminal_initial_command_does_not_claim_it_is_pending(self):
        for status in ("failed", "expired", "cancelled", "observed", "missing"):
            with self.subTest(status=status):
                receipt = json.dumps({"status": "created", "phase": "waiting", "initial_observed": False,
                                      "initial_status": status, "countdown_started": False})
                result = self.answer([("execute_timed_action", receipt)])
                self.assertIn("couldn't verify its initial command", result)
                self.assertNotIn("initial command is pending", result)

    def test_finishing_observation_is_reported_before_completion_reconciliation(self):
        receipt = json.dumps({"status": "already_exists", "phase": "finishing", "final_observed": True,
                              "final_status": "observed"})
        result = self.answer([("execute_timed_action", receipt)])
        self.assertIn("final state was observed", result)
        self.assertIn("has not yet been marked complete", result)
        self.assertNotIn("command is pending", result)

    def test_timed_cancellation_does_not_claim_to_recall_dispatched_commands(self):
        receipt = json.dumps({"status": "already_exists", "phase": "cancelled"})
        result = self.answer([("execute_timed_action", receipt)], "Everything stopped.")
        self.assertIn("Commands already dispatched may still finish", result)
        self.assertNotIn("Everything stopped", result)

    def test_review_metadata_rejects_malformed_decisions_without_logging_values(self):
        for text in ('{"decision":[],"reason":[]}', '{"decision":"allow","reason":"unsupported"}', 'invalid'):
            with self.subTest(text=text):
                self.assertEqual(deepseek._review_decision(deepseek.Completion(text, 1, 1)), ("invalid", "incomplete"))


class RequestIdentityTests(SimpleTestCase):
    def setUp(self):
        snapshot = patch("apps.charm.house_context.snapshot_for_turn", return_value="")
        snapshot.start()
        self.addCleanup(snapshot.stop)

    def call(self, name="schedule_action", arguments=None):
        return {"id": "fixture-call", "type": "function", "function": {
            "name": name, "arguments": json.dumps(arguments or {"title": "Fixture", "delay_seconds": 5,
                "actions": [{"tool": "notify_user", "message": "Fixture"}]})}}

    def test_execution_key_is_stable_for_canonical_arguments_but_scoped_to_request(self):
        call = self.call()
        reversed_call = self.call(arguments=dict(reversed(list(json.loads(call["function"]["arguments"]).items()))))
        first = deepseek._request_execution_key("voice-request-one", call)
        self.assertEqual(first, deepseek._request_execution_key("voice-request-one", reversed_call))
        self.assertNotEqual(first, deepseek._request_execution_key("voice-request-two", call))
        self.assertEqual(len(first), 64)
        self.assertIsNone(deepseek._request_execution_key(None, call))
        for name in ("control_home_device", "control_home_assistant_entity"):
            self.assertEqual(len(deepseek._request_execution_key("voice-request-one", self.call(name))), 64)
        self.assertIsNone(deepseek._request_execution_key("voice-request-one", self.call("get_home_overview")))

    @patch("apps.charm.automations.run_tool", return_value='{"status":"created"}')
    @patch("apps.charm.deepseek.account_access_allowed", return_value=True)
    def test_creation_key_is_internal_and_not_added_to_model_arguments(self, access, executor):
        call = self.call()
        deepseek.run_agent_tool(77, call, execution_key="f" * 64)
        executor.assert_called_once_with(77, "schedule_action", call["function"]["arguments"], execution_key="f" * 64)
        self.assertNotIn("execution_key", json.loads(call["function"]["arguments"]))

    @patch("apps.charm.deepseek.run_agent_tool")
    @patch("apps.charm.deepseek.account_access_allowed", return_value=True)
    @patch("apps.charm.intent.prepare_review")
    @patch("apps.charm.deepseek.stream_completion")
    def test_request_id_reaches_creation_executor_after_review(self, provider, prepared, access, executor):
        call = self.call()
        prepared.return_value = (intent.ReviewInput([{"role": "user", "content": "Fixture review"}],
            json.dumps(json.loads(call["function"]["arguments"]), sort_keys=True)), None)
        listing = {"id": "fixture-list", "type": "function", "function": {"name": "list_automations", "arguments": "{}"}}
        def tool_calls(*calls):
            return iter([{"type": "tool_calls", "calls": list(calls), "usage": (1, 1), "reasoning_content": ""}])
        provider.side_effect = [tool_calls(listing), tool_calls(call),
            iter([{"type": "complete", "completion": deepseek.Completion('{"decision":"allow","reason":"matched"}', 1, 1)}]),
            iter([{"type": "complete", "completion": deepseek.Completion("Scheduled", 1, 1)}])]
        executor.side_effect = ['{"items":[]}', '{"status":"created","id":"fixture-rule"}']
        result = deepseek.agent_answer([{"role": "user", "content": "Remind me in five seconds"}],
                                     200, user_id=77, request_id="voice-fixture-request")
        execution_key = executor.call_args.kwargs["execution_key"]
        self.assertEqual(execution_key, deepseek._request_execution_key("voice-fixture-request", executor.call_args.args[1]))
        self.assertFalse(result.needs_confirmation)

    @patch("apps.charm.deepseek.run_agent_tool")
    @patch("apps.charm.deepseek.account_access_allowed", return_value=True)
    @patch("apps.charm.intent.prepare_review")
    @patch("apps.charm.deepseek.stream_completion")
    def test_final_completion_exposes_trusted_confirmation_flag(self, provider, prepared, access, executor):
        call = self.call("control_home_device", {"device_id": "fixture-device", "action": "power", "value": 1})
        prepared.return_value = (intent.ReviewInput([{"role": "user", "content": "Fixture review"}], call["function"]["arguments"]), None)
        provider.side_effect = [iter([{"type": "tool_calls", "calls": [call], "usage": (1, 1), "reasoning_content": ""}]),
            iter([{"type": "complete", "completion": deepseek.Completion('{"decision":"clarify","reason":"ambiguous_target"}', 1, 1)}]),
            iter([{"type": "complete", "completion": deepseek.Completion("I am turning it on", 1, 1)}])]
        result = deepseek.agent_answer([{"role": "user", "content": "Switch on the light"}], 200, user_id=77)
        self.assertIs(result.needs_confirmation, True)
        self.assertIn("Which connected device", result.text)
        executor.assert_not_called()
