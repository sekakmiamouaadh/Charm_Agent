"""Debug capture is opt-in, bounded, typed and isolated to its owner."""
import hashlib
import json
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import BetaEnrollment, MatterController, MobileSession
from .. import diagnostics
from ..models import Conversation, DiagnosticEvent, DiagnosticSetting


class DiagnosticTests(TestCase):
    def setUp(self):
        diagnostics._disabled.clear()
        self.user = get_user_model().objects.create_user("debug-owner", email="debug@example.com")
        self.other = get_user_model().objects.create_user("debug-other", email="other-debug@example.com")
        for user in (self.user, self.other):
            BetaEnrollment.objects.create(user=user, email=user.email, verified_at=timezone.now())
        self.client.force_login(self.user)
        self.install = uuid4()
        self.token = "debug-phone-" + "x" * 48
        MobileSession.objects.create(user=self.user, token_hash=hashlib.sha256(b"debug-refresh").hexdigest(),
            auth_hash=self.user.get_session_auth_hash(), session_key=self.client.session.session_key,
            matter_installation_id=self.install, last_used_at=timezone.now(),
            expires_at=timezone.now() + timedelta(days=30))
        MatterController.objects.create(user=self.user, installation_id=self.install,
            token_hash=hashlib.sha256(self.token.encode()).hexdigest())

    def toggle(self, value):
        return self.client.post(reverse("charm:debug_settings"), json.dumps({"enabled": value}),
                                content_type="application/json")

    def batch(self, events, **extra):
        return self.client.post(reverse("charm:debug_events"), json.dumps({
            "installation_id": str(self.install), "events": events}), content_type="application/json",
            HTTP_X_CHARM_MATTER_TOKEN=self.token, **extra)

    def test_opt_in_off_and_expiry(self):
        self.assertFalse(diagnostics.emit(self.user.pk, "agent", "started"))
        self.assertFalse(DiagnosticEvent.objects.exists())
        enabled = self.toggle(True)
        self.assertEqual(enabled.status_code, 200)
        self.assertTrue(enabled.json()["enabled"])
        self.assertTrue(diagnostics.emit(self.user.pk, "agent", "completed", duration_ms=23))
        self.assertEqual(DiagnosticEvent.objects.count(), 2)
        self.assertFalse(self.toggle(False).json()["enabled"])
        self.assertFalse(diagnostics.emit(self.user.pk, "agent", "started"))
        self.toggle(True)
        DiagnosticSetting.objects.filter(user=self.user).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertFalse(diagnostics.emit(self.user.pk, "agent", "started"))
        self.assertFalse(self.client.get(reverse("charm:debug_status")).json()["enabled"])

    def test_owned_objects_and_server_allowlist_discard_private_details(self):
        self.toggle(True)
        own = Conversation.objects.create(user=self.user, title="Fixture")
        foreign = Conversation.objects.create(user=self.other, title="Foreign fixture")
        self.assertFalse(diagnostics.emit(self.user.pk, "agent", "started", object_type="conversation", object_id=foreign.pk))
        self.assertTrue(diagnostics.emit(self.user.pk, "agent", "completed", object_type="conversation", object_id=own.pk,
            request_id="a" * 64, code="password=secret-must-not-save", details={"model_ms": 31,
                "text": "raw private reasoning", "token": "sk-secret", "route": "https://secret.example/"}))
        event = DiagnosticEvent.objects.get(component="agent")
        self.assertEqual(event.details, {"model_ms": 31})
        self.assertEqual(event.code, "unknown_error")
        self.assertEqual(event.object_id, str(own.pk))
        body = self.client.get(reverse("charm:debug_events")).content.decode()
        for secret in ("secret-must-not-save", "raw private reasoning", "sk-secret", "secret.example", str(foreign.pk)):
            self.assertNotIn(secret, body)

    def test_other_owner_and_anonymous_cannot_read_or_toggle_capture(self):
        self.toggle(True)
        diagnostics.emit(self.user.pk, "agent", "completed", details={"model_ms": 19})
        self.client.force_login(self.other)
        self.assertFalse(self.client.get(reverse("charm:debug_status")).json()["enabled"])
        self.assertEqual(self.client.get(reverse("charm:debug_events")).json()["events"], [])
        self.toggle(True)
        self.assertEqual(DiagnosticEvent.objects.filter(user=self.user).count(), 2)
        anonymous = Client()
        self.assertEqual(anonymous.get(reverse("charm:debug_events")).status_code, 404)
        self.assertEqual(anonymous.post(reverse("charm:debug_settings"), "{}", content_type="application/json").status_code, 404)

    def test_native_requires_controller_and_rejects_untrusted_or_secret_fields(self):
        self.toggle(True)
        event = {"component": "network", "stage": "failed", "code": "transport_failed", "duration_ms": 51,
            "request_id": str(uuid4()), "details": {"route": "voice", "method": "POST", "error_code": -1009,
                                                   "status_code": 503, "retry_count": 0}}
        response = self.batch([event])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["accepted"], 1)
        saved = DiagnosticEvent.objects.get(origin="client")
        self.assertEqual(len(saved.request_id), 64)
        self.assertNotEqual(saved.request_id, event["request_id"])
        rejected = self.client.post(reverse("charm:debug_events"), json.dumps({
            "installation_id": str(self.install), "events": [event]}), content_type="application/json")
        self.assertEqual(rejected.status_code, 403)
        for changed in ({**event, "message": "password=secret"}, {**event, "level": []},
                        {**event, "details": {"error": "raw-error-with-token"}},
                        {**event, "details": {"route": "https://my-home/?token=secret"}},
                        {**event, "component": "agent"}, {**event, "code": "sk-secret"}):
            with self.subTest(changed=changed):
                self.assertEqual(self.batch([event, changed]).status_code, 400)
        self.assertEqual(DiagnosticEvent.objects.filter(origin="client").count(), 1)

    def test_post_csrf_required_for_settings_and_native_ingestion(self):
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.user)
        self.assertEqual(browser.post(reverse("charm:debug_settings"), json.dumps({"enabled": True}),
            content_type="application/json").status_code, 403)
        self.assertEqual(browser.post(reverse("charm:debug_events"), json.dumps({"installation_id": str(self.install),
            "events": [{"component": "app", "stage": "started"}]}), content_type="application/json",
            HTTP_X_CHARM_MATTER_TOKEN=self.token).status_code, 403)

    def test_native_chat_delete_does_not_reject_other_events_in_batch(self):
        self.toggle(True)
        response = self.batch([
            {"component": "voice", "stage": "state_changed", "details": {"phase": "listening"}},
            {"component": "network", "stage": "completed", "duration_ms": 29,
             "details": {"route": "chat", "method": "DELETE", "status_code": 200}},
        ])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["accepted"], 2)
        self.assertEqual(DiagnosticEvent.objects.filter(origin="client").count(), 2)
        self.assertEqual(DiagnosticEvent.objects.get(component="network").details["method"], "DELETE")

    def test_registered_tools_keep_their_names_in_diagnostics(self):
        from .. import agent_memory, automations, deepseek, home_assistant, home_tools, plan_tools, recent_history
        registered = (deepseek.INFORMATION_TOOLS + home_tools.HOME_TOOLS + home_assistant.HA_TOOLS
                      + automations.AUTOMATION_TOOLS + plan_tools.PLAN_TOOLS
                      + [recent_history.HISTORY_TOOL, recent_history.SEARCH_HISTORY_TOOL,
                         recent_history.CONVERSATION_TOOL, recent_history.ACTION_HISTORY_TOOL,
                         agent_memory.MEMORY_TOOL])
        self.toggle(True)
        for tool in registered:
            name = tool["function"]["name"]
            with self.subTest(tool=name):
                self.assertTrue(diagnostics.emit(self.user.pk, "tool", "started", details={"tool": name}))
                self.assertTrue(DiagnosticEvent.objects.filter(component="tool", details__tool=name).exists())

    def test_retention_and_storage_limit_and_bounded_maintenance(self):
        self.toggle(True)
        with patch.object(diagnostics, "MAX_EVENTS", 3):
            for number in range(6):
                self.assertTrue(diagnostics.emit(self.user.pk, "agent", "completed", details={"sequence": number}))
            self.assertEqual(DiagnosticEvent.objects.filter(user=self.user).count(), 3)
            self.assertEqual({row.details["sequence"] for row in DiagnosticEvent.objects.filter(user=self.user)}, {3, 4, 5})
        oldest = DiagnosticEvent.objects.filter(user=self.user).first()
        DiagnosticEvent.objects.filter(pk=oldest.pk).update(created_at=timezone.now() - timedelta(days=8))
        self.assertEqual(len(self.client.get(reverse("charm:debug_events")).json()["events"]), 2)
        with patch.object(diagnostics, "_last_maintenance", 0):
            self.assertEqual(diagnostics.maintenance_tick(), 1)
            self.assertEqual(diagnostics.maintenance_tick(), 0)
        self.assertEqual(DiagnosticEvent.objects.filter(user=self.user).count(), 2)

    def test_debug_failures_do_not_break_action_transaction(self):
        self.toggle(True)
        with transaction.atomic():
            with patch.object(diagnostics.models.DiagnosticSetting.objects, "filter", side_effect=IntegrityError):
                self.assertFalse(diagnostics.emit(self.user.pk, "agent", "started"))
            self.assertTrue(get_user_model().objects.filter(pk=self.user.pk).exists())
            with transaction.atomic():
                transaction.set_rollback(True)
                self.assertFalse(diagnostics.emit(self.user.pk, "agent", "failed"))
        self.assertFalse(connection.needs_rollback)

    def test_real_event_insert_error_rolls_back_only_debug_savepoint(self):
        self.toggle(True)
        existing = DiagnosticEvent.objects.first()
        original_bulk = DiagnosticEvent.objects.bulk_create
        def duplicate_event(_events):
            return original_bulk([DiagnosticEvent(pk=existing.pk, user=self.user, origin="server",
                component="agent", stage="started")])
        with transaction.atomic():
            with patch.object(DiagnosticEvent.objects, "bulk_create", side_effect=duplicate_event):
                self.assertFalse(diagnostics.emit(self.user.pk, "agent", "started"))
            self.assertTrue(get_user_model().objects.filter(pk=self.user.pk).exists())
            Conversation.objects.create(user=self.user, title="Action transaction still usable")
        self.assertEqual(Conversation.objects.filter(user=self.user).count(), 1)
        self.assertEqual(DiagnosticEvent.objects.count(), 1)

    def test_revoked_phone_and_foreign_object_cannot_ingest(self):
        self.toggle(True)
        other_conversation = Conversation.objects.create(user=self.other, title="Foreign object")
        response = self.batch([{"component": "app", "stage": "started",
            "object_type": "conversation", "object_id": str(other_conversation.pk)}])
        self.assertEqual(response.status_code, 400)
        MobileSession.objects.filter(user=self.user).update(revoked_at=timezone.now())
        self.assertEqual(self.batch([{"component": "app", "stage": "started"}]).status_code, 403)
        self.assertFalse(DiagnosticEvent.objects.filter(origin="client").exists())

    def test_batch_and_pagination_bounds(self):
        self.toggle(True)
        self.assertEqual(self.batch([]).status_code, 400)
        self.assertEqual(self.batch([{"component": "app", "stage": "started"}] * 51).status_code, 400)
        for query in ("?limit=0", "?limit=101", "?offset=-1", "?offset=5000"):
            self.assertEqual(self.client.get(reverse("charm:debug_events") + query).status_code, 400)
        self.assertEqual(self.batch([{"component": "voice", "stage": "state_changed",
            "details": {"phase": "listening", "muted": False}}]).status_code, 200)
        page = self.client.get(reverse("charm:debug_events") + "?limit=1").json()
        self.assertEqual(len(page["events"]), 1)
        self.assertEqual(page["next_offset"], 1)
