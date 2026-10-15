"""HA bridge ownership, inventory fidelity, fail-closed control and memory."""
import hashlib
import importlib.util
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from unittest import skipUnless
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, TransactionTestCase
from django.db import connection, connections
from django.test.utils import CaptureQueriesContext
from django.urls import Resolver404, resolve
from django.utils import timezone

from apps.accounts.models import MatterController, MobileSession
from .. import agent_memory, deepseek, home_assistant as ha, intent
from ..models import HomeAssistantCommand, HomeAssistantConnection, HomeAssistantEntity, HomeAssistantStateBatch

BASE = "/design-preview/charm/home-assistant/"


def snapshot():
    return {"devices": [{"id": "box", "name": "Living room controller", "area": "Living room",
                          "manufacturer": "Example", "model": "Bridge"},
                         {"id": "no-entities", "name": "Disabled device"}],
            "entities": [
                {"entity_id": "light.desk", "name": "Desk light", "device_id": "box", "state": "off",
                 "attributes": {"brightness": 10, "access_token": "must-not-leak"}, "age_seconds": 0},
                {"entity_id": "sensor.temperature", "name": "Temperature", "device_id": "box",
                 "state": "24", "attributes": {"unit_of_measurement": "°C"}, "age_seconds": 0},
                {"entity_id": "climate.living", "name": "Air conditioner", "state": "cool", "age_seconds": 0},
                {"entity_id": "switch.disabled", "name": "Disabled switch", "disabled": True}],
            "services": {"light": {"turn_on": {"target": {}, "fields": {"brightness": {"selector": {"number": {"min": 0, "max": 255}}}}},
                                      "turn_off": {"target": {}, "fields": {}}},
                         "climate": {"set_temperature": {"target": {}, "fields": {"temperature": {"required": True}}}},
                         "homeassistant": {"restart": {"fields": {}}}}}


class HomeAssistantTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("ha-owner", email="ha@example.com")
        self.other = get_user_model().objects.create_user("ha-other", email="other@example.com")
        self.install = uuid4()
        self.phone_token = "phone-" + "x" * 60
        self.secret = "bridge-" + "y" * 60
        self.client.force_login(self.user)
        MobileSession.objects.create(user=self.user, token_hash=hashlib.sha256(b"ha-refresh").hexdigest(),
            auth_hash=self.user.get_session_auth_hash(), session_key=self.client.session.session_key,
            matter_installation_id=self.install, last_used_at=timezone.now(),
            expires_at=timezone.now() + timedelta(days=30))
        MatterController.objects.create(user=self.user, installation_id=self.install,
            token_hash=hashlib.sha256(self.phone_token.encode()).hexdigest())
        for target, value in (("apps.charm.views.has_charm_access", True),
                              ("apps.charm.deepseek.account_access_allowed", True),
                              ("apps.charm.home_assistant.COMMAND_RECEIPT_WAIT_SECONDS", 0),
                              ("apps.charm.home_assistant._publish_states", None),
                              ("apps.charm.agent_memory._client", None)):
            mocked = patch(target, value) if target.endswith("COMMAND_RECEIPT_WAIT_SECONDS") else patch(target, return_value=value)
            mocked.start()
            self.addCleanup(mocked.stop)
        result = self.post("setup/", {"installation_id": str(self.install), "instance_id": "ha-instance"}, phone=True)
        self.assertEqual(result.status_code, 200)
        self.connection = HomeAssistantConnection.objects.get(pk=result.json()["connection_id"])
        self.connection.bridge_token_hash = hashlib.sha256(self.secret.encode()).hexdigest()
        self.connection.save()
        self.prefix = str(self.connection.pk) + "/"
        self.assertEqual(self.post(self.prefix + "sync/", snapshot()).status_code, 200)
        self.entity = self.connection.entities.get(entity_id="light.desk")

    def post(self, path, payload=None, *, phone=False, secret=None):
        headers = ({"HTTP_X_CHARM_MATTER_TOKEN": self.phone_token} if phone else
                   {"HTTP_AUTHORIZATION": "Bearer " + (self.secret if secret is None else secret)})
        return self.client.post(BASE + path, json.dumps(payload or {}), content_type="application/json", **headers)

    def control(self, **values):
        return json.loads(ha.run_tool(self.user.pk, "control_home_assistant_entity", json.dumps({
            "entity_id": str(self.entity.pk), "service": "turn_on", **values})))

    def letter_connection(self):
        return HomeAssistantConnection.objects.create(
            id=UUID("abcdefab-cdef-4abc-8def-abcdefabcdef"), user=self.user,
            installation_id=self.install, instance_id="letter-uuid-home", name="Letter UUID fixture")

    def test_uppercase_and_mixed_uuid_routes_sync_poll_and_settings_for_existing_ios_apps(self):
        connection = self.letter_connection()
        lower = str(connection.pk)
        for identifier in (lower, lower.upper(), "AbCdEfAb-cDeF-4aBc-8dEf-AbCdEfAbCdEf"):
            with self.subTest(identifier_case=identifier == identifier.upper()):
                self.assertEqual(self.post(identifier + "/sync/", snapshot(), phone=True).status_code, 200)
                self.assertEqual(self.post(identifier + "/poll/", phone=True).status_code, 200)
                self.assertEqual(self.post(identifier + "/settings/", {"action": "rotate_bridge_token"},
                                           phone=True).status_code, 200)
        connection.refresh_from_db()
        self.assertIsNotNone(connection.last_seen_at)
        self.assertEqual(connection.entities.filter(present=True).count(), 4)

    def test_uppercase_connection_and_command_uuids_keep_single_start_and_owner_checks(self):
        connection = self.letter_connection()
        upper = str(connection.pk).upper()
        self.assertEqual(self.post(upper + "/sync/", snapshot(), phone=True).status_code, 200)
        command = HomeAssistantCommand.objects.create(id=UUID("aaaaaaab-bbcb-4ccd-8dde-eeeffffaaabb"),
            entity=connection.entities.get(entity_id="light.desk"), service="turn_on", status="sent",
            expires_at=timezone.now() + timedelta(minutes=1))
        endpoint = upper + "/commands/" + str(command.pk).upper() + "/"
        matched = resolve(BASE + endpoint)
        self.assertEqual(matched.kwargs, {"pk": connection.pk, "command_id": command.pk})
        self.assertIsInstance(matched.kwargs["pk"], UUID)
        self.assertEqual(self.post(endpoint, {"status": "started"}, phone=True).status_code, 200)
        self.assertEqual(self.post(endpoint, {"status": "started"}, phone=True).status_code, 409)
        self.assertEqual(self.post(endpoint, {"status": "accepted"}, phone=True).status_code, 200)
        self.client.force_login(self.other)
        self.assertEqual(self.post(upper + "/sync/", snapshot(), phone=True).status_code, 403)
        self.assertEqual(self.post(upper + "/poll/", phone=True).status_code, 403)
        self.assertEqual(self.post(upper + "/settings/", {"action": "disconnect"}, phone=True).status_code, 403)
        self.assertEqual(self.post(endpoint, {"status": "accepted"}, phone=True).status_code, 403)

    def test_ha_uuid_converter_rejects_invalid_ids_without_changing_other_uuid_routes(self):
        for identifier in ("not-a-uuid", "zbcdefab-cdef-4abc-8def-abcdefabcdef", "abcdefabcdef4abc8defabcdefabcdef"):
            self.assertEqual(self.post(identifier + "/sync/", snapshot(), phone=True).status_code, 404)
        with self.assertRaises(Resolver404):
            resolve("/design-preview/charm/conversations/ABCDEFAB-CDEF-4ABC-8DEF-ABCDEFABCDEF/")

    def test_import_all_domains_disabled_and_entityless_devices_without_sensitive_attributes(self):
        self.assertEqual(self.connection.devices.filter(present=True).count(), 2)
        self.assertEqual(set(self.connection.entities.values_list("domain", flat=True)), {"light", "sensor", "climate", "switch"})
        self.assertTrue(self.connection.entities.get(entity_id="switch.disabled").disabled)
        self.assertEqual(self.entity.attributes, {"brightness": 10})
        listing = json.loads(ha.run_tool(self.user.pk, "list_home_assistant_entities", "{}"))
        self.assertEqual(len(listing["items"]), 4)
        self.assertIsNone(listing["next_offset"])
        self.assertEqual(json.loads(ha.run_tool(self.other.pk, "list_home_assistant_entities", "{}"))["items"], [])

    def test_invalid_snapshot_does_not_prune_or_partially_change_inventory(self):
        bad = snapshot()
        bad["entities"].append({"entity_id": "bad/path"})
        response = self.post(self.prefix + "sync/", bad)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.connection.entities.filter(present=True).count(), 4)
        for value in [None, [], {"devices": []}, {**snapshot(), "entities": [{"entity_id": "light.x", "device_id": []}]}]:
            self.assertEqual(self.post(self.prefix + "sync/", value).status_code, 400)

    def test_snapshot_marks_removed_entities_absent_and_cancels_queued_command(self):
        result = self.control()
        update = snapshot()
        update["entities"] = []
        self.assertEqual(self.post(self.prefix + "sync/", update).status_code, 200)
        self.entity.refresh_from_db()
        self.assertFalse(self.entity.present)
        self.assertEqual(HomeAssistantCommand.objects.get(pk=result["command_id"]).status, "cancelled")
        self.assertEqual(self.control()["status"], "error")

    def test_cookie_alone_wrong_key_cross_account_and_cross_connection_are_denied(self):
        self.assertEqual(self.client.post(BASE + self.prefix + "poll/", "{}", content_type="application/json").status_code, 403)
        self.assertEqual(self.post(self.prefix + "poll/", secret="wrong").status_code, 403)
        other = HomeAssistantConnection.objects.create(user=self.other, installation_id=uuid4(), instance_id="other", name="Other")
        self.assertEqual(self.post(str(other.pk) + "/poll/").status_code, 403)
        self.assertEqual(self.post(str(other.pk) + "/poll/", phone=True).status_code, 403)
        result = json.loads(ha.run_tool(self.other.pk, "control_home_assistant_entity", json.dumps({
            "entity_id": str(self.entity.pk), "service": "turn_on"})))
        self.assertEqual(result["status"], "error")
        with patch("apps.charm.deepseek.account_access_allowed", return_value=False):
            self.assertEqual(self.post(self.prefix + "poll/").status_code, 403)

    def test_mobile_setup_cannot_rebind_existing_connection_to_another_installation(self):
        with patch("apps.charm.home_assistant_views._authorized_controller", return_value=True):
            result = self.post("setup/", {"installation_id": str(uuid4()), "instance_id": "ha-instance"}, phone=True)
        self.assertEqual(result.status_code, 409)

    def test_targeted_catalog_and_required_fields_are_enforced(self):
        for values in ({"service": "restart"}, {"service": "../../restart"}, {"data": {"area_id": "all"}},
                       {"data": {"brightness": 2, "unknown": 3}}, {"service": []}, {"data": []}):
            self.assertEqual(self.control(**values)["status"], "error")
        climate = self.connection.entities.get(domain="climate")
        args = {"entity_id": str(climate.pk), "service": "set_temperature"}
        self.assertIsNotNone(ha.validate_control(self.user.pk, args)[1])
        args["data"] = {"temperature": 22}
        self.assertIsNone(ha.validate_control(self.user.pk, args)[1])
        self.assertFalse(HomeAssistantCommand.objects.exists())

    def test_claim_start_and_receipt_are_at_most_once_and_not_physical_success(self):
        result = self.control(data={"brightness": 40})
        self.assertEqual(result["status"], "queued")
        poll = self.post(self.prefix + "poll/").json()["commands"]
        self.assertEqual(len(poll), 1)
        self.assertEqual(poll[0]["entity_id"], "light.desk")
        self.assertEqual([row["id"] for row in self.post(self.prefix + "poll/").json()["commands"]], [result["command_id"]])
        endpoint = self.prefix + "commands/" + result["command_id"] + "/"
        self.assertEqual(self.post(endpoint, {"status": "accepted"}).status_code, 409)
        self.assertEqual(self.post(endpoint, {"status": "started"}).status_code, 200)
        self.assertEqual(self.post(endpoint, {"status": "started"}).status_code, 409)
        self.assertEqual(self.post(self.prefix + "poll/").json()["commands"], [])
        accepted = self.post(endpoint, {"status": "accepted"})
        self.assertEqual(accepted.json()["status"], "accepted")
        self.assertIn("unconfirmed", accepted.json()["message"])
        self.assertEqual(self.post(endpoint, {"status": "accepted"}).status_code, 200)
        self.assertEqual(self.post(endpoint, {"status": "failed"}).status_code, 409)
        reply = deepseek._device_receipt_answer([("control_home_assistant_entity", json.dumps(accepted.json()))])
        self.assertIn("accepted", reply)
        self.assertIn("confirmed", reply)
        self.assertNotIn("reported on", reply)

    def test_lost_poll_response_redelivers_only_unstarted_unexpired_owned_commands(self):
        first = self.control()
        second = self.control(service="turn_off")
        claimed = self.post(self.prefix + "poll/").json()["commands"]
        self.assertEqual({item["id"] for item in claimed}, {first["command_id"], second["command_id"]})
        # Ignore that response, as if the bridge lost its connection before
        # receiving the IDs. Neither action has received a start grant.
        repeated = self.post(self.prefix + "poll/").json()["commands"]
        self.assertEqual({item["id"] for item in repeated}, {first["command_id"], second["command_id"]})
        endpoint = self.prefix + "commands/" + first["command_id"] + "/"
        self.assertEqual(self.post(endpoint, {"status": "started"}).status_code, 200)
        self.assertEqual(self.post(endpoint, {"status": "started"}).status_code, 409)
        self.assertEqual([item["id"] for item in self.post(self.prefix + "poll/").json()["commands"]], [second["command_id"]])
        HomeAssistantCommand.objects.filter(pk=second["command_id"]).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.post(self.prefix + "poll/").json()["commands"], [])
        self.assertEqual(HomeAssistantCommand.objects.count(), 2)

    def test_bridge_diagnostics_use_owned_ids_counts_and_codes_without_control_payloads(self):
        with patch("apps.charm.home_assistant_views.diagnostics.emit") as emit:
            self.assertEqual(self.post(self.prefix + "poll/").json()["commands"], [])
            emit.assert_not_called()  # Idle polling does not flood the debug log.
            result = self.control(data={"brightness": 40})
            self.post(self.prefix + "poll/")
            endpoint = self.prefix + "commands/" + result["command_id"] + "/"
            self.post(endpoint, {"status": "started"})
            self.post(endpoint, {"status": "accepted", "observation": {"entity_id": self.entity.entity_id,
                "state": "on", "attributes": {"brightness": 40}, "age_seconds": 0, "after_service": True}})
            self.assertEqual([call.args[2] for call in emit.call_args_list], ["sent", "started", "observed"])
            for call in emit.call_args_list:
                self.assertEqual(call.args[:2], (self.user.pk, "home_assistant"))
                self.assertEqual(call.kwargs["object_type"], "ha_command")
                self.assertEqual(str(call.kwargs["object_id"]), result["command_id"])
                self.assertIsInstance(call.kwargs["duration_ms"], int)
                self.assertNotIn("light.desk", str(call))
                self.assertNotIn("brightness", str(call))
                self.assertNotIn(self.secret, str(call))
            self.assertTrue(emit.call_args.kwargs["details"]["verified"])
            emit.reset_mock()
            self.assertEqual(self.post(endpoint, {"status": "started"}).status_code, 409)
            self.assertEqual(emit.call_args.args[:3], (self.user.pk, "home_assistant", "failed"))
            self.assertEqual(emit.call_args.kwargs["object_type"], "ha_connection")
            self.assertEqual(emit.call_args.kwargs["details"]["status_code"], 409)
            emit.reset_mock()
            self.assertEqual(self.post(self.prefix + "sync/", snapshot()).status_code, 200)
            self.assertEqual(emit.call_args.args[:3], (self.user.pk, "home_assistant", "connected"))
            self.assertEqual(emit.call_args.kwargs["details"], {"online": True, "count": 2, "entity_count": 4})

    def test_pending_change_hides_old_state_until_later_snapshot(self):
        self.assertTrue(ha.entity_info(ha.owned_entity(self.user.pk, str(self.entity.pk)))["state_fresh"])
        result = self.control()
        self.assertFalse(ha.entity_info(ha.owned_entity(self.user.pk, str(self.entity.pk)))["state_fresh"])
        HomeAssistantCommand.objects.filter(pk=result["command_id"]).update(status="accepted", finished_at=timezone.now())
        self.assertFalse(ha.entity_info(ha.owned_entity(self.user.pk, str(self.entity.pk)))["state_fresh"])
        self.post(self.prefix + "sync/", snapshot())
        self.assertTrue(ha.entity_info(ha.owned_entity(self.user.pk, str(self.entity.pk)))["state_fresh"])

    def test_stale_reports_and_offline_bridge_are_never_current(self):
        HomeAssistantConnection.objects.filter(pk=self.connection.pk).update(last_seen_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self.control()["status"], "error")
        self.assertFalse(ha.entity_info(ha.owned_entity(self.user.pk, str(self.entity.pk)))["state_fresh"])
        self.post(self.prefix + "poll/")
        self.assertFalse(ha.entity_info(ha.owned_entity(self.user.pk, str(self.entity.pk)))["state_fresh"])

    def test_disconnect_revokes_bridge_and_cancels_claimed_unstarted_commands(self):
        result = self.control()
        self.post(self.prefix + "poll/")
        self.assertEqual(self.post(self.prefix + "settings/", {"action": "disconnect"}, phone=True).status_code, 200)
        self.assertEqual(self.post(self.prefix + "poll/").status_code, 403)
        self.assertEqual(HomeAssistantCommand.objects.get(pk=result["command_id"]).status, "cancelled")
        self.assertEqual(self.control()["status"], "error")

    def test_expiry_never_requeues_an_unknown_outcome(self):
        result = self.control()
        HomeAssistantCommand.objects.filter(pk=result["command_id"]).update(status="started", expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.post(self.prefix + "poll/").json()["commands"], [])
        command = HomeAssistantCommand.objects.get(pk=result["command_id"])
        self.assertEqual(command.status, "expired")
        self.assertIn("Do not automatically retry", ha.receipt(command)["message"])

    def test_independent_review_receives_owned_subject_and_cannot_use_foreign_entity(self):
        data = json.dumps({"entity_id": str(self.entity.pk), "service": "turn_on", "data": {"brightness": 42}})
        context = [{"role": "user", "content": "Set my desk light to brightness 42"}]
        review, error = intent.prepare_review(self.user.pk, context, "control_home_assistant_entity", data)
        self.assertIsNone(error)
        payload = json.loads(review.messages[1]["content"])
        self.assertEqual(payload["subject"]["entity_id"], "light.desk")
        self.assertEqual(payload["proposed_arguments"]["data"], {"brightness": 42})
        self.assertIn("home_assistant_entities", payload)
        self.assertIsNone(intent.prepare_review(self.other.pk, context, "control_home_assistant_entity", data)[0])
        self.assertIn("control_home_assistant_entity", deepseek.MUTATING_TOOLS)

    def test_state_grounding_accepts_ha_reports_and_rejects_stale_ones(self):
        row = ha.entity_info(ha.owned_entity(self.user.pk, str(self.entity.pk)))
        completion = deepseek.Completion("The desk light reports off.", 0, 0)
        receipts = [("get_home_assistant_entity", json.dumps(row))]
        self.assertEqual(deepseek._grounded_answer("Is the light on?", completion, receipts, set()), completion.text)
        row["state_fresh"] = False
        answer = deepseek._grounded_answer("Is the light on?", completion,
                                           [("get_home_assistant_entity", json.dumps(row))], set())
        self.assertIn("older", answer)

    def test_memory_is_account_scoped_identity_only_and_updates_stable_document(self):
        self.connection.refresh_from_db()
        memory = MagicMock()
        memory.__enter__.return_value = memory
        memory.retain.return_value.success = True
        with patch("apps.charm.agent_memory._client", return_value=memory):
            self.assertTrue(agent_memory.retain_home_assistant_inventory(self.connection))
            saved = memory.retain.call_args.kwargs
            self.assertEqual(saved["bank_id"], f"charm-user-{self.user.pk}")
            self.assertEqual(saved["document_id"], f"home-assistant-{self.connection.pk}")
            self.assertNotIn("must-not-leak", saved["content"])
            self.assertNotIn('"state":', saved["content"])
            self.connection.refresh_from_db()
            self.assertTrue(agent_memory.retain_home_assistant_inventory(self.connection))
            self.assertEqual(memory.retain.call_count, 1)

    def test_memory_failure_preserves_database_inventory_and_retries(self):
        self.connection.refresh_from_db()
        with patch("apps.charm.agent_memory._client", side_effect=TimeoutError):
            self.assertFalse(agent_memory.retain_home_assistant_inventory(self.connection))
        self.connection.refresh_from_db()
        self.assertNotEqual(self.connection.memory_hash, self.connection.inventory_hash)
        self.assertEqual(self.connection.entities.filter(present=True).count(), 4)

    def test_key_rotation_revokes_previous_key_without_returning_ha_credentials(self):
        rotated = self.post(self.prefix + "settings/", {"action": "rotate_bridge_token"}, phone=True)
        self.assertEqual(rotated.status_code, 200)
        new_token = rotated.json()["bridge_token"]
        self.connection.refresh_from_db()
        self.assertNotEqual(self.connection.bridge_token_hash, new_token)
        self.assertEqual(self.post(self.prefix + "poll/").status_code, 403)
        self.assertEqual(self.post(self.prefix + "poll/", secret=new_token).status_code, 200)
        self.assertEqual(self.post(self.prefix + "poll/", phone=True).status_code, 200)

    def test_memory_queue_runs_after_commit_and_does_not_block_sync(self):
        with patch("apps.charm.agent_memory.queue_home_assistant_inventory") as enqueue:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.post(self.prefix + "sync/", snapshot())
                self.assertFalse(response.json()["memory_saved"])
                enqueue.assert_not_called()
            enqueue.assert_called_once_with(self.connection.pk)

    def test_bridge_with_real_local_websocket_and_http_simulator(self):
        """Exercise discovery data -> cloud inventory -> agent command -> HA REST."""
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread
        from websockets.sync.server import serve
        script = Path(__file__).resolve().parents[4] / "tools" / "home-assistant-bridge.py"
        spec = importlib.util.spec_from_file_location("charm_ha_bridge_test", script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        actions = []
        state_reads = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                actions.append((self.path, self.headers.get("Authorization"),
                                json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b"[]")

            def do_GET(self):
                state_reads.append((self.path, self.headers.get("Authorization")))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"entity_id": "light.desk", "state": "on",
                    "attributes": {"brightness": 99, "access_token": "never-import"}}).encode())

        registry = {
            "config/area_registry/list": [{"area_id": "living", "name": "Living"}],
            "config/device_registry/list": [{"id": "box", "name": "Light", "area_id": "living"},
                                            {"id": "empty", "name": "No entities"}],
            "config/entity_registry/list": [{"entity_id": "light.desk", "device_id": "box"},
                                            {"entity_id": "sensor.disabled", "disabled_by": "user"}],
            "get_states": [{"entity_id": "light.desk", "state": "off", "attributes": {
                "friendly_name": "Desk", "brightness": 30, "access_token": "never-import"}},
                {"entity_id": "sensor.unregistered", "state": "42", "attributes": {}}],
            "get_services": snapshot()["services"],
        }

        def websocket(socket):
            socket.send(json.dumps({"type": "auth_required"}))
            auth = json.loads(socket.recv(timeout=2))
            if auth != {"type": "auth", "access_token": "local-test-token"}:
                socket.send(json.dumps({"type": "auth_invalid"}))
                return
            socket.send(json.dumps({"type": "auth_ok"}))
            for _ in range(5):
                call = json.loads(socket.recv(timeout=2))
                socket.send(json.dumps({"id": call["id"], "type": "result", "success": True,
                                        "result": registry[call["type"]]}))

        http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        http_thread = Thread(target=http.serve_forever, daemon=True)
        http_thread.start()
        try:
            with serve(websocket, "127.0.0.1", 0) as server:
                ws_thread = Thread(target=server.serve_forever, daemon=True)
                ws_thread.start()
                config = {"charm_url": "https://charm.example", "connection_id": str(self.connection.pk),
                          "bridge_token": self.secret, "home_assistant_token": "local-test-token",
                          "home_assistant_url": f"http://127.0.0.1:{server.socket.getsockname()[1]}"}
                bridge = module.Bridge(config)
                report = bridge.snapshot()
                server.shutdown()
                ws_thread.join(timeout=3)
            self.assertEqual(len(report["devices"]), 2)
            self.assertEqual(len(report["entities"]), 3)
            self.assertNotIn("never-import", json.dumps(report))
            self.assertEqual(self.post(self.prefix + "sync/", report).status_code, 200)
            control = self.control(data={"brightness": 99})
            queued = self.post(self.prefix + "poll/").json()["commands"][0]
            config["home_assistant_url"] = f"http://127.0.0.1:{http.server_port}"

            def cloud(path, payload=None, **kwargs):
                result = self.post(self.prefix + path, payload)
                if result.status_code != 200:
                    raise module.BridgeError("Rejected")
                return result.json()

            bridge.cloud = cloud
            self.assertEqual(bridge.execute(queued), "accepted")
            self.assertEqual(actions, [("/api/services/light/turn_on", "Bearer local-test-token",
                                        {"entity_id": "light.desk", "brightness": 99})])
            self.assertEqual(state_reads, [("/api/states/light.desk", "Bearer local-test-token")])
            with self.assertRaises(module.BridgeError):
                bridge.execute(queued)
            self.assertEqual(len(actions), 1)
            command = HomeAssistantCommand.objects.select_related("entity").get(pk=control["command_id"])
            self.assertEqual(command.status, "observed")
            self.assertTrue(ha.command_observation_verified(command))
            self.assertFalse(ha.receipt(command)["physical_completion_verified"])
        finally:
            http.shutdown()
            http.server_close()
            http_thread.join(timeout=3)

    def test_bridge_transport_failure_is_uncertain_and_never_replayed(self):
        script = Path(__file__).resolve().parents[4] / "tools" / "home-assistant-bridge.py"
        spec = importlib.util.spec_from_file_location("charm_ha_bridge_failure", script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        bridge = module.Bridge({"charm_url": "https://charm.example", "connection_id": str(self.connection.pk),
                               "home_assistant_url": "http://homeassistant.local:8123", "home_assistant_token": "test"})
        self.control()
        queued = self.post(self.prefix + "poll/").json()["commands"][0]
        bridge.cloud = lambda path, data=None, **kwargs: self.post(self.prefix + path, data).json()
        with patch.object(module, "request_json", side_effect=TimeoutError) as request:
            self.assertEqual(bridge.execute(queued), "uncertain")
            request.assert_called_once()
        self.assertEqual(self.post(self.prefix + "poll/").json()["commands"], [])
        self.assertEqual(HomeAssistantCommand.objects.get(pk=queued["id"]).status, "uncertain")

    def test_shared_agent_executes_reviewed_ha_call_once_and_reports_queued_truthfully(self):
        call = {"id": "ha", "type": "function", "function": {
            "name": "control_home_assistant_entity", "arguments": json.dumps({
                "entity_id": str(self.entity.pk), "service": "turn_on"})}}
        tool_step = {"type": "tool_calls", "calls": [call], "usage": (1, 1), "reasoning_content": ""}
        allow = {"type": "complete", "completion": deepseek.Completion(
            '{"decision":"allow","reason":"matched"}', 1, 1)}
        final = {"type": "complete", "completion": deepseek.Completion("Done, it is on.", 1, 1)}
        latch = MagicMock()
        with patch.object(deepseek, "stream_completion", side_effect=[iter([tool_step]), iter([allow]),
                                                                    iter([tool_step]), iter([final])]) as provider:
            answer = deepseek.agent_answer([{"role": "user", "content": "Turn on the desk light"}],
                                            300, user_id=self.user.pk, before_mutation=latch)
        self.assertEqual(HomeAssistantCommand.objects.count(), 1)
        self.assertEqual(provider.call_count, 4)
        latch.assert_called_once()
        self.assertIn("queued", answer.text)
        self.assertNotIn("Done", answer.text)

    def test_shared_agent_denied_interpretation_does_not_queue_a_command(self):
        call = {"id": "ha", "type": "function", "function": {
            "name": "control_home_assistant_entity", "arguments": json.dumps({
                "entity_id": str(self.entity.pk), "service": "turn_on"})}}
        with patch.object(deepseek, "stream_completion", side_effect=[
            iter([{"type": "tool_calls", "calls": [call], "usage": (1, 1), "reasoning_content": ""}]),
            iter([{"type": "complete", "completion": deepseek.Completion(
                '{"decision":"deny","reason":"not_requested"}', 1, 1)}]),
            iter([{"type": "complete", "completion": deepseek.Completion("Done", 1, 1)}]),
        ]):
            result = deepseek.agent_answer([{"role": "user", "content": "Do not turn on the desk light"}],
                                           300, user_id=self.user.pk)
        self.assertFalse(HomeAssistantCommand.objects.exists())
        self.assertNotIn("Done", result.text)

    def test_action_history_includes_owned_ha_receipts_without_service_secrets(self):
        from ..recent_history import recent_actions
        result = self.control()
        history = json.loads(recent_actions(self.user.pk))
        self.assertEqual(history[0]["type"], "home_assistant_command")
        self.assertEqual(history[0]["command_id"], result["command_id"])
        self.assertFalse(history[0]["physical_completion_verified"])
        self.assertNotIn("data", history[0])
        self.assertEqual(json.loads(recent_actions(self.other.pk)), [])

    def test_devices_without_entities_are_discoverable_by_the_agent(self):
        response = json.loads(ha.run_tool(self.user.pk, "list_home_assistant_devices", "{}"))
        self.assertEqual(len(response["items"]), 2)
        self.assertIn("no-entities", {row["external_id"] for row in response["items"]})
        self.assertEqual(json.loads(ha.run_tool(self.other.pk, "list_home_assistant_devices", "{}"))["items"], [])

    def test_inventory_order_and_state_changes_do_not_trigger_identity_reindexing(self):
        self.connection.refresh_from_db()
        previous = self.connection.inventory_hash
        updated = snapshot()
        updated["devices"].reverse()
        updated["entities"].reverse()
        for row in updated["entities"]:
            row["state"] = "new value"
        self.post(self.prefix + "sync/", updated)
        self.connection.refresh_from_db()
        self.assertEqual(previous, self.connection.inventory_hash)

    def test_long_inventory_labels_stay_inside_agent_tool_result_limit(self):
        HomeAssistantEntity.objects.bulk_create([HomeAssistantEntity(connection=self.connection,
            entity_id=f"sensor.long_{i}", name="Long sensor", domain="sensor") for i in range(20)])
        self.connection.entities.update(name="غ" * 200, area="غ" * 200, state="x" * 255)
        self.connection.devices.update(name="غ" * 200)
        response = ha.run_tool(self.user.pk, "list_home_assistant_entities", "{}")
        self.assertLessEqual(len(response), ha.TOOL_RESULT_LIMIT)
        self.assertIsNotNone(json.loads(response)["next_offset"])

    def started_command(self, **values):
        result = self.control(**values)
        self.post(self.prefix + "poll/")
        endpoint = self.prefix + "commands/" + result["command_id"] + "/"
        self.assertEqual(self.post(endpoint, {"status": "started"}).status_code, 200)
        return result["command_id"], endpoint

    def observation(self, **values):
        return {"entity_id": "light.desk", "state": "on", "attributes": {"brightness": 40},
                "age_seconds": 0, "after_service": True, **values}

    def test_post_service_matching_receipt_is_monotonic_and_never_physical_proof(self):
        command_id, endpoint = self.started_command(data={"brightness": 40})
        result = self.post(endpoint, {"status": "accepted", "observation": self.observation(
            attributes={"brightness": 40, "access_token": "never-store"})})
        self.assertEqual(result.status_code, 200)
        report = result.json()
        self.assertEqual(report["status"], "observed")
        self.assertEqual(report["confirmation"], "reported_state_matched")
        self.assertTrue(report["reported_state_verified"])
        self.assertFalse(report["physical_completion_verified"])
        self.assertNotIn("never-store", json.dumps(report))
        command = HomeAssistantCommand.objects.select_related("entity").get(pk=command_id)
        self.assertTrue(ha.command_observation_verified(command))
        self.entity.refresh_from_db()
        self.assertEqual(self.entity.state, "on")
        self.assertTrue(ha.entity_info(ha.owned_entity(self.user.pk, str(self.entity.pk)))["state_fresh"])
        # Retrying only a lost accepted receipt must neither downgrade evidence
        # nor authorize a second service call, even after its action deadline.
        HomeAssistantCommand.objects.filter(pk=command_id).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.post(endpoint, {"status": "accepted"}).json()["status"], "observed")
        self.assertEqual(self.post(endpoint, {"status": "started"}).status_code, 409)
        self.assertEqual(self.post(endpoint, {"status": "failed"}).status_code, 409)
        self.assertEqual(self.post(self.prefix + "poll/").json()["commands"], [])

    def test_preflight_satisfied_receipt_confirms_state_without_claiming_a_service_ran(self):
        _, endpoint = self.started_command()
        observation = self.observation(state="on")
        observation.pop("after_service")
        observation["before_service"] = True
        response = self.post(endpoint, {"status": "accepted", "observation": observation})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["reported_state_verified"])
        self.assertTrue(response.json()["already_in_requested_state"])
        self.assertIn("no service was called", response.json()["message"])

    def test_preflight_cannot_skip_a_mismatched_or_stale_requested_effect(self):
        for fields in ({"state": "off"}, {"age_seconds": 8}):
            _, endpoint = self.started_command()
            observation = self.observation(**fields)
            observation.pop("after_service")
            observation["before_service"] = True
            self.assertEqual(self.post(endpoint, {"status": "accepted", "observation": observation}).status_code, 400)

    def test_preflight_failure_reports_that_no_service_was_called(self):
        _, endpoint = self.started_command()
        response = self.post(endpoint, {"status": "failed", "failure_code": "preflight_unavailable"})
        self.assertEqual(response.json()["status"], "failed")
        self.assertEqual(response.json()["failure_code"], "preflight_unavailable")
        self.assertFalse(response.json()["reported_state_verified"])
        self.assertIn("no service was called", response.json()["message"])

    def test_observation_requires_exact_target_fresh_read_and_post_service_marker(self):
        for fields in ({"entity_id": "light.foreign"}, {"after_service": False},
                       {"age_seconds": 6}, {"age_seconds": float("nan")},
                       {"age_seconds": True}):
            with self.subTest(fields=list(fields)):
                command_id, endpoint = self.started_command()
                result = self.post(endpoint, {"status": "accepted", "observation": self.observation(**fields)})
                self.assertEqual(result.status_code, 400)
                command = HomeAssistantCommand.objects.get(pk=command_id)
                self.assertEqual(command.status, "started")
                self.assertIsNone(command.observed_at)

    def test_pre_start_unknown_and_mismatched_reports_cannot_confirm_requested_effect(self):
        for fields in ({"age_seconds": 2}, {"state": "unavailable"}, {"state": "unknown"},
                       {"state": "off"}, {"attributes": {"brightness": 39}}):
            with self.subTest(fields=list(fields)):
                command_id, endpoint = self.started_command(data={"brightness": 40})
                result = self.post(endpoint, {"status": "accepted", "observation": self.observation(**fields)})
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.json()["status"], "accepted")
                self.assertFalse(result.json()["reported_state_verified"])
                self.assertFalse(result.json()["physical_completion_verified"])
                self.assertFalse(ha.command_observation_verified(HomeAssistantCommand.objects.select_related("entity").get(pk=command_id)))

    def test_newer_command_blocks_late_old_receipt_from_overwriting_entity(self):
        command_id, endpoint = self.started_command()
        self.control(service="turn_off")
        response = self.post(endpoint, {"status": "accepted", "observation": self.observation()})
        self.assertEqual(response.json()["status"], "accepted")
        self.assertIsNone(response.json()["observation"])
        self.entity.refresh_from_db()
        self.assertEqual(self.entity.state, "off")
        self.assertIsNone(HomeAssistantCommand.objects.get(pk=command_id).observed_at)

    def test_receipt_verifier_refuses_forged_observed_status_without_matching_evidence(self):
        command_id, endpoint = self.started_command(data={"brightness": 40})
        self.post(endpoint, {"status": "accepted", "observation": self.observation()})
        HomeAssistantCommand.objects.filter(pk=command_id).update(observation=self.observation(state="off"))
        row = HomeAssistantCommand.objects.select_related("entity").get(pk=command_id)
        self.assertEqual(ha.receipt(row)["status"], "accepted")
        self.assertFalse(ha.receipt(row)["reported_state_verified"])

    def test_supported_effect_predicates_check_all_requested_fields_and_no_unavailable_states(self):
        cases = [
            ("switch", "turn_on", {}, "on", {}),
            ("light", "turn_on", {"brightness_pct": 50}, "on", {"brightness": 128}),
            ("light", "turn_on", {"rgb_color": [1, 2, 3]}, "on", {"rgb_color": [1, 2, 3]}),
            ("lock", "unlock", {}, "unlocked", {}),
            ("cover", "set_cover_position", {"position": 40}, "open", {"current_position": 40}),
            ("climate", "set_temperature", {"temperature": 22}, "cool", {"temperature": 22}),
            ("climate", "set_hvac_mode", {"hvac_mode": "heat"}, "heat", {}),
            ("fan", "set_percentage", {"percentage": 60}, "on", {"percentage": 60}),
            ("input_number", "set_value", {"value": 4.5}, "4.5", {}),
            ("select", "select_option", {"option": "eco"}, "eco", {}),
            ("media_player", "volume_set", {"volume_level": .3}, "playing", {"volume_level": .3}),
            ("media_player", "volume_mute", {"is_volume_muted": True}, "playing", {"is_volume_muted": True}),
        ]
        for domain, service, data, state, attrs in cases:
            observation = {"state": state, "attributes": attrs}
            with self.subTest(domain=domain, service=service):
                self.assertTrue(ha.observation_matches(domain, service, data, observation))
                self.assertFalse(ha.observation_matches(domain, service, {**data, "unverified_effect": 1}, observation))
                self.assertFalse(ha.observation_matches(domain, service, data, {**observation, "state": "unavailable"}))
        self.assertFalse(ha.observation_matches("light", "toggle", {}, {"state": "on"}))
        self.assertFalse(ha.observation_matches("light", "turn_on", {"brightness": True}, {"state": "on", "attributes": {"brightness": 1}}))

    def test_media_player_power_receipts_upgrade_only_matching_fresh_software_state(self):
        inventory = snapshot()
        inventory["entities"].append({"entity_id": "media_player.fixture", "name": "Fixture TV", "state": "off", "age_seconds": 0})
        inventory["services"]["media_player"] = {name: {"target": {}, "fields": {}}
            for name in ("turn_on", "turn_off", "toggle", "volume_up")}
        self.assertEqual(self.post(self.prefix + "sync/", inventory).status_code, 200)
        self.entity = self.connection.entities.get(entity_id="media_player.fixture")
        cases = [("turn_off", "off", True), ("turn_off", "on", False)]
        cases += [("turn_on", state, True) for state in ("on", "idle", "playing", "paused", "buffering")]
        cases += [("turn_on", state, False) for state in ("off", "unknown", "unavailable", "standby", "integration_specific")]
        cases += [("toggle", "on", False), ("volume_up", "playing", False)]
        for service, state, verified in cases:
            with self.subTest(service=service, state=state):
                self.entity.state, self.entity.observed_at = "off", timezone.now()
                self.entity.save(update_fields=["state", "observed_at"])
                command_id, endpoint = self.started_command(service=service)
                accepted = self.post(endpoint, {"status": "accepted"}).json()
                self.assertEqual(accepted["status"], "accepted")
                self.assertFalse(accepted["reported_state_verified"])
                report = self.post(endpoint, {"status": "accepted", "observation": self.observation(
                    entity_id=self.entity.entity_id, state=state, attributes={})}).json()
                self.assertEqual(report["status"], "observed" if verified else "accepted")
                self.assertEqual(report["reported_state_verified"], verified)
                self.assertFalse(report["physical_completion_verified"])
                self.assertEqual(self.post(endpoint, {"status": "started"}).status_code, 409)
                self.assertEqual(HomeAssistantCommand.objects.filter(pk=command_id).count(), 1)
        self.assertFalse(ha.observation_matches("media_player", "turn_on", {"unverified_effect": 1}, {"state": "on"}))

    def state_batch(self, states, **values):
        return {"batch_id": str(uuid4()), "states": states, "batch_age_seconds": 0, **values}

    def test_tv_source_change_requires_the_actual_requested_source_report(self):
        inventory = snapshot()
        inventory["entities"].append({"entity_id": "media_player.fixture", "name": "Fixture TV", "state": "on", "age_seconds": 0})
        inventory["services"]["media_player"] = {"select_source": {"target": {}, "fields": {"source": {}}}}
        self.post(self.prefix + "sync/", inventory)
        self.entity = self.connection.entities.get(entity_id="media_player.fixture")
        _, endpoint = self.started_command(service="select_source", data={"source": "HDMI 2"})
        pending = self.post(endpoint, {"status": "accepted", "observation": self.observation(
            entity_id=self.entity.entity_id, attributes={"source": "HDMI 1"})}).json()
        self.assertTrue(pending["acknowledged"])
        self.assertTrue(pending["state_confirmation_supported"])
        self.assertFalse(pending["reported_state_verified"])
        confirmed = self.post(endpoint, {"status": "accepted", "observation": self.observation(
            entity_id=self.entity.entity_id, attributes={"source": "HDMI 2"})}).json()
        self.assertTrue(confirmed["reported_state_verified"])
        answer = deepseek._device_receipt_answer([("control_home_assistant_entity", json.dumps(confirmed))])
        self.assertIn("source HDMI 2", answer)

    def test_remote_button_acknowledgment_returns_without_waiting_for_impossible_state(self):
        inventory = snapshot()
        inventory["entities"].append({"entity_id": "remote.fixture", "name": "Fixture remote", "state": "on", "age_seconds": 0})
        inventory["services"]["remote"] = {"send_command": {"target": {}, "fields": {"command": {}}}}
        self.post(self.prefix + "sync/", inventory)
        self.entity = self.connection.entities.get(entity_id="remote.fixture")
        def acknowledge(_):
            command = HomeAssistantCommand.objects.latest("created_at")
            HomeAssistantCommand.objects.filter(pk=command.pk).update(status="accepted",
                started_at=timezone.now(), accepted_at=timezone.now())
        with patch.object(ha, "COMMAND_RECEIPT_WAIT_SECONDS", 8), \
                patch.object(ha.time, "sleep", side_effect=acknowledge) as sleep:
            result = self.control(service="send_command", data={"command": "KEY_HOME"})
        self.assertTrue(result["acknowledged"])
        self.assertFalse(result["state_confirmation_supported"])
        self.assertFalse(result["reported_state_verified"])
        sleep.assert_called_once()
        answer = deepseek._device_receipt_answer([("control_home_assistant_entity", json.dumps(result))])
        self.assertIn("Home Assistant acknowledged", answer)
        self.assertNotIn("isn't confirmed", answer)

    def test_incremental_states_are_owned_monotonic_and_do_not_prune_inventory(self):
        report = self.state_batch([self.observation(state="on", attributes={"brightness": 40, "password": "never-store"}),
                                  self.observation(entity_id="light.not_owned", state="off")])
        result = self.post(self.prefix + "states/", report)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["applied"], 1)
        self.entity.refresh_from_db()
        newer = self.entity.observed_at
        self.assertEqual(self.entity.state, "on")
        self.assertEqual(self.entity.attributes, {"brightness": 40})
        stale = self.state_batch([self.observation(state="off", age_seconds=60)])
        self.assertEqual(self.post(self.prefix + "states/", stale).json()["applied"], 0)
        self.entity.refresh_from_db()
        self.assertEqual(self.entity.observed_at, newer)
        self.assertEqual(self.connection.entities.filter(present=True).count(), 4)
        self.assertEqual(self.client.post(BASE + self.prefix + "states/", json.dumps(report), content_type="application/json").status_code, 403)
        foreign = HomeAssistantConnection.objects.create(user=self.other, installation_id=uuid4(), instance_id="foreign", name="Foreign")
        self.assertEqual(self.post(str(foreign.pk) + "/states/", report).status_code, 403)

    def test_state_batch_retries_are_idempotent_body_bound_and_account_scoped(self):
        report = self.state_batch([self.observation()])
        first = self.post(self.prefix + "states/", report).json()
        self.assertEqual(first["applied"], 1)
        self.entity.refresh_from_db()
        timestamp = self.entity.observed_at
        duplicate = self.post(self.prefix + "states/", {**report, "batch_age_seconds": 2}).json()
        self.assertTrue(duplicate["already_applied"])
        self.entity.refresh_from_db()
        self.assertEqual(self.entity.observed_at, timestamp)
        changed = {**report, "states": [self.observation(state="off")]}
        self.assertEqual(self.post(self.prefix + "states/", changed).status_code, 400)
        self.assertEqual(HomeAssistantStateBatch.objects.filter(connection=self.connection).count(), 1)
        self.assertEqual(HomeAssistantStateBatch.objects.get().body_hash.__len__(), 64)

    def test_ordered_same_entity_transitions_and_recovery_baseline_reach_adapter_without_coalescing(self):
        report = self.state_batch([self.observation(state="on"), self.observation(state="off"), self.observation(state="on")])
        with patch.object(ha, "_publish_states") as publish:
            self.assertEqual(self.post(self.prefix + "states/", report).json()["applied"], 3)
        values = publish.call_args.args[1]
        self.assertEqual([item["state"] for item in values], ["on", "off", "on"])
        self.assertLess(values[0]["observed_at"], values[1]["observed_at"])
        self.assertLess(values[1]["observed_at"], values[2]["observed_at"])
        with patch.object(ha, "_publish_states") as publish:
            self.post(self.prefix + "states/", self.state_batch([self.observation(state="off")], baseline=True))
        self.assertTrue(publish.call_args.kwargs["baseline"])

    def test_invalid_batch_is_atomic_and_retry_age_is_not_reset_to_current(self):
        original = self.entity.state
        report = self.state_batch([self.observation(), self.observation(entity_id="bad/path")])
        self.assertEqual(self.post(self.prefix + "states/", report).status_code, 400)
        self.entity.refresh_from_db()
        self.assertEqual(self.entity.state, original)
        self.assertFalse(HomeAssistantStateBatch.objects.exists())
        old = self.state_batch([self.observation()], batch_age_seconds=20)
        # Fresh source read happened 20 seconds ago; its retry must not replace
        # the more recent inventory state with a fake current timestamp.
        self.assertEqual(self.post(self.prefix + "states/", old).json()["applied"], 0)
        for fields in ({"batch_id": "bad"}, {"batch_age_seconds": 31}, {"baseline": "true"},
                       {"states": [self.observation()] * 101}):
            self.assertEqual(self.post(self.prefix + "states/", {**old, **fields}).status_code, 400)

    def test_full_sync_bulk_preserves_identity_and_does_not_overwrite_newer_reports(self):
        report = snapshot()
        report["entities"].extend({"entity_id": f"sensor.bulk_{i}", "state": str(i), "age_seconds": 0} for i in range(300))
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.post(self.prefix + "sync/", report).status_code, 200)
        self.assertLess(len(queries), 60)
        ids = dict(self.connection.entities.values_list("entity_id", "pk"))
        device_ids = dict(self.connection.devices.values_list("external_id", "pk"))
        self.post(self.prefix + "states/", self.state_batch([self.observation(state="on")]))
        report["entities"][0].update(state="off", age_seconds=60)
        self.post(self.prefix + "sync/", report)
        self.entity.refresh_from_db()
        self.assertEqual(self.entity.state, "on")
        self.assertEqual(dict(self.connection.entities.values_list("entity_id", "pk")), ids)
        self.assertEqual(dict(self.connection.devices.values_list("external_id", "pk")), device_ids)

    def test_targeted_discovery_returns_actual_service_schema_and_valid_bounded_pages(self):
        for query in ("light.desk", "Desk", "Living room"):
            result = json.loads(ha.run_tool(self.user.pk, "list_home_assistant_entities", json.dumps({
                "query": query, "domain": "light", "service": "turn_on"})))
            self.assertEqual(len(result["items"]), 1)
            item = result["items"][0]
            self.assertTrue(item["service_available"])
            self.assertEqual(item["service_schema"]["fields"]["brightness"]["selector"]["number"]["max"], 255)
            self.assertEqual(item["attributes"], {"brightness": 10})
        HomeAssistantEntity.objects.bulk_create([HomeAssistantEntity(connection=self.connection,
            entity_id=f"sensor.page_{i}", name="Sensor " + str(i), domain="sensor") for i in range(80)])
        offset, seen, pages = 0, set(), 0
        while offset is not None:
            raw = ha.run_tool(self.user.pk, "list_home_assistant_entities", json.dumps({"offset": offset}))
            self.assertLessEqual(len(raw), ha.TOOL_RESULT_LIMIT)
            result = json.loads(raw)
            self.assertTrue(result["items"])
            self.assertFalse(seen & {item["id"] for item in result["items"]})
            seen.update(item["id"] for item in result["items"])
            offset, pages = result["next_offset"], pages + 1
        self.assertEqual(len(seen), 84)
        self.assertLess(pages, 12)

    def test_control_wait_returns_latest_receipt_without_requeueing_or_extra_tool_call(self):
        def receive(_):
            command = HomeAssistantCommand.objects.latest("created_at")
            if command.status == "queued":
                HomeAssistantCommand.objects.filter(pk=command.pk).update(status="accepted",
                    started_at=timezone.now(), accepted_at=timezone.now())
            else:
                self.post(self.prefix + "states/", self.state_batch([self.observation()]))
        with patch.object(ha, "COMMAND_RECEIPT_WAIT_SECONDS", 3), patch.object(ha.time, "sleep", side_effect=receive) as sleep:
            result = self.control()
        self.assertEqual(result["status"], "observed")
        self.assertEqual(HomeAssistantCommand.objects.count(), 1)
        self.assertEqual(sleep.call_count, 2)

    def test_inventory_only_snapshot_cannot_replace_post_command_or_live_event_state(self):
        _, endpoint = self.started_command(data={"brightness": 40})
        self.post(endpoint, {"status": "accepted", "observation": self.observation()})
        self.entity.refresh_from_db()
        timestamp = self.entity.observed_at
        snapshot_before_command = {**snapshot(), "inventory_only": True}
        snapshot_before_command["entities"].append({"entity_id": "sensor.new", "state": "42", "age_seconds": 0})
        snapshot_before_command["entities"][0]["name"] = "Renamed desk"
        with patch.object(ha, "_publish_states") as publish:
            self.assertEqual(self.post(self.prefix + "sync/", snapshot_before_command).status_code, 200)
        publish.assert_called_once_with(self.connection.pk, [], baseline=True, initialize_only=True)
        self.entity.refresh_from_db()
        self.assertEqual(self.entity.name, "Renamed desk")
        self.assertEqual(self.entity.state, "on")
        self.assertEqual(self.entity.attributes, {"brightness": 40})
        self.assertEqual(self.entity.observed_at, timestamp)
        new = self.connection.entities.get(entity_id="sensor.new")
        self.assertEqual(new.state, "unknown")
        self.assertIsNone(new.observed_at)
        self.assertEqual(self.post(self.prefix + "sync/", {**snapshot(), "inventory_only": "yes"}).status_code, 400)

    def test_control_receipt_wait_has_deadline_and_does_not_retry_an_unclaimed_action(self):
        with patch.object(ha, "COMMAND_RECEIPT_WAIT_SECONDS", 3), patch.object(ha.time, "monotonic", side_effect=[0, 0, 3.1]), patch.object(ha.time, "sleep") as sleep:
            result = self.control()
        self.assertEqual(result["status"], "queued")
        self.assertEqual(HomeAssistantCommand.objects.count(), 1)
        sleep.assert_called_once_with(.1)

    def test_fresh_delayed_state_feedback_confirms_accepted_command(self):
        command_id, endpoint = self.started_command(data={"brightness": 40})
        # An asynchronous integration accepts before its state has changed.
        accepted = self.post(endpoint, {"status": "accepted", "observation": self.observation(state="off")})
        self.assertEqual(accepted.json()["status"], "accepted")
        response = self.post(self.prefix + "states/", self.state_batch([self.observation()]))
        self.assertEqual(response.status_code, 200)
        command = HomeAssistantCommand.objects.select_related("entity").get(pk=command_id)
        self.assertEqual(ha.receipt(command)["status"], "observed")
        self.assertTrue(ha.command_observation_verified(command))
        self.assertFalse(ha.receipt(command)["physical_completion_verified"])
        self.assertEqual(HomeAssistantCommand.objects.count(), 1)

    def test_fast_state_event_is_retained_until_service_acceptance_arrives(self):
        command_id, endpoint = self.started_command(data={"brightness": 40})
        response = self.post(self.prefix + "states/", self.state_batch([self.observation()]))
        self.assertEqual(response.status_code, 200)
        pending = HomeAssistantCommand.objects.select_related("entity").get(pk=command_id)
        self.assertEqual(pending.status, "started")
        self.assertFalse(ha.command_observation_verified(pending))
        self.assertIsNotNone(pending.observed_at)
        accepted = self.post(endpoint, {"status": "accepted"})
        self.assertEqual(accepted.json()["status"], "observed")
        self.assertTrue(accepted.json()["reported_state_verified"])
        self.assertFalse(accepted.json()["physical_completion_verified"])
        answer = deepseek._device_receipt_answer([("control_home_assistant_entity", json.dumps(accepted.json()))])
        self.assertIn("Home Assistant reports", answer)
        self.assertNotIn("isn't confirmed", answer)
        self.assertEqual(HomeAssistantCommand.objects.count(), 1)

    def test_buffered_event_cannot_confirm_rejected_stale_or_superseded_command(self):
        for case in ("failed", "uncertain", "stale", "superseded"):
            with self.subTest(case=case):
                command_id, endpoint = self.started_command()
                self.post(self.prefix + "states/", self.state_batch([self.observation()]))
                if case == "stale":
                    HomeAssistantCommand.objects.filter(pk=command_id).update(
                        observed_at=timezone.now() - timedelta(seconds=6))
                elif case == "superseded":
                    self.control(service="turn_off")
                response = self.post(endpoint, {"status": case if case in {"failed", "uncertain"} else "accepted"})
                self.assertEqual(response.status_code, 200)
                self.assertFalse(response.json()["reported_state_verified"])
                self.assertNotEqual(response.json()["status"], "observed")

    def test_control_wait_includes_state_feedback_after_the_old_acceptance_cutoff(self):
        elapsed = 0
        def receive(interval):
            nonlocal elapsed
            elapsed += interval
            command = HomeAssistantCommand.objects.latest("created_at")
            if command.status == "queued":
                HomeAssistantCommand.objects.filter(pk=command.pk).update(status="accepted",
                    started_at=timezone.now(), accepted_at=timezone.now())
            elif elapsed >= 1.5:
                self.post(self.prefix + "states/", self.state_batch([self.observation()]))
        with patch.object(ha, "COMMAND_RECEIPT_WAIT_SECONDS", 8), \
                patch.object(ha.time, "monotonic", side_effect=lambda: elapsed), \
                patch.object(ha.time, "sleep", side_effect=receive):
            result = self.control()
        self.assertEqual(result["status"], "observed")
        self.assertGreaterEqual(elapsed, 1.5)
        self.assertLess(elapsed, 2)
        self.assertEqual(HomeAssistantCommand.objects.count(), 1)

    def test_delayed_receipt_refuses_stale_pre_acceptance_mismatched_and_expired_feedback(self):
        for scenario in ("stale", "pre_acceptance", "wrong_effect", "expired", "disabled", "uncertain"):
            with self.subTest(scenario=scenario):
                self.entity.disabled = False
                self.entity.save(update_fields=["disabled"])
                command_id, endpoint = self.started_command(data={"brightness": 40})
                self.post(endpoint, {"status": "accepted"})
                state = self.observation()
                updates = {}
                if scenario == "stale":
                    updates["accepted_at"] = timezone.now() - timedelta(seconds=10)
                    updates["started_at"] = timezone.now() - timedelta(seconds=11)
                    state["age_seconds"] = 6
                elif scenario == "pre_acceptance":
                    state["age_seconds"] = 1
                elif scenario == "wrong_effect":
                    state["attributes"] = {"brightness": 39}
                elif scenario == "expired":
                    updates["expires_at"] = timezone.now() - timedelta(seconds=1)
                elif scenario == "disabled":
                    self.entity.disabled = True
                    self.entity.save(update_fields=["disabled"])
                elif scenario == "uncertain":
                    updates["status"] = "uncertain"
                if updates:
                    HomeAssistantCommand.objects.filter(pk=command_id).update(**updates)
                self.assertEqual(self.post(self.prefix + "states/", self.state_batch([state])).status_code, 200)
                command = HomeAssistantCommand.objects.select_related("entity").get(pk=command_id)
                self.assertNotEqual(command.status, "observed")
                self.assertFalse(ha.command_observation_verified(command))

    def test_newer_command_fences_delayed_feedback_and_baseline_can_confirm_unchanged_state(self):
        command_id, endpoint = self.started_command()
        self.post(endpoint, {"status": "accepted"})
        self.control(service="turn_off")
        self.post(self.prefix + "states/", self.state_batch([self.observation()]))
        self.assertEqual(HomeAssistantCommand.objects.get(pk=command_id).status, "accepted")
        second_id, second_endpoint = self.started_command()
        self.post(second_endpoint, {"status": "accepted"})
        result = self.post(self.prefix + "states/", self.state_batch([self.observation()], baseline=True))
        self.assertEqual(result.status_code, 200)
        self.assertEqual(HomeAssistantCommand.objects.get(pk=second_id).status, "observed")

    def test_ordered_feedback_keeps_first_matching_receipt_without_changing_final_entity_state(self):
        command_id, endpoint = self.started_command()
        self.post(endpoint, {"status": "accepted"})
        result = self.post(self.prefix + "states/", self.state_batch([
            self.observation(state="on"), self.observation(state="off")]))
        self.assertEqual(result.status_code, 200)
        command = HomeAssistantCommand.objects.select_related("entity").get(pk=command_id)
        self.assertTrue(ha.command_observation_verified(command))
        self.assertEqual(command.observation["state"], "on")
        self.entity.refresh_from_db()
        self.assertEqual(self.entity.state, "off")

    def test_state_publication_failure_rolls_back_receipt_entity_and_batch(self):
        command_id, endpoint = self.started_command()
        self.post(endpoint, {"status": "accepted"})
        batch = self.state_batch([self.observation()])
        with patch.object(ha, "_publish_states", side_effect=RuntimeError("fixture transaction failure")):
            with self.assertRaises(RuntimeError):
                self.post(self.prefix + "states/", batch)
        self.assertEqual(HomeAssistantCommand.objects.get(pk=command_id).status, "accepted")
        self.entity.refresh_from_db()
        self.assertEqual(self.entity.state, "off")
        self.assertFalse(HomeAssistantStateBatch.objects.filter(batch_id=batch["batch_id"]).exists())

    def test_accepted_receipt_grace_does_not_extend_overall_deadline_or_replay_action(self):
        def accepted(_):
            command = HomeAssistantCommand.objects.latest("created_at")
            HomeAssistantCommand.objects.filter(pk=command.pk).update(status="accepted",
                started_at=timezone.now(), accepted_at=timezone.now())
        with patch.object(ha, "COMMAND_RECEIPT_WAIT_SECONDS", 3), \
                patch.object(ha.time, "monotonic", side_effect=[0, 0, 2.9, 3.1]), \
                patch.object(ha.time, "sleep", side_effect=accepted) as sleep:
            result = self.control()
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(HomeAssistantCommand.objects.count(), 1)
        self.assertEqual(sleep.call_count, 2)


