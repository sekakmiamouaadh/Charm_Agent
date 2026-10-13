"""Owned identity context can avoid discovery without supplying stale state."""
import json
import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase

from ..home_tools import device_context_for_turn
from ..models import HomeDevice, HomeAssistantConnection, HomeAssistantEntity


class VoiceDeviceContextTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(username="voice-context-owner")
        self.other = get_user_model().objects.create_user(username="voice-context-other")

    def light(self, user, name):
        return HomeDevice.objects.create(user=user, installation_id=uuid.uuid4(), node_id="1",
                                         name=name, is_on=True, brightness=80, supports_level=True)

    def test_snapshot_is_owned_identity_only_and_keeps_exact_ids(self):
        light = self.light(self.owner, "Hall")
        self.light(self.other, "Private other home")
        connection = HomeAssistantConnection.objects.create(
            user=self.owner, installation_id=uuid.uuid4(), instance_id="home", name="My home")
        entity = HomeAssistantEntity.objects.create(connection=connection, entity_id="climate.hall",
            name="Hall thermostat", domain="climate", state="heat", attributes={"secret": "omit"})
        HomeAssistantEntity.objects.create(connection=connection, entity_id="light.disabled",
            name="Disabled light", domain="light", disabled=True)
        with self.assertNumQueries(2):
            result = json.loads(device_context_for_turn(self.owner.pk))
        self.assertEqual(result["matter"][0]["id"], str(light.pk))
        self.assertEqual(result["home_assistant"][0]["id"], str(entity.pk))
        self.assertFalse(result["partial"])
        self.assertEqual(set(result["matter"][0]), {"id", "name", "supports_on_off", "supports_level"})
        self.assertNotIn("Private other home", json.dumps(result))
        self.assertNotIn("Disabled light", json.dumps(result))
        self.assertNotIn("secret", json.dumps(result))
        self.assertNotIn("state", result["home_assistant"][0])

    def test_partial_identity_list_is_bounded_and_does_not_imply_uniqueness(self):
        for index in range(18):
            self.light(self.owner, "Hall " + str(index) + " x" * 40)
        context = device_context_for_turn(self.owner.pk, max_chars=600)
        self.assertLessEqual(len(context), 600)
        self.assertTrue(json.loads(context)["partial"])

    def test_no_user_does_not_read_devices(self):
        with self.assertNumQueries(0):
            self.assertEqual(device_context_for_turn(None), "")
