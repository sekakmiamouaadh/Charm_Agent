"""Reuse fictional receipts only while later writes have not invalidated them.

The actual agent loop runs, but account access, review preparation, provider
decisions, and every tool executor are mocked. No account or home data is read.
"""
import json
from contextlib import ExitStack
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from .. import deepseek, intent


class MutationReceiptCacheTests(SimpleTestCase):
    first_device = "11111111-1111-4111-8111-111111111111"
    second_device = "22222222-2222-4222-8222-222222222222"
    first_schedule = "33333333-3333-4333-8333-333333333333"
    recreated_schedule = "44444444-4444-4444-8444-444444444444"
    unrelated_schedule = "55555555-5555-4555-8555-555555555555"

    def setUp(self):
        refresh = patch("apps.charm.deepseek._refresh_schedule_receipts", side_effect=lambda user, receipts: receipts)
        refresh.start()
        self.addCleanup(refresh.stop)
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.provider = stack.enter_context(patch.object(
            deepseek, "stream_completion", side_effect=self.stream))
        stack.enter_context(patch("apps.charm.house_context.snapshot_for_turn", return_value=""))
        self.preparation = stack.enter_context(patch.object(
            intent, "prepare_review", side_effect=self.prepare))
        self.access = stack.enter_context(patch.object(
            deepseek, "account_access_allowed", return_value=True))
        self.executor = stack.enter_context(patch.object(
            deepseek, "run_agent_tool", side_effect=self.execute))
        self.log = stack.enter_context(patch.object(deepseek.logger, "info"))
        self.latch = Mock()
        self.writes = []
        self.created_schedules = []
        self.execution_keys = []
        self.durable_receipts = {}
        self.control_statuses = iter([])
        self.reviews = 0
        self.call_index = 0
        self.actor_batches = iter([])
        self.names = {self.first_device: "Fictional lamp",
                      self.second_device: "Fictional kitchen lamp"}
        self.device_ids = {identifier: identifier for identifier in self.names}
        self.device_ids.update({name.casefold(): identifier
                                for identifier, name in self.names.items()})

    def control_arguments(self, arguments):
        """Resolve fixture aliases and keep the fields retained by prepare_review."""
        return {"device_id": self.device_ids[arguments["device_id"].strip().casefold()],
                "action": arguments["action"], "value": arguments["value"]}

    def canonical_arguments(self, name, arguments):
        if name in {"control_home_device", "control_home_light"}:
            arguments = self.control_arguments(arguments)
        elif name == "execute_timed_action":
            device = self.device_ids[arguments["device_id"].strip().casefold()]
            arguments = {"title": arguments["title"].strip(), "device_id": device,
                         "action": arguments["action"],
                         "initial_value": arguments["initial_value"],
                         "final_value": arguments["final_value"],
                         "duration_seconds": arguments["duration_seconds"]}
        elif name in {"schedule_action", "create_automation"}:
            actions = []
            for action in arguments["actions"]:
                if action["tool"] == "control_home_device":
                    normalized = self.control_arguments(action)
                    actions.append({"tool": action["tool"], **normalized,
                                    "device_name": self.names[normalized["device_id"]]})
                else:
                    actions.append(dict(action))
            arguments = {**arguments, "actions": actions}
        return json.dumps(arguments, sort_keys=True)

    def prepare(self, user_id, context, name, arguments):
        self.assertEqual(user_id, 424242)
        return intent.ReviewInput([
            {"role": "user", "content": "Fictional review fixture"},
        ], self.canonical_arguments(name, json.loads(arguments))), None

    def call(self, name, arguments):
        self.call_index += 1
        return {"id": f"fictional-call-{self.call_index}", "type": "function", "function": {
            "name": name, "arguments": json.dumps(arguments)}}

    def control(self, value, *, action="power", device=None):
        return self.call("control_home_device", {
            "device_id": device or self.first_device, "action": action, "value": value})

    def schedule(self):
        return self.call("schedule_action", {
            "title": "Fictional lamp off", "delay_seconds": 5,
            "actions": [{"tool": "control_home_device", "device_id": self.first_device,
                         "action": "power", "value": 0}],
        })

    def cancel(self, identifier):
        return self.call("cancel_automation", {"automation_id": identifier})

    def timed(self, *, device=None):
        return self.call("execute_timed_action", {
            "title": "Fictional lamp briefly on", "device_id": device or self.first_device,
            "action": "power", "initial_value": 1, "final_value": 0, "duration_seconds": 5})

    def stream(self, messages, max_tokens, **options):
        if options.get("json_output"):
            self.reviews += 1
            return iter([{"type": "complete", "completion": deepseek.Completion(
                json.dumps({"decision": "allow", "reason": "matched"}), 2, 1,
                cached_prompt_tokens=1)}])
        calls = next(self.actor_batches, None)
        if calls is not None:
            return iter([{"type": "tool_calls", "calls": calls,
                          "usage": (10, 3), "reasoning_content": ""}])
        return iter([{"type": "complete", "completion": deepseek.Completion(
            "Fictional actions handled.", 4, 2)}])

    def execute(self, user_id, call, *, execution_key=None):
        self.assertEqual(user_id, 424242)
        name = call["function"]["name"]
        arguments = json.loads(call["function"]["arguments"])
        if name == "list_automations":
            return json.dumps({"items": []})
        self.execution_keys.append((name, execution_key))
        # Durable identity retains its original plan, even after cancellation.
        # A new logical effect must therefore arrive with a different key.
        if execution_key is not None and execution_key in self.durable_receipts:
            return self.durable_receipts[execution_key]
        self.writes.append((name, arguments))
        if name == "control_home_device":
            return json.dumps({"status": next(self.control_statuses, "queued"),
                               "command_id": f"fictional-{len(self.writes)}",
                               "device": self.names[arguments["device_id"]],
                               "action": arguments["action"], "requested_value": arguments["value"]})
        if name in {"schedule_action", "execute_timed_action"}:
            identifier = (self.first_schedule if not self.created_schedules
                          else self.recreated_schedule)
            self.created_schedules.append(identifier)
            receipt = {"status": "created", "id": identifier, "title": arguments["title"]}
            if name == "execute_timed_action":
                receipt.update(phase="waiting", duration_seconds=arguments["duration_seconds"],
                               countdown_started=False, initial_status="queued",
                               initial_observed=False, final_observed=False,
                               final_status=None, due_at=None)
            else:
                receipt["actions"] = arguments["actions"]
            result = json.dumps(receipt)
            if execution_key is not None:
                self.durable_receipts[execution_key] = result
            return result
        if name == "cancel_automation":
            return "Automation cancelled."
        raise AssertionError("Unexpected fictional tool")

    def answer(self, batches, *, request_id=None):
        self.actor_batches = iter(batches)
        return deepseek.agent_answer([
            {"role": "user", "content": "Perform the fictional sequence as requested."},
        ], 200, user_id=424242, before_mutation=self.latch, request_id=request_id)

    def assert_counts(self, *, writes, reviews, proposals, cache_hits, discovery=0):
        self.assertEqual(len(self.writes), writes)
        self.assertEqual(self.executor.call_count, writes + discovery)
        self.assertEqual(self.latch.call_count, writes)
        self.assertEqual(self.reviews, reviews)
        self.assertEqual(self.preparation.call_count, proposals)
        metrics = self.log.call_args.args[0] % self.log.call_args.args[1:]
        self.assertIn(f"interpretation_checks={proposals}", metrics)
        self.assertIn(f"review_cache_hits={cache_hits}", metrics)
        self.assertIn(f"review_model_calls={reviews}", metrics)

    def tool_receipts(self):
        return [message["content"] for message in self.provider.call_args_list[-1].args[0]
                if message.get("role") == "tool"]

    def plan_keys(self, name):
        keys = [key for tool, key in self.execution_keys if tool == name]
        for key in keys:
            self.assertIsInstance(key, str)
            self.assertRegex(key, r"^[0-9a-f]{64}$")
        return keys

    def test_exact_canonical_duplicate_reuses_receipt_review_and_latch(self):
        first = self.control(1, device="Fictional lamp")
        repeated = self.call("control_home_device", {
            "value": 1, "action": "power", "device_id": self.first_device})
        result = self.answer([[first, repeated]])
        self.assert_counts(writes=1, reviews=1, proposals=2, cache_hits=1)
        self.assertGreaterEqual(self.access.call_count, 4)
        self.assertEqual(self.provider.call_count, 3)
        self.assertEqual((result.prompt_tokens, result.completion_tokens,
                          result.cached_prompt_tokens), (16, 6, 1))
        first_receipt, repeated_receipt = self.tool_receipts()
        self.assertEqual(first_receipt, repeated_receipt)

    def test_on_off_on_executes_all_three_controls(self):
        self.answer([[self.control(1), self.control(0), self.control(1)]])
        self.assert_counts(writes=3, reviews=3, proposals=3, cache_hits=0)
        self.assertEqual([arguments["value"] for _, arguments in self.writes], [1, 0, 1])

    def test_brightness_50_60_50_executes_all_three_controls(self):
        self.answer([[self.control(value, action="brightness") for value in (50, 60, 50)]])
        self.assert_counts(writes=3, reviews=3, proposals=3, cache_hits=0)
        self.assertEqual([arguments["value"] for _, arguments in self.writes], [50, 60, 50])

    def test_brightness_that_turns_power_on_invalidates_prior_off_receipt(self):
        # iOS uses MoveToLevelWithOnOff: a positive brightness write can turn ON.
        self.answer([[self.control(0), self.control(60, action="brightness"), self.control(0)]])
        self.assert_counts(writes=3, reviews=3, proposals=3, cache_hits=0)
        self.assertEqual([(arguments["action"], arguments["value"])
                          for _, arguments in self.writes],
                         [("power", 0), ("brightness", 60), ("power", 0)])

    def test_another_device_control_preserves_first_device_duplicate(self):
        self.answer([[self.control(1), self.control(0, device=self.second_device),
                      self.control(1, device="Fictional lamp")]])
        self.assert_counts(writes=2, reviews=2, proposals=3, cache_hits=1)
        self.assertEqual([arguments["device_id"] for _, arguments in self.writes],
                         [self.first_device, self.second_device])
        first_receipt, _, repeated_receipt = self.tool_receipts()
        self.assertEqual(first_receipt, repeated_receipt)

    def test_matching_cancellation_invalidates_schedule_receipt_for_reschedule(self):
        self.answer([[self.call("list_automations", {})],
                     [self.schedule(), self.cancel(self.first_schedule), self.schedule()]])
        self.assert_counts(writes=3, reviews=3, proposals=3, cache_hits=0, discovery=1)
        self.assertEqual([name for name, _ in self.writes],
                         ["schedule_action", "cancel_automation", "schedule_action"])
        self.assertEqual(self.created_schedules, [self.first_schedule, self.recreated_schedule])
        self.assertEqual(self.writes[0][1], self.writes[-1][1])
        receipts = self.tool_receipts()
        self.assertEqual(json.loads(receipts[1])["id"], self.first_schedule)
        self.assertEqual(json.loads(receipts[-1])["id"], self.recreated_schedule)

    def test_unrelated_cancellation_preserves_valid_schedule_duplicate(self):
        self.answer([[self.call("list_automations", {})],
                     [self.schedule(), self.cancel(self.unrelated_schedule), self.schedule()]])
        self.assert_counts(writes=2, reviews=2, proposals=3, cache_hits=1, discovery=1)
        self.assertEqual([name for name, _ in self.writes],
                         ["schedule_action", "cancel_automation"])
        self.assertEqual(self.created_schedules, [self.first_schedule])
        receipts = self.tool_receipts()
        self.assertEqual(receipts[1], receipts[-1])

    def test_request_id_matching_cancellation_uses_a_new_durable_schedule_key(self):
        self.answer([[self.call("list_automations", {})],
                     [self.schedule(), self.cancel(self.first_schedule), self.schedule()]],
                    request_id="fictional-request")
        self.assert_counts(writes=3, reviews=3, proposals=3, cache_hits=0, discovery=1)
        original, recreated = self.plan_keys("schedule_action")
        self.assertNotEqual(original, recreated)
        self.assertEqual(self.created_schedules, [self.first_schedule, self.recreated_schedule])
        receipts = self.tool_receipts()
        self.assertEqual(receipts[1], self.durable_receipts[original])
        self.assertEqual(receipts[-1], self.durable_receipts[recreated])
        self.assertNotEqual(json.loads(receipts[1])["id"], json.loads(receipts[-1])["id"])

    def test_request_id_unrelated_cancellation_preserves_original_durable_receipt(self):
        self.answer([[self.call("list_automations", {})],
                     [self.schedule(), self.cancel(self.unrelated_schedule), self.schedule()]],
                    request_id="fictional-request")
        self.assert_counts(writes=2, reviews=2, proposals=3, cache_hits=1, discovery=1)
        keys = self.plan_keys("schedule_action")
        self.assertEqual(len(keys), 1)
        self.assertEqual(self.created_schedules, [self.first_schedule])
        receipts = self.tool_receipts()
        self.assertEqual(receipts[1], self.durable_receipts[keys[0]])
        self.assertEqual(receipts[-1], receipts[1])

    def test_successful_control_invalidates_timed_plan_durable_key(self):
        self.answer([[self.call("list_automations", {})],
                     [self.timed(), self.control(0), self.timed()]],
                    request_id="fictional-request")
        self.assert_counts(writes=3, reviews=3, proposals=3, cache_hits=0, discovery=1)
        original, recreated = self.plan_keys("execute_timed_action")
        self.assertNotEqual(original, recreated)
        self.assertEqual([name for name, _ in self.writes],
                         ["execute_timed_action", "control_home_device", "execute_timed_action"])
        self.assertEqual(self.created_schedules, [self.first_schedule, self.recreated_schedule])
        self.assertEqual(self.writes[0][1], self.writes[-1][1])
        self.assertEqual(len(self.durable_receipts), 2)

    def test_brightness_control_invalidates_power_timed_plan_durable_key(self):
        self.answer([[self.call("list_automations", {})],
                     [self.timed(), self.control(60, action="brightness"), self.timed()]],
                    request_id="fictional-request")
        self.assert_counts(writes=3, reviews=3, proposals=3, cache_hits=0, discovery=1)
        original, recreated = self.plan_keys("execute_timed_action")
        self.assertNotEqual(original, recreated)
        self.assertEqual(self.created_schedules, [self.first_schedule, self.recreated_schedule])

    def test_failed_control_preserves_prior_successful_timed_plan_receipt(self):
        self.control_statuses = iter(["failed"])
        self.answer([[self.call("list_automations", {})],
                     [self.timed(), self.control(0), self.timed()]],
                    request_id="fictional-request")
        self.assert_counts(writes=2, reviews=2, proposals=3, cache_hits=1, discovery=1)
        keys = self.plan_keys("execute_timed_action")
        self.assertEqual(len(keys), 1)
        self.assertEqual(self.created_schedules, [self.first_schedule])
        receipts = self.tool_receipts()
        self.assertEqual(json.loads(receipts[2])["status"], "failed")
        self.assertEqual(receipts[-1], self.durable_receipts[keys[0]])
        self.assertEqual(receipts[-1], receipts[1])

    def test_exact_timed_duplicate_prepares_twice_but_reviews_and_executes_once(self):
        first = self.timed(device="Fictional lamp")
        arguments = json.loads(first["function"]["arguments"])
        arguments["device_id"] = self.first_device
        repeated = self.call("execute_timed_action", dict(reversed(list(arguments.items()))))
        self.answer([[self.call("list_automations", {})], [first, repeated]],
                    request_id="fictional-request")
        self.assert_counts(writes=1, reviews=1, proposals=2, cache_hits=1, discovery=1)
        self.assertGreaterEqual(self.access.call_count, 4)
        keys = self.plan_keys("execute_timed_action")
        self.assertEqual(len(keys), 1)
        receipts = self.tool_receipts()
        self.assertEqual(receipts[1], self.durable_receipts[keys[0]])
        self.assertEqual(receipts[-1], receipts[1])
