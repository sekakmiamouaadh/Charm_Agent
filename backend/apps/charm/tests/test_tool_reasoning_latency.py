"""Receipt reuse skips only reasoning that cannot cause another action.

All provider decisions and Matter receipts are fictional. These tests exercise
normalization, enforcement and billed usage; they do not measure provider speed.
"""
import json
from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import BetaEnrollment
from .. import deepseek, intent, quota
from ..models import DeviceCommand, HomeDevice, TokenReservation


class ToolReasoningReceiptReuseTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            "receipt-reuse-owner", email="receipt-reuse@example.com")
        BetaEnrollment.objects.create(
            user=self.user, email=self.user.email, verified_at=timezone.now())
        self.light = self.device("Desk lamp")
        self.request = Mock(user=self.user, session={})
        self.context = [{"role": "user", "content": "Switch the Desk lamp on."}]

    def device(self, name):
        return HomeDevice.objects.create(
            user=self.user, installation_id=uuid4(), node_id=str(uuid4().int % (2**64 - 1) + 1),
            name=name, supports_on_off=True, supports_level=True)

    def call(self, *, device=None, value=1, action="power", name="control_home_device",
             arguments=None):
        arguments = arguments if arguments is not None else {
            "device_id": str((device or self.light).pk), "action": action, "value": value}
        return {"id": str(uuid4()), "type": "function", "function": {
            "name": name, "arguments": json.dumps(arguments)}}

    def decision(self, decision="allow", reason="matched"):
        return {"type": "complete", "completion": deepseek.Completion(
            json.dumps({"decision": decision, "reason": reason}), 21, 7,
            cached_prompt_tokens=5)}

    def actor(self, calls):
        return iter([{"type": "tool_calls", "calls": calls, "usage": (10, 3),
                      "reasoning_content": ""}])

    def reply(self):
        return iter([{"type": "complete", "completion": deepseek.Completion(
            "Done, the lamp is on.", 20, 4)}])

    def receipt(self, status="queued"):
        return json.dumps({"command_id": str(uuid4()), "device": self.light.name,
                           "action": "power", "requested_value": 1, "status": status})

    def cached(self, call=None):
        call = call or self.call()
        prepared, blocked = intent.prepare_review(
            self.user.pk, self.context, call["function"]["name"],
            call["function"]["arguments"])
        self.assertIsNone(blocked)
        return {(call["function"]["name"], prepared.arguments): self.receipt()}

    @patch("apps.charm.deepseek.run_agent_tool")
    @patch("apps.charm.deepseek.stream_completion")
    def test_interrupted_actor_drains_usage_without_publishing_or_running_tools(self, provider, tool):
        terminals = [next(self.actor([self.call()])),
                     {"type": "complete", "completion": deepseek.Completion("Obsolete answer", 10, 3)}]
        for terminal in terminals:
            with self.subTest(terminal=terminal["type"]):
                active = [True]
                drained = []
                def events(*args, **kwargs):
                    active[0] = False
                    yield {"type": "reasoning", "delta": "obsolete reasoning"}
                    # Cancellation must stay latched even if a caller's guard
                    # later returns true. No obsolete text may escape.
                    active[0] = True
                    yield {"type": "text", "delta": "Obsolete answer"}
                    yield terminal
                    drained.append(True)
                provider.side_effect = events
                published = []
                with self.assertRaises(deepseek.DeepSeekError) as caught:
                    for event in deepseek.stream_agent_completion(
                            self.context, 300, user_id=self.user.pk, thinking=True,
                            should_continue=lambda: active[0],
                            step_budget=quota.StepBudget(self.request)):
                        published.append(event)
                self.assertEqual(caught.exception.code, "stale_turn")
                self.assertEqual(published, [])
                self.assertEqual(drained, [True])
                self.assertEqual(quota.snapshot(self.request)["held_tokens"], 0)
        tool.assert_not_called()
        self.assertEqual(provider.call_count, 2)
        self.assertEqual(quota.snapshot(self.request)["used_tokens"], 26)
        self.assertTrue(all(row.status == TokenReservation.Status.SETTLED
                            for row in TokenReservation.objects.all()))

    @patch("apps.charm.deepseek.stream_completion")
    def test_interrupted_single_and_batch_reviews_settle_usage_without_authorizing(self, provider):
        second = self.device("Kitchen lamp")
        for batch in (False, True):
            for revoke in (False, True):
                with self.subTest(batch=batch, revoke=revoke):
                    active = [True]
                    drained = []
                    def events(*args, **kwargs):
                        if revoke:
                            get_user_model().objects.filter(pk=self.user.pk).update(is_active=False)
                        else:
                            active[0] = False
                        yield {"type": "reasoning", "delta": "obsolete decision"}
                        get_user_model().objects.filter(pk=self.user.pk).update(is_active=True)
                        active[0] = True
                        yield self.decision()
                        drained.append(True)
                    provider.side_effect = events
                    with self.assertRaises(deepseek.DeepSeekError) as caught:
                        if batch:
                            deepseek.review_mutations(self.user.pk, self.context,
                                [self.call(), self.call(device=second)], lambda: active[0],
                                quota.StepBudget(self.request))
                        else:
                            deepseek.review_mutation(self.user.pk, self.context, self.call(),
                                lambda: active[0], quota.StepBudget(self.request))
                    self.assertEqual(caught.exception.code, "access_revoked" if revoke else "stale_turn")
                    self.assertEqual(drained, [True])
                    self.assertEqual(quota.snapshot(self.request)["held_tokens"], 0)
        self.assertEqual(provider.call_count, 4)
        self.assertEqual(quota.snapshot(self.request)["used_tokens"], 112)
        self.assertEqual(DeviceCommand.objects.count(), 0)
        self.assertTrue(all(row.status == TokenReservation.Status.SETTLED
                            for row in TokenReservation.objects.all()))

    @patch("apps.charm.deepseek.stream_completion")
    def test_field_order_and_unique_name_alias_reuse_the_same_normalized_receipt(self, provider):
        cache = self.cached()
        budget = Mock()
        aliases = [
            {"value": 1, "action": "power", "device_id": str(self.light.pk)},
            {"device_id": "dEsK LaMp", "value": 1, "action": "power"},
        ]
        for arguments in aliases:
            with self.subTest(arguments=arguments):
                call, review, blocked = deepseek.review_mutation(
                    self.user.pk, self.context, self.call(arguments=arguments),
                    step_budget=budget, recorded_mutations=cache)
                self.assertIsNone(review)
                self.assertIsNone(blocked)
                self.assertIn((call["function"]["name"], call["function"]["arguments"]), cache)
        provider.assert_not_called()
        budget.start.assert_not_called()
        budget.finish.assert_not_called()

    @patch("apps.charm.deepseek.stream_completion")
    def test_changed_device_value_action_or_tool_requires_a_new_review(self, provider):
        cache = self.cached()
        second = self.device("Kitchen light")
        changed = [self.call(value=0), self.call(device=second),
                   self.call(action="brightness", value=30),
                   self.call(name="control_home_light")]
        for call in changed:
            with self.subTest(function=call["function"]):
                provider.return_value = iter([self.decision()])
                _, review, blocked = deepseek.review_mutation(
                    self.user.pk, self.context, call, recorded_mutations=cache)
                self.assertIsNotNone(review)
                self.assertIsNone(blocked)
        self.assertEqual(provider.call_count, len(changed))

    @patch("apps.charm.deepseek.stream_completion")
    def test_new_ambiguous_name_cannot_reuse_previously_unique_target(self, provider):
        named = self.call(arguments={"device_id": self.light.name, "action": "power", "value": 1})
        cache = self.cached(named)
        self.device(self.light.name)
        _, review, blocked = deepseek.review_mutation(
            self.user.pk, self.context, named, recorded_mutations=cache)
        self.assertIsNone(review)
        self.assertIn("ambiguous", blocked)
        provider.assert_not_called()

    @patch("apps.charm.deepseek.stream_completion")
    def test_reassigned_name_is_normalized_to_current_target_and_reviewed(self, provider):
        named = self.call(arguments={"device_id": self.light.name, "action": "power", "value": 1})
        cache = self.cached(named)
        HomeDevice.objects.filter(pk=self.light.pk).update(name="Bedroom lamp")
        replacement = self.device("Desk lamp")
        provider.return_value = iter([self.decision()])
        call, review, blocked = deepseek.review_mutation(
            self.user.pk, self.context, named, recorded_mutations=cache)
        self.assertIsNotNone(review)
        self.assertIsNone(blocked)
        self.assertEqual(json.loads(call["function"]["arguments"])["device_id"], str(replacement.pk))
        provider.assert_called_once()

    @patch("apps.charm.deepseek.stream_completion")
    def test_removed_capability_invalidates_cached_proposal_before_provider(self, provider):
        cache = self.cached()
        HomeDevice.objects.filter(pk=self.light.pk).update(supports_on_off=False)
        _, review, blocked = deepseek.review_mutation(
            self.user.pk, self.context, self.call(), recorded_mutations=cache)
        self.assertIsNone(review)
        self.assertIn("does not support", blocked)
        provider.assert_not_called()

    @patch("apps.charm.deepseek.stream_completion")
    def test_transferred_device_ownership_invalidates_cached_proposal(self, provider):
        cache = self.cached()
        other = get_user_model().objects.create_user("new-device-owner")
        HomeDevice.objects.filter(pk=self.light.pk).update(user=other)
        _, review, blocked = deepseek.review_mutation(
            self.user.pk, self.context, self.call(), recorded_mutations=cache)
        self.assertIsNone(review)
        self.assertIn("Device not found", blocked)
        provider.assert_not_called()

    @patch("apps.charm.deepseek.stream_completion")
    def test_invalid_schema_does_not_match_a_previously_successful_proposal(self, provider):
        cache = self.cached()
        for invalid in (True, "1", 2):
            with self.subTest(value=invalid):
                _, review, blocked = deepseek.review_mutation(
                    self.user.pk, self.context, self.call(value=invalid), recorded_mutations=cache)
                self.assertIsNone(review)
                self.assertIn("Invalid device action or value", blocked)
        provider.assert_not_called()

    @patch("apps.charm.deepseek.stream_completion")
    def test_cached_path_checks_staleness_again_after_fresh_preparation(self, provider):
        cache = self.cached()
        active = Mock(side_effect=[True, False])
        with self.assertRaises(deepseek.DeepSeekError) as caught:
            deepseek.review_mutation(self.user.pk, self.context, self.call(),
                                     should_continue=active, recorded_mutations=cache)
        self.assertEqual(caught.exception.code, "stale_turn")
        self.assertEqual(active.call_count, 2)
        provider.assert_not_called()

    @patch("apps.charm.deepseek.stream_completion")
    def test_cached_path_rechecks_authority_revoked_during_preparation(self, provider):
        cache = self.cached()
        prepare = intent.prepare_review
        def prepare_then_revoke(*args, **kwargs):
            result = prepare(*args, **kwargs)
            get_user_model().objects.filter(pk=self.user.pk).update(is_active=False)
            return result
        with patch("apps.charm.intent.prepare_review", side_effect=prepare_then_revoke):
            with self.assertRaises(deepseek.DeepSeekError) as caught:
                deepseek.review_mutation(self.user.pk, self.context, self.call(),
                                         recorded_mutations=cache)
        self.assertEqual(caught.exception.code, "access_revoked")
        provider.assert_not_called()

    @patch("apps.charm.home_tools.run_home_tool")
    @patch("apps.charm.deepseek.stream_completion")
    def test_duplicate_receipt_has_one_write_and_three_billed_provider_calls(self, provider, home):
        first = self.call()
        repeated = self.call(arguments={"value": 1, "device_id": self.light.name, "action": "power"})
        receipt = self.receipt("accepted")
        home.return_value = receipt
        provider.side_effect = [self.actor([first, repeated]), iter([self.decision()]), self.reply()]
        latch = Mock()
        result = deepseek.agent_answer(self.context, 300, user_id=self.user.pk,
                                       step_budget=quota.StepBudget(self.request), before_mutation=latch)
        self.assertEqual(provider.call_count, 3)
        home.assert_called_once()
        latch.assert_called_once()
        self.assertEqual((result.prompt_tokens, result.completion_tokens), (51, 14))
        self.assertEqual(result.cached_prompt_tokens, 5)
        self.assertEqual(TokenReservation.objects.count(), 3)
        self.assertTrue(all(row.status == TokenReservation.Status.SETTLED
                            for row in TokenReservation.objects.all()))
        balance = quota.snapshot(self.request)
        self.assertEqual(balance["used_tokens"], 65)
        self.assertEqual(balance["held_tokens"], 0)
        self.assertIn("accepted", result.text)
        self.assertNotIn("Done", result.text)
        self.assertNotIn("is on", result.text)
        self.assertTrue(result.action_result)
        actor_history = provider.call_args_list[-1].args[0]
        receipts = [item["content"] for item in actor_history if item.get("role") == "tool"]
        self.assertEqual(receipts, [receipt, receipt])
        self.assertEqual(DeviceCommand.objects.count(), 0)

    @patch("apps.charm.home_tools.run_home_tool")
    @patch("apps.charm.deepseek.stream_completion")
    def test_duplicate_on_a_later_reasoning_step_reuses_original_receipt(self, provider, home):
        receipt = self.receipt("queued")
        home.return_value = receipt
        provider.side_effect = [self.actor([self.call()]), iter([self.decision()]),
                                self.actor([self.call()]), self.reply()]
        latch = Mock()
        result = deepseek.agent_answer(self.context, 300, user_id=self.user.pk,
                                       before_mutation=latch)
        self.assertEqual(provider.call_count, 4)
        home.assert_called_once()
        latch.assert_called_once()
        self.assertIn("queued", result.text)
        receipts = [item["content"] for item in provider.call_args_list[-1].args[0]
                    if item.get("role") == "tool"]
        self.assertEqual(receipts, [receipt, receipt])

    @patch("apps.charm.home_tools.run_home_tool")
    @patch("apps.charm.deepseek.stream_completion")
    def test_failed_attempt_is_not_cached_or_reused(self, provider, home):
        provider.side_effect = [self.actor([self.call(), self.call()]),
                                iter([self.decision()]), iter([self.decision()]), self.reply()]
        home.side_effect = [self.receipt("failed"), self.receipt("queued")]
        latch = Mock()
        deepseek.agent_answer(self.context, 300, user_id=self.user.pk, before_mutation=latch)
        self.assertEqual(provider.call_count, 4)
        self.assertEqual(home.call_count, 2)
        self.assertEqual(latch.call_count, 2)

    @patch("apps.charm.home_tools.run_home_tool")
    @patch("apps.charm.deepseek.stream_completion")
    def test_denied_attempt_is_not_cached_and_later_attempt_still_needs_review(self, provider, home):
        provider.side_effect = [self.actor([self.call(), self.call()]),
                                iter([self.decision("deny", "different_action")]),
                                iter([self.decision()]), self.reply()]
        home.return_value = self.receipt()
        latch = Mock()
        deepseek.agent_answer(self.context, 300, user_id=self.user.pk, before_mutation=latch)
        self.assertEqual(provider.call_count, 4)
        home.assert_called_once()
        latch.assert_called_once()

    @patch("apps.charm.home_tools.run_home_tool")
    @patch("apps.charm.deepseek.stream_completion")
    def test_receipt_reuse_does_not_cross_user_turns(self, provider, home):
        provider.side_effect = [self.actor([self.call()]), iter([self.decision()]), self.reply(),
                                self.actor([self.call()]), iter([self.decision()]), self.reply()]
        home.side_effect = [self.receipt(), self.receipt()]
        latch = Mock()
        for _ in range(2):
            deepseek.agent_answer(self.context, 300, user_id=self.user.pk, before_mutation=latch)
        self.assertEqual(provider.call_count, 6)
        self.assertEqual(home.call_count, 2)
        self.assertEqual(latch.call_count, 2)