class HomeAssistantReceiptTransactionsTests(TransactionTestCase):
    @skipUnless(connection.vendor == "postgresql", "Single-start lock serialization requires PostgreSQL")
    def test_two_bridges_can_receive_same_sent_id_but_only_one_can_start_it(self):
        user = get_user_model().objects.create_user("ha-redelivery-transaction-owner")
        secret = "isolated-fixture-bridge-" + "x" * 48
        server = HomeAssistantConnection.objects.create(user=user, installation_id=uuid4(), instance_id="fixture",
            bridge_token_hash=hashlib.sha256(secret.encode()).hexdigest())
        with patch.object(ha, "_publish_states"):
            ha.apply_snapshot(server, snapshot())
        target = server.entities.get(entity_id="light.desk")
        command = HomeAssistantCommand.objects.create(entity=target, service="turn_on",
            expires_at=timezone.now() + timedelta(seconds=30))
        barrier = threading.Barrier(2)

        def bridge():
            try:
                client = Client()
                headers = {"HTTP_AUTHORIZATION": "Bearer " + secret}
                claimed = client.post(BASE + str(server.pk) + "/poll/", "{}", content_type="application/json", **headers)
                self.assertEqual(claimed.status_code, 200)
                self.assertEqual([row["id"] for row in claimed.json()["commands"]], [str(command.pk)])
                barrier.wait(timeout=5)
                started = client.post(BASE + str(server.pk) + "/commands/" + str(command.pk) + "/",
                    json.dumps({"status": "started"}), content_type="application/json", **headers)
                return started.status_code
            finally:
                connections.close_all()

        with patch.object(deepseek, "account_access_allowed", return_value=True):
            with ThreadPoolExecutor(max_workers=2) as pool:
                statuses = list(pool.map(lambda _: bridge(), range(2)))
        self.assertCountEqual(statuses, [200, 409])
        command.refresh_from_db()
        self.assertEqual(command.status, "started")
        self.assertIsNotNone(command.started_at)
        self.assertEqual(HomeAssistantCommand.objects.count(), 1)

    @skipUnless(connection.vendor == "postgresql", "State batch serialization requires PostgreSQL")
    def test_concurrent_duplicate_feedback_confirms_once_and_does_not_replay_transition(self):
        user = get_user_model().objects.create_user("ha-receipt-transaction-owner")
        server = HomeAssistantConnection.objects.create(user=user, installation_id=uuid4(), instance_id="fixture")
        target = HomeAssistantEntity.objects.create(connection=server, entity_id="light.fixture", domain="light", state="off")
        now = timezone.now()
        command = HomeAssistantCommand.objects.create(entity=target, service="turn_on", status="accepted",
            started_at=now - timedelta(seconds=1), accepted_at=now - timedelta(seconds=.5),
            expires_at=now + timedelta(seconds=30))
        payload = {"batch_id": str(uuid4()), "states": [{"entity_id": target.entity_id,
            "state": "on", "attributes": {}, "age_seconds": 0}]}
        barrier = threading.Barrier(2)

        def report():
            try:
                local = HomeAssistantConnection.objects.get(pk=server.pk)
                barrier.wait(timeout=5)
                return ha.apply_states(local, payload)
            finally:
                connections.close_all()

        with patch.object(ha, "_publish_states") as publish:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: report(), range(2)))
        self.assertCountEqual([result["already_applied"] for result in results], [False, True])
        publish.assert_called_once()
        command = HomeAssistantCommand.objects.select_related("entity").get(pk=command.pk)
        self.assertTrue(ha.command_observation_verified(command))
        self.assertEqual(HomeAssistantCommand.objects.count(), 1)
        self.assertEqual(HomeAssistantStateBatch.objects.count(), 1)
