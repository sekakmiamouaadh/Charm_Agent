"""Matter bridge contract: isolation, real reports, and command acknowledgement."""
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
import json
import hashlib
import time
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import close_old_connections
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from .. import home_tools
from ..models import DeviceCommand, HomeDevice
from apps.accounts.models import MatterController, MobileSession


BASE = "/design-preview/charm/devices/"


class DeviceBridgeTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("light-owner", email="light@example.com")
        self.other = get_user_model().objects.create_user("other-owner", email="other@example.com")
        self.install = uuid4()
        self.client.force_login(self.user)
        self.controller_token = "test-controller-token-" + "x" * 48
        MobileSession.objects.create(
            user=self.user, token_hash=hashlib.sha256(b"test-device-refresh").hexdigest(),
            auth_hash=self.user.get_session_auth_hash(),
            session_key=self.client.session.session_key,
            matter_installation_id=self.install,
            last_used_at=timezone.now(), expires_at=timezone.now() + timedelta(days=90),
        )
        MatterController.objects.create(
            user=self.user, installation_id=self.install,
            token_hash=hashlib.sha256(self.controller_token.encode()).hexdigest(),
        )
        access = patch("apps.charm.views.has_charm_access", return_value=True)
        access.start()
        self.addCleanup(access.stop)

    def post(self, path, payload):
        return self.client.post(path, json.dumps(payload), content_type="application/json",
                                HTTP_X_CHARM_MATTER_TOKEN=self.controller_token)

    def sync(self, power=True):
        return self.post(BASE + "sync/", {"installation_id": str(self.install), "lights": [{
            "node_id": "12345", "name": "Desk light", "endpoint": 1,
            "is_on": power, "brightness": 70 if power is not None else None,
            "report_age_seconds": 0 if power is not None else None,
            "brightness_report_age_seconds": 0 if power is not None else None,
            "observation_source": "matter",
        }]})

    def test_manual_switch_report_updates_account_state(self):
        self.assertEqual(self.sync(True).status_code, 200)
        self.assertIn('"power": "on"', home_tools.list_lights(self.user.pk))
        self.assertEqual(self.sync(False).status_code, 200)
        self.assertIn('"power": "off"', home_tools.list_lights(self.user.pk))
        self.assertEqual(home_tools.list_lights(self.other.pk), "[]")
        self.assertEqual(HomeDevice.objects.count(), 1)

    def test_web_session_or_wrong_controller_secret_cannot_forge_matter_state(self):
        body = {"installation_id": str(self.install), "lights": [{
            "node_id": "12345", "name": "Desk light", "endpoint": 1,
            "is_on": True, "report_age_seconds": 0, "observation_source": "matter",
        }]}
        self.assertEqual(self.client.post(BASE + "sync/", json.dumps(body),
                                          content_type="application/json").status_code, 403)
        self.assertEqual(self.client.post(BASE + "sync/", json.dumps(body),
                                          content_type="application/json",
                                          HTTP_X_CHARM_MATTER_TOKEN="wrong" * 12).status_code, 403)
        self.assertFalse(HomeDevice.objects.exists())
        other_session = self.client_class()
        other_session.force_login(self.user)
        self.assertEqual(other_session.post(BASE + "sync/", json.dumps(body),
                                            content_type="application/json",
                                            HTTP_X_CHARM_MATTER_TOKEN=self.controller_token).status_code, 403)
        self.assertEqual(self.sync(True).status_code, 200)

    def test_account_device_row_limit_rejects_new_endpoint_without_partial_write(self):
        HomeDevice.objects.bulk_create([
            HomeDevice(user=self.user, installation_id=self.install, node_id=str(n + 1),
                       name=f"Light {n}", endpoint=1) for n in range(200)
        ])
        response = self.post(BASE + "sync/", {"installation_id": str(self.install),
                                              "lights": [{"node_id": "201", "name": "New",
                                                          "endpoint": 1, "is_on": False,
                                                          "report_age_seconds": 0,
                                                          "observation_source": "matter"}]})
        self.assertEqual(response.status_code, 429)
        self.assertEqual(HomeDevice.objects.count(), 200)


    def test_command_requires_owning_installation_and_ack(self):
        self.sync(False)
        light = HomeDevice.objects.get(user=self.user)
        command = DeviceCommand.objects.create(device=light, action="power", value=1,
                                                expires_at=timezone.now() + timedelta(seconds=20))
        response = self.sync(False)
        self.assertEqual(response.json()["commands"][0]["id"], str(command.pk))
        command.refresh_from_db()
        self.assertEqual(command.status, "claimed")
        wrong = self.post(BASE + f"commands/{command.pk}/result/", {
            "installation_id": str(uuid4()), "succeeded": True, "confirmed": True,
            "report_age_seconds": 0,
            "is_on": True, "brightness": 70})
        self.assertEqual(wrong.status_code, 403)
        self.assertEqual(self.post(BASE + f"commands/{command.pk}/result/", {
            "installation_id": str(self.install), "succeeded": True, "confirmed": True,
            "report_age_seconds": 0,
        }).status_code, 400)
        self.assertEqual(self.post(BASE + f"commands/{command.pk}/result/", {
            "installation_id": str(self.install), "succeeded": True, "confirmed": True,
            "report_age_seconds": 0,
            "is_on": False, "brightness": 70,
        }).status_code, 400)
        self.assertEqual(self.post(BASE + f"commands/{command.pk}/result/", {
            "installation_id": str(self.install), "succeeded": True, "confirmed": True,
            "report_age_seconds": 0,
            "is_on": True, "brightness": 70}).json()["status"], "succeeded")
        self.assertEqual(self.sync(True).json()["commands"], [])
        self.assertIn('"power": "on"', home_tools.list_lights(self.user.pk))

    def test_uppercase_command_id_from_iphone_is_accepted(self):
        self.sync(False)
        light = HomeDevice.objects.get(user=self.user)
        command = DeviceCommand.objects.create(
            device=light, action="power", value=1,
            expires_at=timezone.now() + timedelta(seconds=20))
        self.sync(False)
        result = self.post(BASE + f"commands/{str(command.pk).upper()}/result/", {
            "installation_id": str(self.install), "succeeded": True, "confirmed": False,
        })
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["status"], "accepted")
        confirmed = self.post(BASE + f"commands/{str(command.pk).upper()}/result/", {
            "installation_id": str(self.install), "succeeded": True, "confirmed": True,
            "report_age_seconds": 0, "is_on": True,
        })
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(confirmed.json()["status"], "succeeded")
        self.assertEqual(self.post(BASE + "commands/not-a-uuid/result/", {
            "installation_id": str(self.install), "succeeded": True,
        }).status_code, 404)

    def test_off_command_updates_the_reported_state(self):
        self.sync(True)
        light = HomeDevice.objects.get(user=self.user)
        command = DeviceCommand.objects.create(
            device=light, action="power", value=0,
            expires_at=timezone.now() + timedelta(seconds=60))
        claimed = self.sync(True).json()["commands"]
        self.assertEqual(claimed[0]["value"], 0)
        result = self.post(BASE + f"commands/{command.pk}/result/", {
            "installation_id": str(self.install), "succeeded": True, "confirmed": True,
            "report_age_seconds": 0,
            "is_on": False, "brightness": None,
        })
        self.assertEqual(result.json()["status"], "succeeded")
        light.refresh_from_db()
        self.assertFalse(light.is_on)

    def test_only_a_report_after_acceptance_completes_the_command(self):
        self.sync(True)
        light = HomeDevice.objects.get(user=self.user)
        command = DeviceCommand.objects.create(
            device=light, action="power", value=0,
            expires_at=timezone.now() + timedelta(seconds=60))
        self.assertEqual(self.sync(True).json()["commands"][0]["id"], str(command.pk))
        command.refresh_from_db()
        self.assertEqual(command.status, DeviceCommand.Status.CLAIMED)
        # A cached report from before the command cannot confirm it.
        old = self.post(BASE + "sync/", {"installation_id": str(self.install), "lights": [{
            "node_id": "12345", "name": "Desk light", "endpoint": 1,
            "is_on": False, "brightness": None, "report_age_seconds": 40,
            "brightness_report_age_seconds": None, "observation_source": "matter",
        }]})
        self.assertEqual(old.json()["commands"][0]["id"], str(command.pk))
        command.refresh_from_db()
        self.assertEqual(command.status, DeviceCommand.Status.CLAIMED)
        # A matching state alone could have been observed before the command
        # ran. It must not close a claimed command.
        self.assertEqual(self.sync(False).json()["commands"][0]["id"], str(command.pk))
        command.refresh_from_db()
        self.assertEqual(command.status, DeviceCommand.Status.CLAIMED)
        accepted = self.post(BASE + f"commands/{command.pk}/result/", {
            "installation_id": str(self.install), "succeeded": True,
            "confirmed": False, "command_age_seconds": 0.001,
        })
        self.assertEqual(accepted.json()["status"], "accepted")
        # A later, source-marked Matter observation confirms the result.
        self.assertEqual(self.sync(False).json()["commands"], [])
        command.refresh_from_db()
        self.assertEqual(command.status, DeviceCommand.Status.SUCCEEDED)
        self.assertEqual(json.loads(home_tools.list_lights(self.user.pk))[0]["power"], "off")

    def test_old_report_does_not_replace_newer_server_state(self):
        self.sync(True)
        light = HomeDevice.objects.get(user=self.user)
        command = DeviceCommand.objects.create(
            device=light, action="power", value=0,
            expires_at=timezone.now() + timedelta(seconds=60))
        self.sync(True)
        self.post(BASE + f"commands/{command.pk}/result/", {
            "installation_id": str(self.install), "succeeded": True, "confirmed": True,
            "report_age_seconds": 0,
            "is_on": False, "brightness": None,
        })
        light.refresh_from_db()
        confirmed_at = light.observed_at
        self.post(BASE + "sync/", {"installation_id": str(self.install), "lights": [{
            "node_id": "12345", "name": "Desk light", "endpoint": 1,
            "is_on": True, "brightness": 70, "report_age_seconds": 40,
            "brightness_report_age_seconds": 40, "observation_source": "matter",
        }]})
        light.refresh_from_db()
        self.assertFalse(light.is_on)
        self.assertEqual(light.observed_at, confirmed_at)
        self.assertIn('"last_known_power": "off"', home_tools.list_lights(self.user.pk))

    def test_stale_light_report_does_not_misidentify_a_live_phone_as_offline(self):
        self.assertEqual(self.sync(1).status_code, 400)  # int is not a boolean report
        stale = self.post(BASE + "sync/", {"installation_id": str(self.install), "lights": [{
            "node_id": "12345", "name": "Desk light", "endpoint": 1,
            "is_on": True, "brightness": 70, "report_age_seconds": 31,
            "brightness_report_age_seconds": 31, "observation_source": "matter",
        }]})
        self.assertEqual(stale.status_code, 200)
        listed = json.loads(home_tools.list_lights(self.user.pk))[0]
        self.assertTrue(listed["phone_online"])
        self.assertFalse(listed["state_fresh"])
        self.assertEqual(listed["power"], "unknown")
        self.assertEqual(listed["last_known_power"], "on")
        with patch("apps.charm.home_tools.time.monotonic", side_effect=[0, 9]):
            self.assertEqual(json.loads(home_tools.control_light(
                self.user.pk, "Desk light", "power", 0))["status"], "queued")
        self.assertEqual(DeviceCommand.objects.count(), 1)
        # An older installed app can keep sending an unchanged report older
        # than an hour. That must not stop its live phone heartbeat or commands.
        very_old = self.post(BASE + "sync/", {"installation_id": str(self.install), "lights": [{
            "node_id": "12345", "name": "Desk light", "endpoint": 1,
            "is_on": True, "brightness": 70, "report_age_seconds": 3601,
            "brightness_report_age_seconds": 3601, "observation_source": "matter",
        }]})
        self.assertEqual(very_old.status_code, 200)
        self.assertTrue(json.loads(home_tools.list_lights(self.user.pk))[0]["phone_online"])
        self.sync(None)
        light = HomeDevice.objects.get(user=self.user)
        listed = json.loads(home_tools.list_lights(self.user.pk))[0]
        self.assertTrue(listed["phone_online"])
        self.assertEqual(listed["power"], "unknown")
        with patch("apps.charm.home_tools.time.monotonic", side_effect=[0, 9]):
            self.assertEqual(json.loads(home_tools.control_light(
                self.user.pk, str(light.pk), "power", 1))["status"], "queued")
        self.assertEqual(DeviceCommand.objects.count(), 2)

        HomeDevice.objects.filter(pk=light.pk).update(
            last_seen_at=timezone.now() - timedelta(seconds=31))
        self.assertIn("offline", home_tools.control_light(
            self.user.pk, str(light.pk), "power", 1))
        self.assertEqual(DeviceCommand.objects.count(), 2)

    def test_account_cannot_see_or_ack_another_accounts_light(self):
        self.sync(True)
        light = HomeDevice.objects.get(user=self.user)
        command = DeviceCommand.objects.create(device=light, action="brightness", value=30,
                                                expires_at=timezone.now() + timedelta(seconds=20),
                                                status="claimed")
        self.client.force_login(self.other)
        self.assertEqual(self.post(BASE + f"commands/{command.pk}/result/", {
            "installation_id": str(self.install), "succeeded": True, "confirmed": True,
            "report_age_seconds": 0,
            "is_on": True, "brightness": 30}).status_code, 403)
        self.assertEqual(home_tools.list_lights(self.other.pk), "[]")
        self.assertEqual(json.loads(home_tools.get_command_status(
            self.other.pk, str(command.pk)))["status"], "error")

    def test_three_gang_switch_has_three_independent_endpoints(self):
        def channel(endpoint, is_on):
            return {"node_id": "12345", "name": f"SONOFF M5 · Switch {endpoint}",
                    "endpoint": endpoint, "kind": "switch", "product_name": "SONOFF M5",
                    "supports_on_off": True, "supports_level": False,
                    "is_on": is_on, "brightness": None, "report_age_seconds": 0,
                    "brightness_report_age_seconds": None, "observation_source": "matter"}
        payload = {"installation_id": str(self.install),
                   "lights": [channel(1, True), channel(2, False), channel(3, True)]}
        self.assertEqual(self.post(BASE + "sync/", payload).status_code, 200)
        self.assertEqual(HomeDevice.objects.count(), 3)
        middle = HomeDevice.objects.get(user=self.user, endpoint=2)
        self.assertFalse(middle.is_on)
        command = DeviceCommand.objects.create(
            device=middle, action="power", value=1,
            expires_at=timezone.now() + timedelta(seconds=60))
        response = self.post(BASE + "sync/", payload).json()
        self.assertEqual(response["commands"], [{
            "id": str(command.pk), "node_id": "12345", "endpoint": 2,
            "action": "power", "value": 1}])
        self.assertEqual(self.post(BASE + f"commands/{command.pk}/result/", {
            "installation_id": str(self.install), "succeeded": True, "confirmed": True,
            "report_age_seconds": 0,
            "is_on": True, "brightness": None,
        }).status_code, 200)
        self.assertEqual(list(HomeDevice.objects.order_by("endpoint").values_list("is_on", flat=True)),
                         [True, True, True])
        second = DeviceCommand.objects.create(
            device=middle, action="power", value=0,
            expires_at=timezone.now() + timedelta(seconds=60))
        # An older installed iPhone reports only endpoint 1. It must never
        # receive or execute the endpoint-2 command on its endpoint-1 switch.
        legacy = {"installation_id": str(self.install), "lights": [channel(1, True)]}
        self.assertEqual(self.post(BASE + "sync/", legacy).json()["commands"], [])
        second.refresh_from_db()
        self.assertEqual(second.status, "pending")

    def test_unknown_matter_endpoint_is_listed_but_cannot_be_switched(self):
        payload = {"installation_id": str(self.install), "lights": [{
            "node_id": "999", "name": "Hall sensor", "endpoint": 1,
            "kind": "device", "product_name": "Sensor", "device_type": 1026,
            "supports_on_off": False, "supports_level": False,
            "is_on": None, "brightness": None, "report_age_seconds": None,
            "brightness_report_age_seconds": None, "observation_source": "matter",
        }]}
        self.assertEqual(self.post(BASE + "sync/", payload).status_code, 200)
        listed = json.loads(home_tools.list_lights(self.user.pk))
        self.assertEqual(listed[0]["name"], "Hall sensor")
        self.assertFalse(listed[0]["supports_on_off"])
        self.assertIn("does not expose", home_tools.control_light(
            self.user.pk, listed[0]["id"], "power", 1))
        self.assertFalse(DeviceCommand.objects.exists())

    def test_accepted_command_does_not_fabricate_power_or_refresh_last_report(self):
        self.sync(False)
        light = HomeDevice.objects.get(user=self.user)
        command = DeviceCommand.objects.create(
            device=light, action="power", value=1,
            expires_at=timezone.now() + timedelta(seconds=60))
        self.assertEqual(self.sync(False).json()["commands"][0]["id"], str(command.pk))
        light.refresh_from_db()
        before = light.observed_at
        result = self.post(BASE + f"commands/{command.pk}/result/", {
            "installation_id": str(self.install), "succeeded": True,
            "confirmed": False, "command_age_seconds": 0.001,
        })
        self.assertEqual(result.json()["status"], "accepted")
        command.refresh_from_db()
        light.refresh_from_db()
        self.assertIsNone(command.finished_at)
        self.assertEqual(light.observed_at, before)
        self.assertFalse(light.is_on)
        listed = json.loads(home_tools.list_lights(self.user.pk))[0]
        self.assertEqual(listed["power"], "unknown")
        self.assertEqual(listed["last_known_power"], "off")
        self.assertTrue(listed["power_change_pending"])
        receipt = json.loads(home_tools.get_command_status(self.user.pk, str(command.pk)))
        self.assertEqual(receipt["status"], "accepted")
        self.assertIsNone(receipt["observed_at"])
        self.assertEqual(self.post(BASE + f"commands/{command.pk}/result/", {
            "installation_id": str(self.install), "succeeded": True,
            "confirmed": True, "report_age_seconds": 30, "is_on": True,
        }).status_code, 400)
        self.assertEqual(self.sync(True).json()["commands"], [])
        command.refresh_from_db()
        self.assertEqual(command.status, DeviceCommand.Status.SUCCEEDED)
        self.assertEqual(json.loads(home_tools.get_command_status(
            self.user.pk, str(command.pk)))["status"], "observed")

    def test_one_report_cannot_confirm_a_command_accepted_later(self):
        self.sync(False)
        light = HomeDevice.objects.get(user=self.user)
        first = DeviceCommand.objects.create(
            device=light, action="power", value=1,
            expires_at=timezone.now() + timedelta(seconds=60))
        second = DeviceCommand.objects.create(
            device=light, action="power", value=1,
            expires_at=timezone.now() + timedelta(seconds=60))
        self.assertEqual(len(self.sync(False).json()["commands"]), 2)
        self.assertEqual(self.post(BASE + f"commands/{first.pk}/result/", {
            "installation_id": str(self.install), "succeeded": True,
            "command_age_seconds": 0.001,
        }).json()["status"], "accepted")
        self.sync(True)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.status, DeviceCommand.Status.SUCCEEDED)
        self.assertEqual(second.status, DeviceCommand.Status.CLAIMED)
        self.assertEqual(self.post(BASE + f"commands/{second.pk}/result/", {
            "installation_id": str(self.install), "succeeded": True,
            "command_age_seconds": 0.001,
        }).json()["status"], "accepted")
        # Replaying the first observation after the second acceptance still
        # predates it, even if the power value matches.
        HomeDevice.objects.filter(pk=light.pk).update(
            observed_at=timezone.now() - timedelta(seconds=40))
        self.post(BASE + "sync/", {"installation_id": str(self.install), "lights": [{
            "node_id": "12345", "name": "Desk light", "endpoint": 1,
            "is_on": True, "brightness": None, "report_age_seconds": 1,
            "observation_source": "matter",
        }]})
        second.refresh_from_db()
        self.assertEqual(second.status, DeviceCommand.Status.ACCEPTED)
        self.sync(True)
        second.refresh_from_db()
        self.assertEqual(second.status, DeviceCommand.Status.SUCCEEDED)

    def test_confirmed_command_receipt_survives_later_manual_change(self):
        self.sync(False)
        light = HomeDevice.objects.get(user=self.user)
        command = DeviceCommand.objects.create(
            device=light, action="power", value=1,
            expires_at=timezone.now() + timedelta(seconds=60))
        self.sync(False)
        confirmed = self.post(BASE + f"commands/{command.pk}/result/", {
            "installation_id": str(self.install), "succeeded": True,
            "confirmed": True, "command_age_seconds": 0.001,
            "report_age_seconds": 0, "is_on": True,
        })
        self.assertEqual(confirmed.json()["status"], "succeeded")
        command.refresh_from_db()
        observed_at = command.observed_at
        self.assertIsNotNone(observed_at)
        self.assertEqual(command.observed_value, 1)
        self.sync(False)  # Someone switches it off later.
        self.assertEqual(json.loads(home_tools.list_lights(self.user.pk))[0]["power"], "off")
        receipt = json.loads(home_tools.get_command_status(self.user.pk, str(command.pk)))
        self.assertEqual(receipt["status"], "observed")
        self.assertEqual(receipt["observed_value"], "on")
        self.assertEqual(receipt["observed_at"], observed_at.isoformat())

    def test_report_between_command_start_and_acceptance_confirms_it(self):
        self.sync(False)
        light = HomeDevice.objects.get(user=self.user)
        command = DeviceCommand.objects.create(
            device=light, action="power", value=1,
            expires_at=timezone.now() + timedelta(seconds=60))
        self.sync(False)
        # Simulate a command that started two seconds ago, whose Matter report
        # arrived one second ago, before this HTTP acceptance receipt.
        now = timezone.now()
        DeviceCommand.objects.filter(pk=command.pk).update(
            created_at=now - timedelta(seconds=4),
            claimed_at=now - timedelta(seconds=3))
        HomeDevice.objects.filter(pk=light.pk).update(
            observed_at=now - timedelta(seconds=4))
        accepted = self.post(BASE + f"commands/{command.pk}/result/", {
            "installation_id": str(self.install), "succeeded": True,
            "confirmed": False, "command_age_seconds": 2,
        })
        self.assertEqual(accepted.json()["status"], "accepted")
        response = self.post(BASE + "sync/", {"installation_id": str(self.install), "lights": [{
            "node_id": "12345", "name": "Desk light", "endpoint": 1,
            "is_on": True, "brightness": None, "report_age_seconds": 1,
            "observation_source": "matter",
        }]})
        self.assertEqual(response.status_code, 200)
        command.refresh_from_db()
        self.assertEqual(command.status, DeviceCommand.Status.SUCCEEDED)
        self.assertLess(command.started_at, command.observed_at)
        self.assertLess(command.observed_at, command.accepted_at)
        receipt = json.loads(home_tools.get_command_status(self.user.pk, str(command.pk)))
        self.assertEqual(receipt["status"], "observed")
        self.assertEqual(receipt["observed_value"], "on")

    def test_legacy_optimistic_report_cannot_confirm_a_command(self):
        self.sync(False)
        light = HomeDevice.objects.get(user=self.user)
        command = DeviceCommand.objects.create(
            device=light, action="power", value=1,
            expires_at=timezone.now() + timedelta(seconds=60))
        self.sync(False)
        light.refresh_from_db()
        before = light.observed_at
        # The old iPhone API used succeeded for an accepted Matter command and
        # then sent the requested power as though it were a new report.
        result = self.post(BASE + f"commands/{command.pk}/result/", {
            "installation_id": str(self.install), "succeeded": True,
            "is_on": True, "brightness": None,
        })
        self.assertEqual(result.json()["status"], "accepted")
        legacy = self.post(BASE + "sync/", {"installation_id": str(self.install), "lights": [{
            "node_id": "12345", "name": "Desk light", "endpoint": 1,
            "is_on": True, "brightness": 70, "report_age_seconds": 0,
        }]})
        self.assertEqual(legacy.status_code, 200)
        light.refresh_from_db()
        command.refresh_from_db()
        self.assertFalse(light.is_on)
        self.assertEqual(light.observed_at, before)
        self.assertEqual(command.status, DeviceCommand.Status.ACCEPTED)

    def test_brightness_observation_does_not_refresh_stale_power(self):
        self.sync(False)
        light = HomeDevice.objects.get(user=self.user)
        HomeDevice.objects.filter(pk=light.pk).update(
            observed_at=timezone.now() - timedelta(seconds=40))
        command = DeviceCommand.objects.create(
            device=light, action="brightness", value=30,
            expires_at=timezone.now() + timedelta(seconds=60))
        self.sync(False)
        result = self.post(BASE + f"commands/{command.pk}/result/", {
            "installation_id": str(self.install), "succeeded": True,
            "confirmed": True, "report_age_seconds": 0, "brightness": 30,
        })
        self.assertEqual(result.json()["status"], "succeeded")
        listed = json.loads(home_tools.list_lights(self.user.pk))[0]
        self.assertEqual(listed["power"], "off")  # sync above observed power again
        self.assertEqual(listed["brightness_percent"], 30)
        # Make the power report stale without changing the confirmed level.
        HomeDevice.objects.filter(pk=light.pk).update(
            observed_at=timezone.now() - timedelta(seconds=40))
        listed = json.loads(home_tools.list_lights(self.user.pk))[0]
        self.assertEqual(listed["power"], "unknown")
        self.assertEqual(listed["brightness_percent"], 30)
        self.sync(False)  # A later level report must not rewrite the receipt.
        receipt = json.loads(home_tools.get_command_status(self.user.pk, str(command.pk)))
        self.assertEqual(receipt["status"], "observed")
        self.assertEqual(receipt["observed_value"], 30)

    def test_expired_accepted_command_has_a_terminal_receipt(self):
        self.sync(False)
        light = HomeDevice.objects.get(user=self.user)
        command = DeviceCommand.objects.create(
            device=light, action="power", value=1,
            expires_at=timezone.now() + timedelta(seconds=60))
        self.sync(False)
        self.post(BASE + f"commands/{command.pk}/result/", {
            "installation_id": str(self.install), "succeeded": True,
        })
        DeviceCommand.objects.filter(pk=command.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1))
        receipt = json.loads(home_tools.get_command_status(self.user.pk, str(command.pk)))
        self.assertEqual(receipt["status"], "expired")
        self.assertIsNotNone(receipt["receipt_at"])
        self.assertEqual(self.post(BASE + f"commands/{command.pk}/result/", {
            "installation_id": str(self.install), "succeeded": True,
            "confirmed": True, "report_age_seconds": 0, "is_on": True,
        }).json()["status"], "expired")

    def test_report_age_is_not_capped_at_one_hour(self):
        self.assertEqual(self.post(BASE + "sync/", {
            "installation_id": str(self.install), "lights": [{
                "node_id": "12345", "name": "Desk light", "endpoint": 1,
                "is_on": True, "brightness": None,
                "report_age_seconds": 90000, "observation_source": "matter",
            }],
        }).status_code, 200)
        light = HomeDevice.objects.get(user=self.user)
        self.assertGreater((timezone.now() - light.observed_at).total_seconds(), 89900)
        self.assertEqual(json.loads(home_tools.list_lights(self.user.pk))[0]["power"], "unknown")
        self.assertEqual(self.post(BASE + "sync/", {
            "installation_id": str(self.install), "lights": [{
                "node_id": "12345", "name": "Desk light", "endpoint": 1,
                "is_on": True, "brightness": None,
                "report_age_seconds": 1e12, "observation_source": "matter",
            }],
        }).status_code, 400)


