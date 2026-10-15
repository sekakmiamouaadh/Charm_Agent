"""No-provider, no-device tests for the outbound bridge's independent I/O paths."""
import importlib.util
import json
from pathlib import Path
import queue
import threading
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from uuid import uuid4

from django.test import SimpleTestCase


SCRIPT = Path(__file__).resolve().parents[4] / "tools" / "home-assistant-bridge.py"
spec = importlib.util.spec_from_file_location("charm_ha_bridge_latency", SCRIPT)
bridge_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge_module)


class HomeAssistantBridgeLatencyTests(SimpleTestCase):
    def setUp(self):
        self.bridge = bridge_module.Bridge({"charm_url": "https://charm.example", "connection_id": str(uuid4()),
            "bridge_token": "fixture-bridge-token", "home_assistant_url": "http://homeassistant.local:8123",
            "home_assistant_token": "fixture-ha-token"})
        self.bridge.cloud = MagicMock(return_value={})
        self.command = {"id": str(uuid4()), "entity_id": "light.desk", "domain": "light", "service": "turn_on",
                        "data": {"brightness": 40}}
        self.state = {"entity_id": "light.desk", "state": "on", "attributes": {"brightness": 40, "access_token": "never-report"}}

    def test_accepted_service_has_one_post_then_exact_target_fresh_get(self):
        with patch.object(bridge_module, "request_json", side_effect=[[{"entity_id": "light.other", "state": "on"}], self.state]) as request:
            self.assertEqual(self.bridge.execute(self.command), "accepted")
        self.assertEqual(request.call_count, 2)
        first, second = request.call_args_list
        self.assertTrue(first.args[0].endswith("/api/services/light/turn_on"))
        self.assertEqual(first.args[2], {"entity_id": "light.desk", "brightness": 40})
        self.assertTrue(second.args[0].endswith("/api/states/light.desk"))
        self.assertEqual(len(second.args), 2)  # GET, with no service body or retry.
        self.assertEqual(second.kwargs["timeout"], 2)
        self.assertEqual(self.bridge.cloud.call_args_list[0].args[1], {"status": "started"})
        self.assertEqual(self.bridge.cloud.call_args_list[1].args[1], {"status": "accepted"})
        receipt = self.bridge.cloud.call_args_list[2].args[1]
        self.assertEqual(receipt["status"], "accepted")
        self.assertTrue(receipt["observation"]["after_service"])
        self.assertEqual(receipt["observation"]["attributes"], {"brightness": 40})

    def test_source_and_mode_reports_survive_bridge_sanitizing_without_secrets(self):
        report = self.bridge.observation({"entity_id": "media_player.fixture", "state": "on",
            "attributes": {"source": "HDMI 2", "fan_mode": "auto", "preset_mode": "eco", "option": "test", "access_token": "private"}})
        self.assertEqual(report["attributes"], {"source": "HDMI 2", "fan_mode": "auto", "preset_mode": "eco", "option": "test"})

    def test_api_acceptance_is_persisted_before_a_slow_state_read(self):
        def request(url, _token, _data=None, **kwargs):
            if "/api/states/" in url:
                self.assertEqual(self.bridge.cloud.call_args.args[1], {"status": "accepted"})
                self.assertEqual(self.bridge.cloud.call_args.kwargs["timeout"], 2)
                raise TimeoutError("slow state read")
            return []

        with patch.object(bridge_module, "request_json", side_effect=request) as calls:
            self.assertEqual(self.bridge.execute(self.command), "accepted")
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(self.bridge.cloud.call_count, 2)

    def test_lost_acceptance_receipt_retries_feedback_without_replaying_service(self):
        self.bridge.cloud.side_effect = [{}, TimeoutError(), {}, {}]
        with patch.object(bridge_module, "request_json", side_effect=[[], self.state]) as calls, \
                patch.object(self.bridge.stop, "wait"):
            self.assertEqual(self.bridge.execute(self.command), "accepted")
        self.assertEqual(len([call for call in calls.call_args_list if len(call.args) > 2]), 1)
        receipts = [call.args[1] for call in self.bridge.cloud.call_args_list]
        self.assertEqual(receipts[:3], [{"status": "started"}, {"status": "accepted"}, {"status": "accepted"}])
        self.assertIn("observation", receipts[-1])

    def test_definite_receipt_rejection_is_not_retried(self):
        self.bridge.cloud.side_effect = HTTPError("https://charm.example", 409, "closed", {}, None)
        with self.assertRaises(HTTPError):
            self.bridge.report_receipt("commands/fixture/", {"status": "accepted"})
        self.bridge.cloud.assert_called_once()

    def test_one_lost_start_or_receipt_does_not_strand_later_polled_commands(self):
        second = {**self.command, "id": str(uuid4())}
        with patch.object(self.bridge, "execute", side_effect=[TimeoutError(), "accepted"]) as execute, patch("builtins.print"):
            self.bridge.execute_pending([self.command, second])
        self.assertEqual([call.args[0] for call in execute.call_args_list], [self.command, second])

    def test_state_read_failure_or_wrong_target_keeps_api_acceptance_without_replay(self):
        for read in (TimeoutError(), {**self.state, "entity_id": "light.other"}):
            with self.subTest(read_type=type(read).__name__):
                self.bridge.cloud.reset_mock()
                with patch.object(bridge_module, "request_json", side_effect=[[], read]) as request:
                    self.assertEqual(self.bridge.execute(self.command), "accepted")
                self.assertEqual(request.call_count, 2)
                self.assertEqual(self.bridge.cloud.call_args.args[1], {"status": "accepted"})

    def test_uncertain_service_result_never_reads_or_replays_a_mutation(self):
        with patch.object(bridge_module, "request_json", side_effect=TimeoutError) as request:
            self.assertEqual(self.bridge.execute(self.command), "uncertain")
        request.assert_called_once()
        self.assertEqual(self.bridge.cloud.call_args.args[1], {"status": "uncertain"})

    def test_tv_already_off_has_fresh_read_receipt_and_no_power_toggle(self):
        command = {**self.command, "entity_id": "media_player.tv", "domain": "media_player", "service": "turn_off", "data": {}}
        with patch.object(bridge_module, "request_json", return_value={"entity_id": "media_player.tv", "state": "off", "attributes": {}}) as request:
            self.assertEqual(self.bridge.execute(command), "accepted")
        request.assert_called_once()
        self.assertTrue(request.call_args.args[0].endswith('/api/states/media_player.tv'))
        receipt = self.bridge.cloud.call_args.args[1]
        self.assertTrue(receipt["observation"]["before_service"])
        self.assertNotIn("after_service", receipt["observation"])

    def test_tv_unknown_state_never_gets_a_blind_off_request(self):
        command = {**self.command, "entity_id": "media_player.tv", "domain": "media_player", "service": "turn_off", "data": {}}
        for state in ({"entity_id": "media_player.tv", "state": "unknown"}, TimeoutError()):
            with self.subTest(state=type(state).__name__):
                with patch.object(bridge_module, "request_json", side_effect=state if isinstance(state, Exception) else None, return_value=state) as request:
                    self.assertEqual(self.bridge.execute(command), "failed")
                request.assert_called_once()
                self.assertEqual(self.bridge.cloud.call_args.args[1], {"status": "failed", "failure_code": "preflight_unavailable"})

    def test_tv_on_still_sends_one_off_service_and_reads_its_result(self):
        command = {**self.command, "entity_id": "media_player.tv", "domain": "media_player", "service": "turn_off", "data": {}}
        with patch.object(bridge_module, "request_json", side_effect=[
                {"entity_id": "media_player.tv", "state": "on"}, [],
                {"entity_id": "media_player.tv", "state": "off"}]) as request:
            self.assertEqual(self.bridge.execute(command), "accepted")
        self.assertEqual(request.call_count, 3)
        self.assertEqual(len([call for call in request.call_args_list if len(call.args) > 2]), 1)

    def test_lost_single_start_response_does_not_call_home_assistant(self):
        self.bridge.cloud.side_effect = TimeoutError
        with patch.object(bridge_module, "request_json") as request:
            with self.assertRaises(TimeoutError):
                self.bridge.execute(self.command)
        request.assert_not_called()

    def test_inventory_network_wait_does_not_block_command_poll(self):
        inventory_started, release_inventory, polled = threading.Event(), threading.Event(), threading.Event()

        def inventory():
            inventory_started.set()
            release_inventory.wait(2)
            return True

        def cloud(path, _data=None):
            if path == "poll/":
                self.assertTrue(inventory_started.wait(1))
                self.assertFalse(release_inventory.is_set())
                polled.set()
                self.bridge.stop.set()
                release_inventory.set()
            return {"commands": []}

        self.bridge.cloud.side_effect = cloud
        with patch.object(self.bridge, "sync_inventory", side_effect=inventory), patch.object(self.bridge, "state_loop", side_effect=lambda: self.bridge.stop.wait(2)):
            self.bridge.run()
        self.assertTrue(polled.is_set())

    def test_state_retry_keeps_same_batch_and_body_while_age_increases(self):
        self.bridge.cloud.side_effect = [TimeoutError(), {}]
        states = [self.bridge.observation(self.state)]
        with patch.object(bridge_module.time, "monotonic", side_effect=[10, 10.1, 10.6]), patch.object(self.bridge.stop, "wait"):
            self.bridge.upload_states(states)
        first, retry = [call.args[1] for call in self.bridge.cloud.call_args_list]
        self.assertEqual(first["batch_id"], retry["batch_id"])
        self.assertEqual(first["states"], retry["states"])
        self.assertGreater(retry["batch_age_seconds"], first["batch_age_seconds"])
        self.assertEqual(first["baseline"], False)

    def test_state_events_are_received_and_ordered_while_baseline_upload_is_blocked(self):
        all_received = threading.Event()
        incoming = queue.Queue()
        messages = [{"type": "auth_required"}, {"type": "auth_ok"},
            {"type": "result", "id": 1, "success": True},
            {"type": "result", "id": 2, "success": True, "result": [{**self.state, "state": "off"}]}]
        messages += [{"type": "event", "id": 1, "event": {"data": {"new_state": {**self.state, "state": state}}}}
                     for state in ("on", "off", "on")]
        for message in messages:
            incoming.put(message)

        class Socket:
            event_count = 0
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def send(self, _):
                pass
            def close(self):
                pass
            def recv(self, timeout=None):
                try:
                    value = incoming.get(timeout=timeout)
                except queue.Empty:
                    raise TimeoutError from None
                if value.get("type") == "event":
                    self.event_count += 1
                    if self.event_count == 3:
                        all_received.set()
                return json.dumps(value)

        uploads = []
        def upload(states, *, baseline=False):
            uploads.append((states, baseline))
            if baseline:
                self.assertTrue(all_received.wait(1), "State reception was blocked by baseline upload")
            else:
                self.bridge.stop.set()

        with patch.object(self.bridge, "socket", return_value=Socket()), patch.object(self.bridge, "upload_states", side_effect=upload):
            self.bridge.state_stream()
        self.assertTrue(uploads[0][1])
        self.assertEqual([row["state"] for row in uploads[1][0]], ["on", "off", "on"])
        self.assertFalse(uploads[1][1])
        self.assertGreaterEqual(uploads[1][0][0]["age_seconds"], uploads[1][0][-1]["age_seconds"])

    def test_distributed_bridge_copies_are_identical(self):
        distribution = SCRIPT.parents[1] / "ios" / "home-assistant-bridge" / "home-assistant-bridge.py"
        self.assertEqual(SCRIPT.read_bytes(), distribution.read_bytes())

    def test_periodic_baseline_shares_live_event_receive_order_and_preserves_stable_state(self):
        incoming = queue.Queue()
        all_received = threading.Event()
        clock = {"now": 0}
        for message in [
            {"type": "auth_required"}, {"type": "auth_ok"},
            {"type": "result", "id": 1, "success": True},
            {"type": "result", "id": 2, "success": True, "result": [{**self.state, "state": "off"}]},
            {"type": "event", "id": 1, "event": {"data": {"new_state": {**self.state, "state": "on"}}}},
            {"type": "result", "id": 3, "success": True, "result": [{**self.state, "state": "on"}]},
            {"type": "event", "id": 1, "event": {"data": {"new_state": {**self.state, "state": "off"}}}},
        ]:
            incoming.put(message)

        class Socket:
            sent = []
            events = 0
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def send(self, data):
                self.sent.append(json.loads(data))
            def close(self):
                pass
            def recv(self, timeout=None):
                try:
                    value = incoming.get(timeout=timeout)
                except queue.Empty:
                    raise TimeoutError from None
                if value.get("type") == "event":
                    self.events += 1
                    clock["now"] = 16
                    if self.events == 2:
                        all_received.set()
                return json.dumps(value)

        socket = Socket()
        uploads = []
        def upload(states, *, baseline=False):
            uploads.append((states, baseline))
            if len(uploads) == 1:
                self.assertTrue(all_received.wait(1))
            if len(uploads) == 4:
                self.bridge.stop.set()

        with patch.object(self.bridge, "socket", return_value=socket), \
                patch.object(self.bridge, "upload_states", side_effect=upload), \
                patch.object(bridge_module.time, "monotonic", side_effect=lambda: clock["now"]):
            self.bridge.state_stream()
        self.assertEqual([(rows[0]["state"], baseline) for rows, baseline in uploads],
                         [("off", True), ("on", False), ("on", True), ("off", False)])
        self.assertEqual([row["id"] for row in socket.sent if row.get("type") == "get_states"], [2, 3])
