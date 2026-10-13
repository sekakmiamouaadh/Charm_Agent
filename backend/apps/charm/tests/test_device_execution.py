"""Direct action replay barriers; no physical devices or provider requests."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import threading
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection, connections, IntegrityError
from django.test import TransactionTestCase
from django.utils import timezone

from .. import deepseek, home_assistant as ha, home_tools
from ..models import DeviceActionExecution, DeviceCommand, HomeAssistantCommand, HomeAssistantConnection, HomeAssistantEntity, HomeDevice


class DeviceActionExecutionTests(TransactionTestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("execution-owner")
        self.other = get_user_model().objects.create_user("execution-other")
        self.device = HomeDevice.objects.create(user=self.user, installation_id=uuid4(),
            node_id="123", name="Desk light", supports_on_off=True, supports_level=True)
        self.server = HomeAssistantConnection.objects.create(user=self.user, installation_id=uuid4(),
            instance_id="fixture-home", name="Fixture home", last_seen_at=timezone.now(),
            services={"light": {"turn_on": {"target": True, "fields": {"brightness": {}}},
                                "turn_off": {"target": True, "fields": {}}}})
        self.entity = HomeAssistantEntity.objects.create(connection=self.server,
            entity_id="light.desk", name="HA desk", domain="light", state="off", observed_at=timezone.now())
        for module in (home_tools, ha):
            mocked = patch.object(module, "COMMAND_RECEIPT_WAIT_SECONDS", 0)
            mocked.start()
            self.addCleanup(mocked.stop)

    def matter(self, *, key="owned-action", value=1, user=None, identifier=None):
        return json.loads(home_tools.control_light(user or self.user.pk,
            identifier or str(self.device.pk), "power", value, execution_key=key))

    def assistant(self, *, key="owned-ha-action", data=None, service="turn_on"):
        return json.loads(ha.run_tool(self.user.pk, "control_home_assistant_entity", json.dumps({
            "entity_id": str(self.entity.pk).upper(), "service": service, "data": data or {}}), execution_key=key))

    def test_exact_matter_replay_returns_original_receipt_even_when_device_is_now_offline(self):
        original = self.matter()
        command = DeviceCommand.objects.get(pk=original["command_id"])
        command.status = DeviceCommand.Status.FAILED
        command.error = "fixture failure"
        command.save()
        HomeDevice.objects.filter(pk=self.device.pk).update(last_seen_at=timezone.now() - timedelta(minutes=5))
        repeated = self.matter()
        self.assertEqual(repeated["command_id"], original["command_id"])
        self.assertEqual(repeated["status"], "failed")
        self.assertEqual(DeviceCommand.objects.count(), 1)
        self.assertEqual(DeviceActionExecution.objects.count(), 1)

    def test_exact_ha_replay_returns_original_uncertain_receipt_without_another_action(self):
        original = self.assistant(data={"brightness": 40})
        HomeAssistantCommand.objects.filter(pk=original["command_id"]).update(status="uncertain")
        HomeAssistantConnection.objects.filter(pk=self.server.pk).update(enabled=False, last_seen_at=None)
        repeated = self.assistant(data={"brightness": 40})
        self.assertEqual(repeated["command_id"], original["command_id"])
        self.assertEqual(repeated["status"], "uncertain")
        self.assertEqual(HomeAssistantCommand.objects.count(), 1)

    def test_changed_arguments_or_tool_cannot_reuse_a_key(self):
        self.matter()
        self.assertEqual(self.matter(value=0)["status"], "error")
        self.assertEqual(self.assistant(key="owned-action")["status"], "error")
        self.assertEqual(DeviceCommand.objects.count(), 1)
        self.assertEqual(HomeAssistantCommand.objects.count(), 0)
        self.assistant(data={"brightness": 40})
        self.assertEqual(self.assistant(data={"brightness": 41})["status"], "error")
        self.assertEqual(HomeAssistantCommand.objects.count(), 1)

    def test_command_or_target_deletion_preserves_non_replayable_tombstones(self):
        original = self.matter()
        DeviceCommand.objects.get(pk=original["command_id"]).delete()
        self.assertEqual(self.matter()["status"], "error")
        self.assertFalse(DeviceCommand.objects.exists())
        self.assertIsNone(DeviceActionExecution.objects.get(key="owned-action").device_command_id)
        self.assistant()
        self.entity.delete()
        self.assertEqual(self.assistant()["status"], "error")
        self.assertFalse(HomeAssistantCommand.objects.exists())
        self.assertIsNone(DeviceActionExecution.objects.get(key="owned-ha-action").home_assistant_command_id)

    def test_owner_key_isolation_and_no_cross_account_target_admission(self):
        first = self.matter()
        self.assertEqual(self.matter(user=self.other.pk)["status"], "error")
        other_device = HomeDevice.objects.create(user=self.other, installation_id=uuid4(), node_id="456", name="Other light")
        second = self.matter(user=self.other.pk, identifier=str(other_device.pk))
        self.assertNotEqual(first["command_id"], second["command_id"])
        self.assertEqual(DeviceActionExecution.objects.filter(key="owned-action").count(), 2)

    def test_ledger_failure_rolls_back_the_command_and_does_not_poison_key(self):
        with patch.object(DeviceActionExecution.objects, "create", side_effect=IntegrityError("fixture")):
            with self.assertRaises(IntegrityError):
                self.matter()
        self.assertFalse(DeviceCommand.objects.exists())
        self.assertFalse(DeviceActionExecution.objects.exists())
        self.assertIn("command_id", self.matter())

    def test_invalid_keys_or_rejected_capabilities_create_no_ledger_or_command(self):
        for key in ("", "x" * 257, {"invalid": True}, "contains\x00null"):
            self.assertEqual(self.matter(key=key)["status"], "error")
        self.assertEqual(self.assistant(service="restart")["status"], "error")
        self.assertFalse(DeviceActionExecution.objects.exists())
        self.assertFalse(DeviceCommand.objects.exists())
        self.assertFalse(HomeAssistantCommand.objects.exists())

    def test_calls_without_a_key_remain_independent(self):
        self.assertNotEqual(self.matter(key=None)["command_id"], self.matter(key=None)["command_id"])
        self.assertNotEqual(self.assistant(key=None)["command_id"], self.assistant(key=None)["command_id"])
        self.assertFalse(DeviceActionExecution.objects.exists())

    def test_matter_tool_aliases_share_the_same_canonical_action(self):
        args = json.dumps({"device_id": str(self.device.pk), "action": "power", "value": 1})
        first = json.loads(home_tools.run_home_tool(self.user.pk, "control_home_light", args, execution_key="alias"))
        repeated = json.loads(home_tools.run_home_tool(self.user.pk, "control_home_device", args, execution_key="alias"))
        self.assertEqual(first["command_id"], repeated["command_id"])
        self.assertEqual(DeviceCommand.objects.count(), 1)

    def test_receipt_waiting_releases_the_account_transaction(self):
        for module, call, model, key in ((home_tools, self.matter, DeviceCommand, "owned-action"),
                                        (ha, self.assistant, HomeAssistantCommand, "owned-ha-action")):
            with self.subTest(provider=module.__name__):
                def receipt(_delay):
                    self.assertFalse(connection.in_atomic_block)
                    self.assertTrue(DeviceActionExecution.objects.filter(key=key).exists())
                    command = model.objects.latest("created_at")
                    command.status = "accepted"
                    command.save(update_fields=["status"])
                with patch.object(module, "COMMAND_RECEIPT_WAIT_SECONDS", 1), patch.object(module.time, "sleep", side_effect=receipt):
                    self.assertEqual(call()["status"], "accepted")

    def test_real_tool_loop_forwards_stable_keys_to_both_executors_across_reconnect(self):
        for module, executor_name, name, arguments, model in (
            (home_tools, "run_home_tool", "control_home_device",
             {"device_id": str(self.device.pk), "action": "power", "value": 1}, DeviceCommand),
            (ha, "run_tool", "control_home_assistant_entity",
             {"entity_id": str(self.entity.pk), "service": "turn_on", "data": {}}, HomeAssistantCommand),
        ):
            with self.subTest(provider=name):
                request_id = "voice-owned-reconnect-" + name
                calls = [{"id": identifier, "type": "function", "function": {
                    "name": name, "arguments": json.dumps(payload)}} for identifier, payload in (
                    ("first-provider-call", arguments),
                    ("reconnected-provider-call", dict(reversed(tuple(arguments.items())))))]
                events = []
                for call in calls:
                    events.extend([iter([{"type": "tool_calls", "calls": [call],
                        "usage": (5, 2), "reasoning_content": ""}]), iter([{
                        "type": "complete", "completion": deepseek.Completion("The request is queued, not confirmed.", 5, 2)}])])
                with patch.object(deepseek, "account_access_allowed", return_value=True), \
                        patch.object(deepseek, "review_mutation", side_effect=lambda _user, _context, call, *_, **__: (call, None, None)), \
                        patch.object(deepseek, "stream_completion", side_effect=events), \
                        patch.object(module, executor_name, wraps=getattr(module, executor_name)) as executor:
                    for _ in range(2):
                        result = list(deepseek.stream_agent_completion([
                            {"role": "user", "content": "Turn on the desk light"}], 512,
                            user_id=self.user.pk, request_id=request_id))
                        self.assertEqual(result[-1]["type"], "complete")
                self.assertEqual(executor.call_count, 2)
                keys = [item.kwargs.get("execution_key") for item in executor.call_args_list]
                expected = deepseek._request_execution_key(request_id, calls[0])
                self.assertIsNotNone(expected)
                self.assertEqual(keys, [expected, expected])
                self.assertEqual(model.objects.count(), 1)
                self.assertEqual(DeviceActionExecution.objects.filter(user=self.user, key=expected).count(), 1)

    def test_rejected_tool_loop_never_creates_a_command_or_execution_record(self):
        call = {"id": "denied-provider-call", "type": "function", "function": {
            "name": "control_home_device", "arguments": json.dumps({
                "device_id": str(self.device.pk), "action": "power", "value": 1})}}
        with patch.object(deepseek, "account_access_allowed", return_value=True), \
                patch.object(deepseek, "review_mutation", return_value=(call, None, "Action NOT taken: not_requested.")), \
                patch.object(deepseek, "stream_completion", side_effect=[iter([{
                    "type": "tool_calls", "calls": [call], "usage": (5, 2), "reasoning_content": ""}]), iter([{
                    "type": "complete", "completion": deepseek.Completion("No action was taken.", 5, 2)}])]):
            list(deepseek.stream_agent_completion([{"role": "user", "content": "Is the light on?"}],
                512, user_id=self.user.pk, request_id="voice-denied-request"))
        self.assertFalse(DeviceCommand.objects.exists())
        self.assertFalse(DeviceActionExecution.objects.exists())

    @skipUnless(connection.vendor == "postgresql", "Account row locks require PostgreSQL")
    def test_concurrent_identical_matter_and_ha_reconnects_create_one_command_each(self):
        for call, model in ((self.matter, DeviceCommand), (self.assistant, HomeAssistantCommand)):
            with self.subTest(provider=model.__name__):
                barrier = threading.Barrier(4)
                def run():
                    close_old_connections()
                    try:
                        barrier.wait(timeout=3)
                        return call()
                    finally:
                        connections.close_all()
                with ThreadPoolExecutor(max_workers=4) as pool:
                    results = list(pool.map(lambda _: run(), range(4)))
                self.assertEqual(len({result["command_id"] for result in results}), 1)
                self.assertEqual(model.objects.count(), 1)

    @skipUnless(connection.vendor == "postgresql", "Account row locks require PostgreSQL")
    def test_concurrent_conflicting_arguments_admit_exactly_one_action(self):
        barrier = threading.Barrier(2)
        def run(value):
            close_old_connections()
            try:
                barrier.wait(timeout=3)
                return self.matter(value=value)
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, (0, 1)))
        self.assertEqual(sum(result["status"] == "error" for result in results), 1)
        self.assertEqual(DeviceCommand.objects.count(), 1)
        self.assertEqual(DeviceActionExecution.objects.count(), 1)