class DeviceCommandRoundTripTests(TransactionTestCase):
    def test_agent_answers_with_server_state_after_command_result(self):
        user = get_user_model().objects.create_user("round-trip-owner")
        install = uuid4()
        light = HomeDevice.objects.create(
            user=user, installation_id=install, node_id="98765", name="Hall light",
            endpoint=1, kind="light", is_on=False,
            observed_at=timezone.now() - timedelta(seconds=31),
        )
        self.assertFalse(json.loads(home_tools.list_lights(user.pk))[0]["state_fresh"])
        self.client.force_login(user)
        controller_token = "round-trip-controller-token-" + "x" * 48
        MobileSession.objects.create(
            user=user, token_hash=hashlib.sha256(b"round-trip-refresh").hexdigest(),
            auth_hash=user.get_session_auth_hash(), session_key=self.client.session.session_key,
            matter_installation_id=install,
            last_used_at=timezone.now(), expires_at=timezone.now() + timedelta(days=90),
        )
        MatterController.objects.create(
            user=user, installation_id=install,
            token_hash=hashlib.sha256(controller_token.encode()).hexdigest(),
        )
        access = patch("apps.charm.views.has_charm_access", return_value=True)
        access.start()
        self.addCleanup(access.stop)
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(home_tools.control_light, user.pk, str(light.pk), "power", 1)
            deadline = time.monotonic() + 3
            while not DeviceCommand.objects.exists() and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue(DeviceCommand.objects.exists())
            report = {"installation_id": str(install), "lights": [{
                "node_id": "98765", "name": "Hall light", "endpoint": 1,
                "is_on": False, "brightness": None,
                "report_age_seconds": 0,
                "brightness_report_age_seconds": None, "observation_source": "matter",
            }]}
            response = self.client.post(BASE + "sync/", json.dumps(report), content_type="application/json",
                                        HTTP_X_CHARM_MATTER_TOKEN=controller_token)
            command_id = response.json()["commands"][0]["id"]
            result = self.client.post(BASE + f"commands/{command_id}/result/", json.dumps({
                "installation_id": str(install), "succeeded": True, "confirmed": True,
                "report_age_seconds": 0,
                "is_on": True, "brightness": None,
            }), content_type="application/json", HTTP_X_CHARM_MATTER_TOKEN=controller_token)
            self.assertEqual(result.status_code, 200, result.content)
            self.assertEqual(result.json()["status"], "succeeded")
            receipt = json.loads(future.result(timeout=3))
            self.assertEqual(receipt["status"], "observed")
            self.assertEqual(receipt["observed_value"], "on")
        close_old_connections()
