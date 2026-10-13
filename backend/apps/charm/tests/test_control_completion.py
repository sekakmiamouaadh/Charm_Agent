"""Skip only prose that a fresh full-goal semantic review proves unnecessary.

Provider decisions are scripted; these assertions verify enforcement and usage,
not the provider's understanding of the sample human wording.
"""
import copy
from hashlib import sha256
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounts.models import BetaEnrollment
from .. import deepseek, intent, quota
from ..models import HomeDevice, TokenReservation


@override_settings(HINDSIGHT_URL="")
class ReviewedControlCompletionTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("complete-controls-owner", email="complete@example.com")
        BetaEnrollment.objects.create(user=self.user, email=self.user.email, verified_at=timezone.now())
        self.devices = [HomeDevice.objects.create(user=self.user, installation_id=uuid4(), node_id=str(index),
            name=f"Fixture light {index}", is_on=True, observed_at=timezone.now()) for index in range(1, 4)]
        self.calls = [self.call(device) for device in self.devices[:2]]
        self.context = [{"role": "user", "content": "Turn both fixture lights off now"}]

    def call(self, device):
        return {"id": str(uuid4()), "type": "function", "function": {"name": "control_home_device",
            "arguments": json.dumps({"device_id": str(device.pk), "action": "power", "value": 0})}}

    def provider(self, calls, *, coverage=True, include_coverage=True, decision="allow", reason="matched", after_review=None):
        """Script the same actor/reviewer protocol, binding each batch decision."""
        def completion(messages, *_args, **kwargs):
            if kwargs.get("json_output"):
                payload = json.loads(messages[-1]["content"])
                if "actions" in payload:
                    data = {"decisions": [{"call_id": item["call_id"], "binding": item["binding"],
                        "decision": decision, "reason": reason, **({"request_complete": coverage} if include_coverage else {})}
                        for item in payload["actions"]]}
                else:
                    data = {"decision": decision, "reason": reason,
                            **({"request_complete": coverage} if include_coverage else {})}
                if after_review:
                    after_review()
                return iter([{"type": "complete", "completion": deepseek.Completion(json.dumps(data), 40, 10,
                    cached_prompt_tokens=6)}])
            if messages[-1]["role"] != "tool":
                return iter([{"type": "tool_calls", "calls": copy.deepcopy(calls), "usage": (10, 3),
                              "reasoning_content": "Reasoned about the whole human request."}])
            return iter([{"type": "complete", "completion": deepseek.Completion("Generated final prose.", 20, 5)}])
        return completion

    def receipt(self, name, status="observed"):
        return json.dumps({"command_id": str(uuid4()), "device": name, "action": "power", "requested_value": 0,
                           "status": status, "observed_value": 0, "observed_at": timezone.now().isoformat()})

    @patch.object(deepseek, "run_agent_tool")
    @patch.object(deepseek, "stream_completion")
    def test_whole_single_control_finishes_from_receipt_without_final_paid_model(self, provider, executor):
        provider.side_effect = self.provider(self.calls[:1])
        executor.return_value = self.receipt(self.devices[0].name)
        latch = Mock()
        result = deepseek.agent_answer([{"role": "user", "content": "Turn the first fixture light off"}], 500, user_id=self.user.pk,
            step_budget=quota.StepBudget(SimpleNamespace(user=self.user, session={})), before_mutation=latch,
            request_id="complete-single-fixture")
        self.assertEqual(provider.call_count, 2)  # planner + independent review only
        self.assertEqual(TokenReservation.objects.count(), 2)
        self.assertEqual((result.prompt_tokens, result.completion_tokens), (50, 13))
        self.assertEqual(result.cached_prompt_tokens, 6)
        self.assertTrue(all(row.status == TokenReservation.Status.SETTLED for row in TokenReservation.objects.all()))
        self.assertIn("reported off", result.text)
        self.assertNotIn("Generated", result.text)
        self.assertFalse(result.needs_confirmation)
        executor.assert_called_once()
        latch.assert_called_once()
        self.assertTrue(all(call.kwargs["thinking"] for call in provider.call_args_list))

    @patch.object(deepseek, "run_agent_tool")
    @patch.object(deepseek, "stream_completion")
    def test_complete_batch_keeps_every_receipt_partial_failure_and_serial_latch(self, provider, executor):
        provider.side_effect = self.provider(self.calls)
        order = []
        def execute(_owner, call, **_kwargs):
            self.assertEqual(order[-1], "latch")
            target = json.loads(call["function"]["arguments"])["device_id"]
            order.append(target)
            return self.receipt("Fixture first" if target == str(self.devices[0].pk) else "Fixture second",
                                "observed" if target == str(self.devices[0].pk) else "failed")
        executor.side_effect = execute
        result = deepseek.agent_answer(self.context, 500, user_id=self.user.pk,
            before_mutation=lambda: order.append("latch"), request_id="complete-batch-fixture")
        self.assertEqual(provider.call_count, 2)
        self.assertEqual(order, ["latch", str(self.devices[0].pk), "latch", str(self.devices[1].pk)])
        self.assertIn("Fixture first reported off", result.text)
        self.assertIn("Fixture second", result.text)
        self.assertIn("failed", result.text)
        self.assertEqual(executor.call_count, 2)

    @patch.object(deepseek, "run_agent_tool")
    @patch.object(deepseek, "stream_completion")
    def test_missing_or_false_attestation_continues_reasoning_for_unfinished_goals(self, provider, executor):
        cases = [(None, "Turn both fixture lights off"),
                 (False, "Turn all three fixture lights off"),
                 (False, "Turn both off and tell me the current time"),
                 (False, "Turn both off and schedule them on in one hour")]
        executor.return_value = self.receipt("Fixture light")
        for coverage, human in cases:
            with self.subTest(human=human):
                provider.reset_mock()
                provider.side_effect = self.provider(self.calls, coverage=coverage, include_coverage=coverage is not None)
                deepseek.agent_answer([{"role": "user", "content": human}], 500, user_id=self.user.pk)
                self.assertEqual(provider.call_count, 3)
                review = provider.call_args_list[1].args[0]
                payload = json.loads(review[-1]["content"])
                self.assertEqual(payload["shared_context"]["latest_user_request"], human)
                self.assertIn("WHOLE latest", review[0]["content"])

    @patch.object(deepseek, "run_agent_tool")
    @patch.object(deepseek, "stream_completion")
    def test_quoted_negated_conditional_future_instructions_still_require_allowed_review(self, provider, executor):
        humans = ['Translate "turn both lights off"', "Don't turn either light off",
                  "Turn both off only if everyone has left", "Turn both off tomorrow morning"]
        for human in humans:
            with self.subTest(human=human):
                provider.reset_mock()
                provider.side_effect = self.provider(self.calls, coverage=False, decision="deny", reason="not_requested")
                result = deepseek.agent_answer([{"role": "user", "content": human}], 500, user_id=self.user.pk)
                executor.assert_not_called()
                self.assertEqual(provider.call_count, 3)
                self.assertIn("haven't made", result.text)

    @patch.object(deepseek, "run_agent_tool")
    @patch.object(deepseek, "stream_completion")
    def test_non_boolean_coverage_blocks_all_writes_in_single_or_batch_review(self, provider, executor):
        for calls in (self.calls[:1], self.calls):
            for invalid in (1, "true", None, [], {}):
                with self.subTest(count=len(calls), invalid=invalid):
                    provider.side_effect = self.provider(calls, coverage=invalid)
                    deepseek.agent_answer(self.context, 500, user_id=self.user.pk)
                    executor.assert_not_called()

    @patch.object(deepseek, "run_agent_tool")
    @patch.object(deepseek, "stream_completion")
    def test_authority_or_new_input_after_complete_review_still_blocks_execution(self, provider, executor):
        active = [True]
        provider.side_effect = self.provider(self.calls, after_review=lambda: active.__setitem__(0, False))
        with self.assertRaises(deepseek.DeepSeekError) as caught:
            deepseek.agent_answer(self.context, 500, user_id=self.user.pk, should_continue=lambda: active[0])
        self.assertEqual(caught.exception.code, "stale_turn")
        executor.assert_not_called()
        provider.side_effect = self.provider(self.calls,
            after_review=lambda: get_user_model().objects.filter(pk=self.user.pk).update(is_active=False))
        with self.assertRaises(deepseek.DeepSeekError) as caught:
            deepseek.agent_answer(self.context, 500, user_id=self.user.pk)
        self.assertEqual(caught.exception.code, "access_revoked")
        executor.assert_not_called()

    def test_review_attestation_is_strictly_optional_boolean_and_never_authority(self):
        valid = {"decision": "allow", "reason": "matched"}
        for data in (valid, {**valid, "request_complete": False}, {**valid, "request_complete": True}):
            self.assertIsNone(intent.review_block(deepseek.Completion(json.dumps(data), 1, 1)))
        for data in ({**valid, "request_complete": None}, {**valid, "request_complete": "true"},
                     {"decision": "deny", "reason": "not_requested", "request_complete": True},
                     {**valid, "request_complete": True, "extra_permission": True}):
            completion = deepseek.Completion(json.dumps(data), 1, 1)
            self.assertIsNotNone(intent.review_block(completion))
            self.assertFalse(deepseek._review_completes_request(completion))

    @patch("apps.charm.diagnostics.emit")
    @patch.object(deepseek, "run_agent_tool")
    @patch.object(deepseek, "stream_completion")
    def test_opt_in_diagnostic_events_join_turn_and_tool_without_human_or_device_text(self, provider, executor, emit):
        provider.side_effect = self.provider(self.calls[:1])
        executor.return_value = self.receipt("PRIVATE_DEVICE_LABEL")
        request_id = "voice-" + "a" * 64
        result = deepseek.agent_answer([{"role": "user", "content": "PRIVATE_HUMAN_TURN"}], 500,
            user_id=self.user.pk, request_id=request_id)
        self.assertIn("PRIVATE_DEVICE_LABEL", result.text)
        events = emit.call_args_list
        self.assertTrue(any(call.args[1:3] == ("agent", "started") for call in events))
        self.assertTrue(any(call.args[1:3] == ("tool", "started") for call in events))
        self.assertTrue(any(call.args[1:3] == ("tool", "completed") for call in events))
        completed = next(call for call in events if call.args[1:3] == ("agent", "completed")
                         and call.kwargs["details"].get("operation") == "turn")
        self.assertEqual(completed.kwargs["details"]["finish_mode"], "attested")
        self.assertEqual(completed.kwargs["details"]["review_model_calls"], 1)
        identity = sha256(request_id.encode()).hexdigest()
        self.assertTrue(all(call.kwargs["request_id"] == identity for call in events))
        self.assertNotIn("PRIVATE_", repr(events))
        self.assertIsNone(deepseek._DIAGNOSTIC_SPAN.get())

    @patch("apps.charm.diagnostics.emit")
    @patch.object(deepseek, "stream_completion", side_effect=deepseek.DeepSeekError("credits"))
    def test_failed_turn_reports_safe_code_and_clears_correlation(self, provider, emit):
        with self.assertRaises(deepseek.DeepSeekError):
            deepseek.agent_answer(self.context, 500, user_id=self.user.pk, request_id="fixture-owned-turn")
        failed = next(call for call in emit.call_args_list if call.args[1:3] == ("agent", "failed"))
        self.assertEqual(failed.kwargs["code"], "credits")
        self.assertIsNone(deepseek._DIAGNOSTIC_SPAN.get())

    @patch.object(deepseek, "stream_completion")
    def test_complete_saved_schedule_keeps_reasoning_and_skips_paid_final_prose(self, provider):
        from ..models import Automation
        call = {"id": "schedule", "type": "function", "function": {"name": "schedule_action",
            "arguments": json.dumps({"title": "Call tomorrow", "delay_seconds": 3600,
                "actions": [{"tool": "notify_user", "message": "Call my sister"}]})}}
        provider.side_effect = self.provider([call])
        result = deepseek.agent_answer([{"role": "user", "content": "Remind me to call my sister in one hour"}],
                                       500, user_id=self.user.pk, request_id='whole-plan')
        self.assertEqual(provider.call_count, 2)
        self.assertEqual(Automation.objects.count(), 1)
        self.assertIn('saved', result.text)
        self.assertIn('unconfirmed', result.text)
        self.assertNotIn('Generated', result.text)
        self.assertTrue(all(call.kwargs['thinking'] for call in provider.call_args_list))

    @patch.object(deepseek, "stream_completion")
    def test_incomplete_schedule_goal_still_runs_final_reasoning(self, provider):
        call = {"id": "schedule", "type": "function", "function": {"name": "schedule_action",
            "arguments": json.dumps({"title": "Call tomorrow", "delay_seconds": 3600,
                "actions": [{"tool": "notify_user", "message": "Call my sister"}]})}}
        provider.side_effect = self.provider([call], coverage=False)
        deepseek.agent_answer([{"role": "user", "content": "Remind me in one hour and explain my other plans"}],
                              500, user_id=self.user.pk)
        self.assertEqual(provider.call_count, 3)
