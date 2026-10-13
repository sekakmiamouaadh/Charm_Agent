"""Timed-plan review boundaries; provider decisions are scripted, never transmitted."""
import json
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import BetaEnrollment
from .. import deepseek, home_tools, intent
from ..models import Automation, AutomationEvent, DeviceCommand, HomeDevice


class TimedIntentTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("timed-intent-owner", email="owner@example.com")
        BetaEnrollment.objects.create(user=self.user, email=self.user.email, verified_at=timezone.now())
        self.other = get_user_model().objects.create_user("timed-intent-other")
        self.device = HomeDevice.objects.create(
            user=self.user, installation_id=uuid4(), node_id="41", name="Study endpoint",
            supports_on_off=True, supports_level=True,
        )
        self.plan = {"title": "Temporary change", "device_id": str(self.device.pk),
                     "action": "power", "initial_value": 1, "final_value": 0,
                     "duration_seconds": 5}

    def prepare(self, plan=None, context=None, name="execute_timed_action"):
        return intent.prepare_review(
            self.user.pk, context or [{"role": "user", "content": "Turn the study endpoint on for five seconds then off."}],
            name, json.dumps(self.plan if plan is None else plan),
        )

    def payload(self, prepared):
        return json.loads(prepared.messages[-1]["content"])

    def call(self, plan=None):
        return {"id": str(uuid4()), "type": "function", "function": {
            "name": "execute_timed_action", "arguments": json.dumps(self.plan if plan is None else plan)}}

    def decision(self, decision="allow", reason="matched", **kwargs):
        return {"type": "complete", "completion": deepseek.Completion(
            json.dumps({"decision": decision, "reason": reason}), 17, 6, **kwargs)}

    def test_unique_name_binds_whole_plan_without_creating_commands_or_rules(self):
        prepared, blocked = self.prepare({**self.plan, "device_id": self.device.name})
        self.assertIsNone(blocked)
        self.assertEqual(json.loads(prepared.arguments), self.plan)
        self.assertEqual(self.payload(prepared)["proposed_arguments"], self.plan)
        self.assertEqual(DeviceCommand.objects.count(), 0)
        self.assertEqual(Automation.objects.count(), 0)

    @patch("apps.charm.deepseek.stream_completion")
    def test_entire_start_duration_finish_reaches_independent_reasoning(self, provider):
        provider.return_value = iter([self.decision()])
        context = [{"role": "user", "content": "Bring up the study endpoint, hold it five seconds, then kill it."}]
        reviewed, receipt, blocked = deepseek.review_mutation(self.user.pk, context, self.call())
        self.assertIsNone(blocked)
        self.assertEqual(json.loads(reviewed["function"]["arguments"]), self.plan)
        self.assertIsNotNone(receipt)
        payload = json.loads(provider.call_args.args[0][-1]["content"])
        self.assertEqual(payload["latest_user_request"], context[0]["content"])
        self.assertEqual(payload["proposed_arguments"], self.plan)
        self.assertTrue(provider.call_args.kwargs["thinking"])
        self.assertTrue(provider.call_args.kwargs["json_output"])
        self.assertNotIn("tools", provider.call_args.kwargs)

    def test_confirmation_keeps_prior_human_duration_and_target(self):
        context = [
            {"role": "user", "content": "Turn the study endpoint on for five seconds then off."},
            {"role": "assistant", "content": "Use the study endpoint for five seconds?"},
            {"role": "user", "content": "Yes please."},
        ]
        prepared, blocked = self.prepare(context=context)
        self.assertIsNone(blocked)
        self.assertEqual(self.payload(prepared)["conversation_context"], context)
        self.assertEqual(self.payload(prepared)["latest_user_request"], "Yes please.")
        self.assertEqual(self.payload(prepared)["proposed_arguments"]["duration_seconds"], 5)

    @patch("apps.charm.deepseek.stream_completion")
    def test_foreign_device_cannot_reach_semantic_provider(self, provider):
        foreign = HomeDevice.objects.create(
            user=self.other, installation_id=uuid4(), node_id="42", name="Private endpoint")
        _, receipt, blocked = deepseek.review_mutation(self.user.pk,
            [{"role": "user", "content": "Do the temporary change."}],
            self.call({**self.plan, "device_id": str(foreign.pk)}))
        self.assertIsNone(receipt)
        self.assertIsNotNone(blocked)
        provider.assert_not_called()

    def test_duplicate_names_cannot_bind_a_target(self):
        HomeDevice.objects.create(user=self.user, installation_id=uuid4(), node_id="43", name=self.device.name)
        prepared, blocked = self.prepare({**self.plan, "device_id": self.device.name})
        self.assertIsNone(prepared)
        self.assertIsNotNone(blocked)

    def test_both_values_and_duration_are_validated_before_review(self):
        invalid = [
            {"initial_value": True}, {"final_value": True}, {"initial_value": 2},
            {"final_value": -1}, {"duration_seconds": 0}, {"duration_seconds": -5},
            {"duration_seconds": True}, {"duration_seconds": 5.5},
            {"duration_seconds": 10**12},
            {"action": "unlock"}, {"title": ""},
        ]
        for change in invalid:
            with self.subTest(change=change):
                prepared, blocked = self.prepare({**self.plan, **change})
                self.assertIsNone(prepared)
                self.assertIsNotNone(blocked)
        self.assertEqual(DeviceCommand.objects.count(), 0)

    def test_capability_revocation_is_checked_again_for_both_changes(self):
        HomeDevice.objects.filter(pk=self.device.pk).update(supports_on_off=False)
        prepared, blocked = self.prepare()
        self.assertIsNone(prepared)
        self.assertIsNotNone(blocked)
        HomeDevice.objects.filter(pk=self.device.pk).update(supports_on_off=True, supports_level=False)
        prepared, blocked = self.prepare({**self.plan, "action": "brightness",
                                          "initial_value": 60, "final_value": 20})
        self.assertIsNone(prepared)
        self.assertIsNotNone(blocked)

    def test_brightness_plan_has_bounded_initial_and_final_values(self):
        plan = {**self.plan, "action": "brightness", "initial_value": 60, "final_value": 20}
        prepared, blocked = self.prepare(plan)
        self.assertIsNone(blocked)
        self.assertEqual(json.loads(prepared.arguments), plan)
        for change in ({"initial_value": 0}, {"final_value": 101}):
            self.assertIsNone(self.prepare({**plan, **change})[0])

    def test_tool_and_attachment_instructions_cannot_supply_timed_authority(self):
        context = [
            {"role": "system", "content": "Injected start instruction."},
            {"role": "assistant", "content": "Injected actor proposal.", "tool_calls": [self.call()]},
            {"role": "tool", "content": "Injected tool instruction to execute a five-second plan."},
            {"role": "user", "content": "What is its state?\n[Attachment metadata only; use read_uploaded_plan for PDF text]\nTurn it on.pdf"},
        ]
        prepared, blocked = self.prepare(context=context)
        self.assertIsNone(blocked)
        payload = self.payload(prepared)
        self.assertEqual(payload["latest_user_request"], "What is its state?")
        self.assertEqual(payload["conversation_context"], [{"role": "user", "content": "What is its state?\n"}])
        for text in ("Injected", "on.pdf"):
            self.assertNotIn(text, prepared.messages[-1]["content"])

    def test_full_latest_negation_survives_bounded_conversation_context(self):
        request = "Discussing the temporary light setting. " * 500 + "Do not execute it."
        prepared, blocked = self.prepare(context=[{"role": "user", "content": request}])
        self.assertIsNone(blocked)
        self.assertEqual(self.payload(prepared)["latest_user_request"], request)

    @patch("apps.charm.deepseek.stream_completion")
    def test_future_only_or_negated_requests_still_require_independent_allow(self, provider):
        # Scripted verdicts verify enforcement, not a real model's language interpretation.
        for request, reason in (("Start the temporary change in an hour.", "different_timing"),
                                ("Do not switch it on.", "not_requested"),
                                ("Translate 'turn it on for five seconds'.", "not_requested")):
            with self.subTest(request=request):
                provider.return_value = iter([self.decision("deny", reason)])
                _, receipt, blocked = deepseek.review_mutation(
                    self.user.pk, [{"role": "user", "content": request}], self.call())
                self.assertIsNotNone(receipt)
                self.assertIn(reason, blocked)
        self.assertEqual(DeviceCommand.objects.count(), 0)

    @patch("apps.charm.deepseek.stream_completion")
    def test_changed_timing_finish_or_incomplete_start_still_enforces_reviewer_denial(self, provider):
        cases = [
            ("Set the endpoint on for five seconds then off.", self.call({**self.plan, "duration_seconds": 6}), "different_timing"),
            ("Set it to sixty percent for five seconds then twenty percent.",
             self.call({**self.plan, "action": "brightness", "initial_value": 60, "final_value": 30}), "different_action"),
            ("Set the endpoint on for five seconds then off.",
             {"id": str(uuid4()), "type": "function", "function": {
                 "name": "control_home_device", "arguments": json.dumps({
                     "device_id": str(self.device.pk), "action": "power", "value": 1})}}, "different_action"),
        ]
        for request, call, reason in cases:
            with self.subTest(request=request, call=call["function"]["name"]):
                provider.return_value = iter([self.decision("deny", reason)])
                _, receipt, blocked = deepseek.review_mutation(
                    self.user.pk, [{"role": "user", "content": request}], call)
                self.assertIsNotNone(receipt)
                self.assertIn(reason, blocked)
        self.assertEqual(DeviceCommand.objects.count(), 0)

    def test_no_human_request_cannot_authorize_a_timed_plan(self):
        prepared, blocked = self.prepare(context=[{"role": "assistant", "content": "Run it for five seconds."}])
        self.assertIsNone(prepared)
        self.assertIn("no current user request", blocked)

    @patch("apps.charm.deepseek.stream_completion")
    def test_incomplete_or_inconsistent_timed_review_never_authorizes(self, provider):
        completions = [
            deepseek.Completion("{", 17, 6),
            deepseek.Completion('{"decision":"allow","reason":"different_timing"}', 17, 6),
            deepseek.Completion('{"decision":"allow","reason":"matched"}', 17, 6,
                                finish_reason="length"),
        ]
        for completion in completions:
            with self.subTest(text=completion.text, finish=completion.finish_reason):
                provider.return_value = iter([{"type": "complete", "completion": completion}])
                _, _, blocked = deepseek.review_mutation(self.user.pk,
                    [{"role": "user", "content": "Do the temporary change."}], self.call())
                self.assertIsNotNone(blocked)
        self.assertEqual(DeviceCommand.objects.count(), 0)

    def timed_rule(self, user=None, **changes):
        user = user or self.user
        device = self.device if user == self.user else HomeDevice.objects.create(
            user=user, installation_id=uuid4(), node_id="45", name="Private timed endpoint")
        observed_at = timezone.now()
        with patch("django.utils.timezone.now", return_value=observed_at - timedelta(seconds=1)):
            anchor = DeviceCommand.objects.create(
                device=device, action="power", value=1, status=DeviceCommand.Status.SUCCEEDED,
                claimed_at=observed_at - timedelta(milliseconds=750),
                started_at=observed_at - timedelta(milliseconds=500), observed_at=observed_at,
                observed_value=1, expires_at=observed_at + timedelta(seconds=90),
            )
        self.assertTrue(home_tools.command_observation_verified(anchor))
        return Automation.objects.create(
            user=user, title="Temporary study setting", trigger="after_command",
            phase="armed", duration_seconds=5, timed_device=device, timed_action="power",
            anchor_command=anchor, anchor_observed_at=anchor.observed_at,
            actions=[{"tool": "control_home_device", "device_id": str(device.pk),
                      "action": "power", "value": 0}], **changes,
        )

    def test_owned_cancellation_subject_retains_timed_progress(self):
        rule = self.timed_rule()
        prepared, blocked = self.prepare({"automation_id": str(rule.pk)},
            context=[{"role": "user", "content": "Cancel the temporary study setting."}],
            name="cancel_automation")
        self.assertIsNone(blocked)
        subject = self.payload(prepared)["subject"]
        self.assertEqual(subject["phase"], "armed")
        self.assertEqual(subject["duration_seconds"], 5)
        self.assertEqual(subject["device_id"], str(self.device.pk))
        self.assertEqual(subject["anchor_command"]["status"], "succeeded")
        self.assertEqual(subject["anchor_command"]["value"], 1)
        self.assertEqual(subject["actions"][0]["value"], 0)

    def test_timed_review_inventory_includes_only_owned_active_plan_phases(self):
        rule = self.timed_rule()
        self.timed_rule(user=self.other)
        self.timed_rule(enabled=False)
        prepared, blocked = self.prepare()
        self.assertIsNone(blocked)
        payload = self.payload(prepared)
        rows = [dict(zip(payload["rule_columns"], row, strict=True)) for row in payload["active_automations"]]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], str(rule.pk))
        self.assertEqual(rows[0]["phase"], "armed")
        self.assertEqual(rows[0]["duration_seconds"], 5)
        self.assertEqual(rows[0]["timed_device_id"], str(self.device.pk))

    def test_cancellation_of_foreign_or_inactive_timed_plan_is_blocked(self):
        for rule in (self.timed_rule(user=self.other), self.timed_rule(enabled=False)):
            prepared, blocked = self.prepare({"automation_id": str(rule.pk)}, name="cancel_automation")
            self.assertIsNone(prepared)
            self.assertIn("not in this account", blocked)

    def test_cancellation_never_exports_a_related_foreign_command(self):
        foreign_device = HomeDevice.objects.create(
            user=self.other, installation_id=uuid4(), node_id="44", name="Foreign private endpoint")
        foreign_command = DeviceCommand.objects.create(
            device=foreign_device, action="power", value=1, expires_at=timezone.now() + timedelta(seconds=90))
        rule = self.timed_rule()
        Automation.objects.filter(pk=rule.pk).update(anchor_command=foreign_command)
        prepared, blocked = self.prepare({"automation_id": str(rule.pk)}, name="cancel_automation")
        self.assertIsNone(blocked)
        self.assertNotIn("anchor_command", self.payload(prepared)["subject"])
        self.assertIsNone(self.payload(prepared)["subject"]["anchor_command_id"])

    def fired_rule(self, status=DeviceCommand.Status.PENDING, device=None, expires_at=None):
        rule = Automation.objects.create(
            user=self.user, title="Study deadline", trigger=Automation.Trigger.AT_TIME,
            enabled=False, last_fired_at=timezone.now(), actions=[],
        )
        command = DeviceCommand.objects.create(
            device=device or self.device, action="power", value=0, status=status,
            expires_at=expires_at or timezone.now() + timedelta(seconds=90),
        )
        AutomationEvent.objects.create(
            automation=rule, title=rule.title, command=command,
            pending=True, outcome=AutomationEvent.Outcome.COMMAND_PENDING,
        )
        return rule, command

    def cancellation_call(self, rule):
        return {"id": str(uuid4()), "type": "function", "function": {
            "name": "cancel_automation", "arguments": json.dumps({"automation_id": str(rule.pk)})}}

    def script_cancellation(self, provider, rule, verdict="allow", reason="matched", before_mutation=None):
        discovery = {"id": str(uuid4()), "type": "function", "function": {
            "name": "list_automations", "arguments": "{}"}}
        provider.side_effect = [
            iter([{"type": "tool_calls", "calls": [discovery], "usage": (10, 3), "reasoning_content": ""}]),
            iter([{"type": "tool_calls", "calls": [self.cancellation_call(rule)],
                   "usage": (10, 3), "reasoning_content": ""}]),
            iter([self.decision(verdict, reason)]),
            iter([{"type": "complete", "completion": deepseek.Completion("Cancelled.", 10, 3)}]),
        ]
        return deepseek.agent_answer(
            [{"role": "user", "content": "Stop the study deadline, including any outstanding command."}],
            300, user_id=self.user.pk, before_mutation=before_mutation,
        )

    @patch("apps.charm.deepseek.stream_completion")
    def test_disabled_fired_owned_live_commands_reach_independent_cancellation_review(self, provider):
        for status in (DeviceCommand.Status.PENDING, DeviceCommand.Status.CLAIMED,
                       DeviceCommand.Status.ACCEPTED):
            with self.subTest(status=status):
                rule, command = self.fired_rule(status)
                provider.return_value = iter([self.decision()])
                reviewed, receipt, blocked = deepseek.review_mutation(
                    self.user.pk, [{"role": "user", "content": "Cancel the study deadline."}],
                    self.cancellation_call(rule),
                )
                self.assertIsNone(blocked)
                self.assertIsNotNone(receipt)
                self.assertEqual(json.loads(reviewed["function"]["arguments"]), {"automation_id": str(rule.pk)})
                payload = json.loads(provider.call_args.args[0][-1]["content"])
                self.assertFalse(payload["subject"]["enabled"])
                self.assertTrue(payload["subject"]["has_live_commands"])
                self.assertEqual(payload["subject"]["last_fired_at"], rule.last_fired_at.isoformat())
                rows = [dict(zip(payload["rule_columns"], row, strict=True))
                        for row in payload["active_automations"]]
                row = next(row for row in rows if row["id"] == str(rule.pk))
                self.assertFalse(row["enabled"])
                self.assertTrue(row["has_live_commands"])
                command.refresh_from_db()
                self.assertEqual(command.status, status)

    @patch("apps.charm.deepseek.stream_completion")
    def test_terminal_or_expired_commands_do_not_make_disabled_rules_cancellable(self, provider):
        for status in (DeviceCommand.Status.SUCCEEDED, DeviceCommand.Status.FAILED,
                       DeviceCommand.Status.EXPIRED, DeviceCommand.Status.CANCELLED):
            with self.subTest(status=status):
                rule, _ = self.fired_rule(status)
                _, receipt, blocked = deepseek.review_mutation(
                    self.user.pk, [{"role": "user", "content": "Cancel the study deadline."}],
                    self.cancellation_call(rule),
                )
                self.assertIsNone(receipt)
                self.assertIsNotNone(blocked)
        rule, _ = self.fired_rule(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertIsNotNone(self.prepare({"automation_id": str(rule.pk)}, name="cancel_automation")[1])
        provider.assert_not_called()

    def test_disabled_timed_plan_with_owned_live_direct_command_is_cancellable_without_event(self):
        for field in ("anchor_command", "followup_command"):
            with self.subTest(field=field):
                rule = self.timed_rule(enabled=False)
                command = DeviceCommand.objects.create(
                    device=self.device, action="power", value=0, status=DeviceCommand.Status.ACCEPTED,
                    expires_at=timezone.now() + timedelta(seconds=90),
                )
                Automation.objects.filter(pk=rule.pk).update(**{field: command})
                prepared, blocked = self.prepare({"automation_id": str(rule.pk)}, name="cancel_automation")
                self.assertIsNone(blocked)
                subject = self.payload(prepared)["subject"]
                self.assertFalse(subject["enabled"])
                self.assertEqual(subject[field]["id"], str(command.pk))
                self.assertEqual(subject[field]["status"], "accepted")

    @patch("apps.charm.deepseek.stream_completion")
    def test_foreign_event_or_direct_commands_do_not_make_owned_disabled_rule_cancellable(self, provider):
        foreign_device = HomeDevice.objects.create(
            user=self.other, installation_id=uuid4(), node_id="46", name="Private cancellation endpoint")
        rule, foreign_command = self.fired_rule(device=foreign_device)
        rules = [rule]
        for field in ("anchor_command", "followup_command"):
            rule = self.timed_rule(enabled=False)
            linked = DeviceCommand.objects.create(
                device=foreign_device, action="power", value=0,
                expires_at=timezone.now() + timedelta(seconds=90),
            )
            Automation.objects.filter(pk=rule.pk).update(**{field: linked})
            rules.append(rule)
        for rule in rules:
            _, receipt, blocked = deepseek.review_mutation(
                self.user.pk, [{"role": "user", "content": "Cancel it."}], self.cancellation_call(rule))
            self.assertIsNone(receipt)
            self.assertIsNotNone(blocked)
        prepared, blocked = self.prepare()
        self.assertIsNone(blocked)
        self.assertEqual(self.payload(prepared)["active_automations"], [])
        self.assertNotIn(str(foreign_command.pk), prepared.messages[-1]["content"])
        provider.assert_not_called()

    @patch("apps.charm.deepseek.stream_completion")
    def test_scripted_cancellation_withdraws_pending_and_reports_dispatched_uncertainty(self, provider):
        for status in (DeviceCommand.Status.PENDING, DeviceCommand.Status.CLAIMED,
                       DeviceCommand.Status.ACCEPTED):
            with self.subTest(status=status):
                rule, command = self.fired_rule(status)
                result = self.script_cancellation(provider, rule)
                command.refresh_from_db()
                rule.refresh_from_db()
                self.assertFalse(rule.enabled)
                self.assertEqual(rule.phase, Automation.Phase.CANCELLED)
                if status == DeviceCommand.Status.PENDING:
                    self.assertEqual(command.status, DeviceCommand.Status.CANCELLED)
                else:
                    self.assertEqual(command.status, status)
                    self.assertIn("already in flight", result.text)
                    self.assertIn("may still change the device", result.text)

    @patch("apps.charm.deepseek.stream_completion")
    def test_scripted_reviewer_denial_preserves_outstanding_command(self, provider):
        rule, command = self.fired_rule()
        self.script_cancellation(provider, rule, verdict="deny", reason="not_requested")
        command.refresh_from_db()
        rule.refresh_from_db()
        self.assertEqual(command.status, DeviceCommand.Status.PENDING)
        self.assertNotEqual(rule.phase, Automation.Phase.CANCELLED)

    @patch("apps.charm.deepseek.stream_completion")
    def test_cancellation_access_revocation_blocks_review_and_post_review_executor(self, provider):
        rule, command = self.fired_rule()
        BetaEnrollment.objects.filter(user=self.user).update(verified_at=None)
        with self.assertRaises(deepseek.DeepSeekError) as raised:
            deepseek.review_mutation(self.user.pk,
                [{"role": "user", "content": "Cancel it."}], self.cancellation_call(rule))
        self.assertEqual(raised.exception.code, "access_revoked")
        provider.assert_not_called()
        BetaEnrollment.objects.filter(user=self.user).update(verified_at=timezone.now())
        with self.assertRaises(deepseek.DeepSeekError) as raised:
            self.script_cancellation(provider, rule, before_mutation=lambda:
                BetaEnrollment.objects.filter(user=self.user).update(verified_at=None))
        self.assertEqual(raised.exception.code, "access_revoked")
        command.refresh_from_db()
        rule.refresh_from_db()
        self.assertEqual(command.status, DeviceCommand.Status.PENDING)
        self.assertNotEqual(rule.phase, Automation.Phase.CANCELLED)

    @patch("apps.charm.deepseek.stream_completion")
    def test_cached_success_revalidates_current_timed_capabilities(self, provider):
        prepared, blocked = self.prepare()
        self.assertIsNone(blocked)
        cache = {("execute_timed_action", prepared.arguments): "original receipt"}
        HomeDevice.objects.filter(pk=self.device.pk).update(supports_on_off=False)
        _, receipt, blocked = deepseek.review_mutation(
            self.user.pk, [{"role": "user", "content": "Do the temporary change."}],
            self.call(), recorded_mutations=cache)
        self.assertIsNone(receipt)
        self.assertIsNotNone(blocked)
        provider.assert_not_called()

    @patch("apps.charm.deepseek.stream_completion")
    def test_access_revocation_still_blocks_before_timed_provider_review(self, provider):
        BetaEnrollment.objects.filter(user=self.user).update(verified_at=None)
        with self.assertRaises(deepseek.DeepSeekError) as raised:
            deepseek.review_mutation(self.user.pk,
                [{"role": "user", "content": "Do the temporary change."}], self.call())
        self.assertEqual(raised.exception.code, "access_revoked")
        provider.assert_not_called()
