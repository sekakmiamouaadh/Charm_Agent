"""Home Assistant/Matter state transitions and durable mixed action plans."""
import hashlib
import json
from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.db import connection as database
from django.utils import timezone

from apps.accounts.models import MatterController, MobileSession
from .. import automations, ha_state_adapter, home_assistant as ha
from ..models import (Automation, AutomationEvent, DeviceCommand, EntityState,
                      HomeAssistantCommand, HomeAssistantConnection, HomeAssistantEntity,
                      HomeDevice, IntegrationEntity)
from .test_home_assistant import snapshot


class CrossSystemAutomationTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("cross-owner")
        self.other = get_user_model().objects.create_user("cross-other")
        access = patch("apps.charm.deepseek.account_access_allowed", return_value=True)
        access.start()
        self.addCleanup(access.stop)
        preview = patch("apps.charm.views.has_charm_access", return_value=True)
        preview.start()
        self.addCleanup(preview.stop)
        self.install = uuid4()
        self.secret = "cross-system-fixture-bridge-" + "x" * 48
        self.connection = HomeAssistantConnection.objects.create(
            user=self.user, installation_id=self.install, instance_id="cross-home",
            name="Fixture home", bridge_token_hash=hashlib.sha256(self.secret.encode()).hexdigest())
        ha.apply_snapshot(self.connection, snapshot())
        self.entity = self.connection.entities.get(entity_id="light.desk")
        self.mirror = IntegrationEntity.objects.get(user=self.user, provider="home_assistant",
                                                    external_id=str(self.entity.pk))
        self.device = HomeDevice.objects.create(user=self.user, installation_id=self.install,
            node_id="12345", endpoint=1, name="Fixture Matter light", supports_on_off=True,
            supports_level=True, last_seen_at=timezone.now())
        self.matter = automations.publish_entity(self.user.pk, "matter",
            f"{self.install}:12345:1", self.device.name)
        automations.publish_state(self.matter, "matter.6.0", "false", timezone.now())

    def ha_action(self, **changes):
        return {"tool": "control_home_assistant_entity", "entity_id": str(self.entity.pk),
                "service": "turn_on", "data": {}, **changes}

    def matter_action(self):
        return {"tool": "control_home_device", "device_id": str(self.device.pk),
                "action": "power", "value": 1}

    def watch(self, entity=None, **changes):
        return json.loads(automations.create(self.user.pk, {
            "title": "Fixture rule", "trigger": "state_change",
            "entity_id": str((entity or self.mirror).pk), "state_key": "state",
            "match": "equals", "target_value": "on", "actions": [], **changes}))

    def states(self, states, **values):
        return self.client.post(
            f"/design-preview/charm/home-assistant/{self.connection.pk}/states/",
            json.dumps({"batch_id": str(uuid4()), "states": states, **values}),
            content_type="application/json", HTTP_AUTHORIZATION="Bearer " + self.secret)

    def state(self, value, **changes):
        return {"entity_id": self.entity.entity_id, "state": value,
                "attributes": {}, "age_seconds": 0, **changes}

    def test_snapshot_initializes_typed_scalars_without_firing_and_capabilities_bind_uuid(self):
        values = dict(self.mirror.states.values_list("key", "value"))
        self.assertEqual(values, {"state": "off", "brightness": "10"})
        self.assertFalse(AutomationEvent.objects.exists())
        capability = json.loads(automations.list_entity_capabilities(self.user.pk, str(self.mirror.pk)))
        self.assertEqual(capability["actions"][0]["entity_id"], str(self.entity.pk))
        self.assertEqual(capability["actions"][0]["service_names"], ["turn_off", "turn_on"])
        self.assertEqual(json.loads(automations.list_entity_capabilities(
            self.other.pk, str(self.mirror.pk)))["error"], "Entity not found for this account.")

    def test_authenticated_ha_transition_runs_matter_and_notification_once(self):
        self.watch(actions=[self.matter_action(), {"tool": "notify_user", "message": "Fixture transition"}])
        batch = {"batch_id": str(uuid4()), "states": [self.state("on")]}
        path = f"/design-preview/charm/home-assistant/{self.connection.pk}/states/"
        for _ in range(2):
            response = self.client.post(path, json.dumps(batch), content_type="application/json",
                                        HTTP_AUTHORIZATION="Bearer " + self.secret)
            self.assertEqual(response.status_code, 200)
        self.assertEqual(DeviceCommand.objects.count(), 1)
        self.assertEqual(AutomationEvent.objects.filter(outcome="notification").count(), 1)
        self.assertEqual(AutomationEvent.objects.filter(pending=True).count(), 1)
        self.assertEqual(self.states([self.state("on")]).status_code, 200)
        self.assertEqual(DeviceCommand.objects.count(), 1)

    def test_ordered_same_entity_changes_are_not_coalesced(self):
        self.watch(match="changes")
        response = self.states([self.state("on"), self.state("off")])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(AutomationEvent.objects.count(), 2)
        self.assertEqual(self.mirror.states.get(key="state").value, "off")

    def test_periodic_snapshot_cannot_consume_delayed_live_transition(self):
        old = timezone.now() - timedelta(seconds=10)
        HomeAssistantEntity.objects.filter(pk=self.entity.pk).update(observed_at=old)
        EntityState.objects.filter(entity=self.mirror, key="state").update(observed_at=old)
        self.watch(actions=[self.matter_action()])
        current = snapshot()
        current["entities"][0]["state"] = "on"
        ha.apply_snapshot(self.connection, current)
        self.assertEqual(self.mirror.states.get(key="state").value, "off")
        reported = json.loads(automations.get_entity_state(self.user.pk, str(self.mirror.pk), "state"))
        self.assertEqual(reported["current_value"], "on")
        self.assertEqual(reported["status"], "fresh")
        self.assertFalse(AutomationEvent.objects.exists())
        # This real transition predates the newer full snapshot, but follows
        # the last event cursor. It must still fire once without changing the
        # authoritative newer HomeAssistantEntity snapshot.
        self.assertEqual(self.states([self.state("on", age_seconds=2)]).status_code, 200)
        self.assertEqual(DeviceCommand.objects.count(), 1)
        self.assertEqual(AutomationEvent.objects.count(), 1)
        self.entity.refresh_from_db()
        self.assertEqual(self.entity.state, "on")
        self.assertEqual(self.mirror.states.get(key="state").value, "on")

    def test_baseline_and_stale_reports_refresh_state_without_firing(self):
        self.watch()
        self.assertEqual(self.states([self.state("on")], baseline=True).status_code, 200)
        self.assertFalse(AutomationEvent.objects.exists())
        self.states([self.state("off")], baseline=True)
        self.assertEqual(self.states([self.state("on", age_seconds=40)]).status_code, 200)
        self.assertFalse(AutomationEvent.objects.exists())
        self.assertEqual(self.mirror.states.get(key="state").value, "off")
        old = timezone.now() - timedelta(minutes=2)
        HomeAssistantEntity.objects.filter(pk=self.entity.pk).update(observed_at=old)
        EntityState.objects.filter(entity=self.mirror, key="state").update(observed_at=old)
        self.assertEqual(self.states([self.state("on", age_seconds=40)]).status_code, 200)
        self.assertEqual(self.mirror.states.get(key="state").value, "on")
        self.assertFalse(AutomationEvent.objects.exists())
        changed = snapshot()
        changed["entities"][0]["state"] = "on"
        ha.apply_snapshot(self.connection, changed)
        self.assertFalse(AutomationEvent.objects.exists())
        self.assertEqual(self.mirror.states.get(key="state").value, "on")

    def test_matter_transition_queues_mixed_ha_and_matter_plan_once(self):
        self.watch(self.matter, state_key="matter.6.0", target_value="true",
                   actions=[self.ha_action(), self.matter_action()])
        now = timezone.now()
        self.assertEqual(automations.publish_state(self.matter, "matter.6.0", "true", now), 1)
        self.assertEqual(automations.publish_state(self.matter, "matter.6.0", "true", now), 0)
        self.assertEqual(HomeAssistantCommand.objects.count(), 1)
        self.assertEqual(DeviceCommand.objects.count(), 1)
        self.assertEqual(AutomationEvent.objects.filter(pending=True).count(), 2)

    def test_real_matter_sync_hook_can_dispatch_ha_action(self):
        self.watch(self.matter, state_key="matter.6.0", target_value="true", actions=[self.ha_action()])
        self.client.force_login(self.user)
        token = "cross-matter-controller-" + "y" * 48
        MobileSession.objects.create(user=self.user, token_hash=hashlib.sha256(b"cross-refresh").hexdigest(),
            auth_hash=self.user.get_session_auth_hash(), session_key=self.client.session.session_key,
            matter_installation_id=self.install, last_used_at=timezone.now(),
            expires_at=timezone.now() + timedelta(days=30))
        MatterController.objects.create(user=self.user, installation_id=self.install,
            token_hash=hashlib.sha256(token.encode()).hexdigest())
        response = self.client.post("/design-preview/charm/devices/sync/", json.dumps({
            "installation_id": str(self.install), "lights": [{"node_id": "12345", "endpoint": 1,
            "name": self.device.name, "is_on": True, "brightness": None,
            "observation_source": "matter", "report_age_seconds": 0}]}),
            content_type="application/json", HTTP_X_CHARM_MATTER_TOKEN=token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(HomeAssistantCommand.objects.count(), 1)

    def test_scheduled_ha_action_is_atomic_idempotent_and_stale_preflight_is_allowed(self):
        self.connection.last_seen_at = timezone.now() - timedelta(hours=1)
        self.connection.save(update_fields=["last_seen_at"])
        data = {"title": "Fixture schedule", "delay_seconds": 300,
                "actions": [self.ha_action(), self.matter_action()]}
        created = json.loads(automations.schedule_action(self.user.pk, data, execution_key="fixture-identity"))
        retried = json.loads(automations.schedule_action(self.user.pk, data, execution_key="fixture-identity"))
        self.assertEqual(retried["id"], created["id"])
        self.connection.last_seen_at = timezone.now()
        self.connection.save(update_fields=["last_seen_at"])
        due = datetime.fromisoformat(created["due_at"])
        self.assertEqual(automations.fire_due(now=due), 1)
        self.assertEqual(automations.fire_due(now=due), 0)
        self.assertEqual(HomeAssistantCommand.objects.count(), 1)
        self.assertEqual(DeviceCommand.objects.count(), 1)

    def test_dispatch_revalidates_ha_capability_before_any_mixed_action(self):
        created = json.loads(automations.schedule_action(self.user.pk, {
            "title": "Fixture schedule", "delay_seconds": 300,
            "actions": [self.matter_action(), self.ha_action()]}))
        self.entity.disabled = True
        self.entity.save(update_fields=["disabled"])
        automations.fire_due(now=datetime.fromisoformat(created["due_at"]))
        self.assertFalse(HomeAssistantCommand.objects.exists())
        self.assertFalse(DeviceCommand.objects.exists())
        self.assertEqual(AutomationEvent.objects.get().outcome, "plan_failed")

    def test_ha_action_validation_rejects_other_owner_targets_and_widened_target(self):
        for user_id, action in ((self.other.pk, self.ha_action()),
                                (self.user.pk, self.ha_action(data={"entity_id": "all"})),
                                (self.user.pk, self.ha_action(service="restart"))):
            result = automations.schedule_action(user_id, {"title": "Fixture schedule",
                "delay_seconds": 300, "actions": [action]})
            self.assertFalse(result.startswith("{"))
        self.assertFalse(Automation.objects.exists())

    def test_adapter_rejects_foreign_entity_identity_even_with_valid_owner_connection(self):
        other_connection = HomeAssistantConnection.objects.create(user=self.other,
            installation_id=uuid4(), instance_id="foreign-home", name="Foreign home")
        target = HomeAssistantEntity.objects.create(connection=other_connection,
            entity_id="light.foreign", name="Foreign fixture", domain="light", state="off",
            observed_at=timezone.now())
        self.assertEqual(ha_state_adapter.publish_states(self.connection.pk, observations=[{
            "id": target.pk, "state": "on", "attributes": {}, "observed_at": timezone.now()}]), 0)
        self.assertFalse(IntegrationEntity.objects.filter(external_id=str(target.pk)).exists())
        target.refresh_from_db()
        self.assertEqual(target.state, "off")

    def test_disabled_source_cannot_fire_existing_watch_or_create_new_watch(self):
        self.watch(actions=[self.matter_action()])
        self.entity.disabled = True
        self.entity.save(update_fields=["disabled"])
        self.assertEqual(self.states([self.state("on")]).status_code, 200)
        self.assertFalse(DeviceCommand.objects.exists())
        self.assertFalse(AutomationEvent.objects.exists())
        snapshot = json.loads(automations.get_entity_state(self.user.pk, str(self.mirror.pk), "state"))
        self.assertEqual(snapshot["status"], "unavailable")
        self.assertIsNone(snapshot["current_value"])
        self.assertIn("unavailable", automations.create(self.user.pk, {
            "title": "Disabled fixture", "trigger": "state_change", "entity_id": str(self.mirror.pk),
            "state_key": "state", "match": "changes"}))

    def command_event(self, status="queued", **fields):
        rule = Automation.objects.create(user=self.user, title="Fixture schedule",
            trigger="at_time", due_at=timezone.now(), enabled=False, last_fired_at=timezone.now())
        command = HomeAssistantCommand.objects.create(entity=self.entity, service="turn_on",
            status=status, expires_at=timezone.now() + timedelta(seconds=60), **fields)
        event = AutomationEvent.objects.create(automation=rule, home_assistant_command=command,
            title=rule.title, pending=True, outcome="command_pending")
        return rule, command, event

    def test_observed_receipt_settles_as_reported_state_without_physical_claim(self):
        now = timezone.now()
        _, command, event = self.command_event("observed", started_at=now - timedelta(seconds=1),
            accepted_at=now, observed_at=now, observation={"entity_id": self.entity.entity_id,
            "state": "on", "attributes": {}, "age_seconds": 0, "after_service": True})
        automations.settle_pending_events()
        event.refresh_from_db()
        self.assertFalse(event.pending)
        self.assertEqual(event.outcome, "command_succeeded")
        self.assertIn("Home Assistant reports", event.title)
        self.assertFalse(ha.receipt(command)["physical_completion_verified"])
        self.assertEqual(json.loads(automations.list_history(self.user.pk))["items"][0]["command_status"], "observed")

    def test_accepted_and_uncertain_receipts_never_become_observed_success(self):
        _, accepted, event = self.command_event("accepted")
        automations.settle_pending_events()
        event.refresh_from_db()
        self.assertTrue(event.pending)
        automations.settle_pending_events(now=accepted.expires_at + timedelta(seconds=1))
        event.refresh_from_db()
        self.assertEqual(event.outcome, "command_unverified")
        self.assertIn("accepted", event.title)
        _, _, uncertain = self.command_event("uncertain")
        automations.settle_pending_events()
        uncertain.refresh_from_db()
        self.assertEqual(uncertain.outcome, "command_unverified")

    def test_cancel_preserves_dispatched_ha_command_and_cancels_queued_only(self):
        rule, queued, _ = self.command_event()
        started = HomeAssistantCommand.objects.create(entity=self.entity, service="turn_on",
            status="started", expires_at=timezone.now() + timedelta(minutes=1))
        AutomationEvent.objects.create(automation=rule, home_assistant_command=started,
            title=rule.title, pending=True, outcome="command_pending")
        active = json.loads(automations.list_active(self.user.pk))["items"]
        self.assertEqual(active[0]["id"], str(rule.pk))
        self.assertEqual(json.loads(automations.cancel(self.user.pk, str(rule.pk)))["in_flight_count"], 1)
        queued.refresh_from_db()
        started.refresh_from_db()
        self.assertEqual(queued.status, "cancelled")
        self.assertEqual(started.status, "started")

    def test_malformed_cross_owner_event_never_reveals_or_modifies_command(self):
        rule, command, event = self.command_event("failed")
        rule.user = self.other
        rule.save(update_fields=["user"])
        automations.settle_pending_events()
        event.refresh_from_db()
        command.refresh_from_db()
        self.assertEqual(event.outcome, "plan_failed")
        self.assertNotIn(self.entity.name, event.title)
        self.assertEqual(command.status, "failed")
        self.assertIsNone(json.loads(automations.list_history(self.other.pk))["items"][0]["command_status"])

    def test_adapter_bulk_baseline_bounds_queries_and_scalar_keys(self):
        rows = [HomeAssistantEntity(connection=self.connection, entity_id=f"sensor.fixture_{index}",
            name=f"Fixture {index}", domain="sensor", state="12", observed_at=timezone.now(),
            attributes={"temperature": 21.5, "is_volume_muted": False, "nested": {},
                        "unknown": None, "long": "x" * 101}) for index in range(100)]
        HomeAssistantEntity.objects.bulk_create(rows)
        with CaptureQueriesContext(database) as queries:
            ha_state_adapter.publish_states(self.connection.pk, [row.pk for row in rows], baseline=True)
        self.assertLess(len(queries), 25)
        mirror = IntegrationEntity.objects.get(external_id=str(rows[0].pk))
        self.assertEqual(dict(mirror.states.values_list("key", "value")),
                         {"state": "12", "temperature": "21.5", "is_volume_muted": "false"})
        self.assertEqual(IntegrationEntity.objects.filter(user=self.user, provider="home_assistant").count(), 104)

    def test_removed_ha_attribute_is_not_reported_as_a_fresh_previous_value(self):
        self.assertEqual(json.loads(automations.get_entity_state(
            self.user.pk, str(self.mirror.pk), "brightness"))["current_value"], "10")
        self.assertEqual(self.states([self.state("on", attributes={})]).status_code, 200)
        result = json.loads(automations.get_entity_state(self.user.pk, str(self.mirror.pk), "brightness"))
        self.assertEqual(result["status"], "unavailable")
        self.assertIsNone(result["current_value"])
        self.assertEqual(result["last_observed_value"], "10")

    def test_delayed_feedback_settles_scheduled_action_and_still_fires_cross_system_watch(self):
        now = timezone.now()
        _, command, event = self.command_event("accepted", started_at=now - timedelta(seconds=1),
            accepted_at=now)
        self.watch(actions=[self.matter_action()])
        self.assertEqual(self.states([self.state("on")]).status_code, 200)
        command.refresh_from_db()
        self.assertTrue(ha.command_observation_verified(command))
        self.assertEqual(DeviceCommand.objects.count(), 1)
        automations.settle_pending_events()
        event.refresh_from_db()
        self.assertFalse(event.pending)
        self.assertEqual(event.outcome, "command_succeeded")
        self.assertFalse(ha.receipt(command)["physical_completion_verified"])
