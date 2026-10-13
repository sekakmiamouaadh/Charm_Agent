"""Relevant-domain completeness without inventing a globally unique target."""
import json
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.db import connection as database
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from .. import intent
from ..models import HomeAssistantConnection, HomeAssistantEntity, HomeDevice


class HomeAssistantReviewInventoryTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("review-inventory-owner")
        self.other = get_user_model().objects.create_user("review-inventory-other")
        self.now = timezone.now()
        self.home = HomeAssistantConnection.objects.create(user=self.owner, installation_id=uuid4(),
            instance_id="review-home", name="Fixture home", last_seen_at=self.now,
            services={domain: {service: {"target": True, "fields": {}}} for domain, service in
                      (("light", "turn_on"), ("switch", "turn_on"), ("climate", "turn_off"))})
        self.matter = HomeDevice.objects.create(user=self.owner, installation_id=uuid4(),
            node_id="1", name="Matter desk lamp", last_seen_at=self.now,
            observed_at=self.now, is_on=False)

    def entity(self, domain, label, *, identifier=None, **fields):
        return HomeAssistantEntity.objects.create(connection=self.home,
            id=identifier or uuid4(), entity_id=f"{domain}.{label}", name=label, domain=domain,
            **{"state": "off", "observed_at": self.now, **fields})

    def bulk(self, domain, count, *, start=1):
        HomeAssistantEntity.objects.bulk_create([HomeAssistantEntity(connection=self.home,
            id=UUID(int=index), entity_id=f"{domain}.fixture_{index}", name=f"Fixture {domain} {index}",
            domain=domain, state="off", observed_at=self.now) for index in range(start, start + count)])

    def review(self, name="control_home_device", arguments=None, text="Turn on the light"):
        arguments = arguments or {"device_id": str(self.matter.pk), "action": "power", "value": 1}
        prepared, blocked = intent.prepare_review(self.owner.pk, [{"role": "user", "content": text}],
                                                 name, json.dumps(arguments))
        self.assertIsNone(blocked)
        return prepared, json.loads(prepared.messages[-1]["content"])

    def rows(self, payload):
        return [dict(zip(payload["home_assistant_columns"], row, strict=True))
                for row in payload["home_assistant_entities"]]

    def test_large_sensor_inventory_preserves_complete_owned_lighting_candidates(self):
        self.bulk("sensor", 305)
        online = self.entity("light", "online", identifier=UUID(int=5000))
        offline = self.entity("light", "offline", identifier=UUID(int=5001), state="unavailable")
        switch = self.entity("switch", "wall", identifier=UUID(int=5002))
        _, payload = self.review()
        self.assertEqual(payload["home_assistant_inventory_count"], 308)
        self.assertFalse(payload["home_assistant_inventory_complete"])
        self.assertTrue(payload["home_assistant_other_domains_present"])
        self.assertEqual(payload["home_assistant_review_domains"], ["light", "switch"])
        self.assertEqual(payload["home_assistant_domain_inventory"], {
            "light": {"count": 2, "included": 2, "complete": True},
            "switch": {"count": 1, "included": 1, "complete": True}})
        rows = {row["id"]: row for row in self.rows(payload)}
        self.assertEqual(set(rows), {str(online.pk), str(offline.pk), str(switch.pk)})
        self.assertTrue(rows[str(online.pk)]["state_fresh"])
        self.assertFalse(rows[str(offline.pk)]["state_fresh"])

    def test_small_home_keeps_whole_inventory_and_explicit_zero_candidate_domain(self):
        light = self.entity("light", "desk")
        sensor = self.entity("sensor", "temperature")
        _, payload = self.review()
        self.assertTrue(payload["home_assistant_inventory_complete"])
        self.assertFalse(payload["home_assistant_other_domains_present"])
        self.assertEqual({row["id"] for row in self.rows(payload)}, {str(light.pk), str(sensor.pk)})
        self.assertEqual(payload["home_assistant_domain_inventory"]["switch"],
                         {"count": 0, "included": 0, "complete": True})

    def test_selected_target_beyond_large_domain_cap_is_visible_without_false_completeness(self):
        self.bulk("light", 205)
        target = self.entity("light", "selected", identifier=UUID(int=9999))
        with CaptureQueriesContext(database) as queries:
            _, payload = self.review("control_home_assistant_entity",
                {"entity_id": str(target.pk), "service": "turn_on", "data": {}}, "Turn on selected")
        self.assertFalse(payload["home_assistant_inventory_complete"])
        self.assertEqual(payload["home_assistant_domain_inventory"]["light"],
                         {"count": 206, "included": 201, "complete": False})
        self.assertIn(str(target.pk), {row["id"] for row in self.rows(payload)})
        self.assertEqual(payload["subject"]["id"], str(target.pk))
        self.assertLess(len(queries), 25)

    def test_mixed_plan_uses_validated_ha_domains_and_matter_candidates(self):
        self.bulk("sensor", 305)
        climate = self.entity("climate", "hall")
        light = self.entity("light", "desk")
        actions = [{"tool": "control_home_device", "device_id": str(self.matter.pk), "action": "power", "value": 0},
                   {"tool": "control_home_assistant_entity", "entity_id": str(climate.pk), "service": "turn_off", "data": {}}]
        _, payload = self.review("schedule_action",
            {"title": "Fixture mixed plan", "delay_seconds": 60, "actions": actions},
            "Switch the hall climate and desk lamp off in a minute")
        self.assertEqual(payload["home_assistant_review_domains"], ["climate", "light", "switch"])
        self.assertEqual({row["id"] for row in self.rows(payload)}, {str(climate.pk), str(light.pk)})
        self.assertTrue(all(row["complete"] for row in payload["home_assistant_domain_inventory"].values()))
        self.assertFalse(payload["home_assistant_inventory_complete"])

    def test_counts_exclude_foreign_absent_and_revoked_rows_but_keep_disabled_candidates(self):
        self.bulk("sensor", 205)
        enabled = self.entity("light", "enabled")
        disabled = self.entity("light", "disabled", disabled=True)
        self.entity("light", "removed", present=False)
        foreign = HomeAssistantConnection.objects.create(user=self.other, installation_id=uuid4(),
            instance_id="foreign", name="Foreign home", last_seen_at=self.now)
        HomeAssistantEntity.objects.create(connection=foreign, entity_id="light.private", name="Foreign private", domain="light")
        revoked = HomeAssistantConnection.objects.create(user=self.owner, installation_id=uuid4(),
            instance_id="revoked", name="Revoked home", enabled=False)
        HomeAssistantEntity.objects.create(connection=revoked, entity_id="light.revoked", name="Revoked private", domain="light")
        _, payload = self.review()
        self.assertEqual(payload["home_assistant_inventory_count"], 207)
        self.assertEqual(payload["home_assistant_domain_inventory"]["light"]["count"], 2)
        rows = {row["id"]: row for row in self.rows(payload)}
        self.assertEqual(set(rows), {str(enabled.pk), str(disabled.pk)})
        self.assertTrue(rows[str(disabled.pk)]["disabled"])
        self.assertFalse(rows[str(disabled.pk)]["state_fresh"])
        self.assertNotIn("private", json.dumps(payload))

    def test_filtered_domain_never_narrows_unqualified_human_request_in_code(self):
        self.bulk("sensor", 205)
        target = self.entity("light", "desk")
        prepared, payload = self.review("control_home_assistant_entity",
            {"entity_id": str(target.pk), "service": "turn_on", "data": {}}, "Turn on the device")
        self.assertEqual(payload["latest_user_request"], "Turn on the device")
        self.assertFalse(payload["home_assistant_inventory_complete"])
        self.assertTrue(payload["home_assistant_other_domains_present"])
        self.assertIn("action's domain alone cannot narrow", prepared.messages[0]["content"])
