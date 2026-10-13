"""Current account authority is required by already-open agent/voice work."""
from concurrent.futures import Future
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from apps.accounts.models import BetaEnrollment
from . import deepseek, live_monitor
from .models import VoiceSession
from .tests.test_live_monitor import FakeSocket


class AccessRevocationTests(TransactionTestCase):
    # Voice worker boundaries recycle connections. Real committed fixtures
    # preserve that behavior on PostgreSQL without a TestCase outer transaction.
    def account(self, name="revocation"):
        user = get_user_model().objects.create_user(name, email=f"{name}@example.com")
        BetaEnrollment.objects.create(user=user, email=user.email, verified_at=timezone.now())
        return user

    def revoke(self, user, mode):
        if mode == "inactive":
            get_user_model().objects.filter(pk=user.pk).update(is_active=False)
        elif mode == "email":
            get_user_model().objects.filter(pk=user.pk).update(email="changed@example.com")
        else:
            BetaEnrollment.objects.filter(user=user).update(verified_at=None)

    @patch("apps.charm.home_tools.run_home_tool", return_value="[]")
    def test_each_revocation_type_blocks_shared_account_tool_dispatch(self, home):
        call = {"function": {"name": "list_home_devices", "arguments": "{}"}}
        for mode in ("inactive", "email", "enrollment"):
            with self.subTest(mode=mode):
                user = self.account(mode)
                self.assertEqual(deepseek.run_agent_tool(user.pk, call), "[]")
                before = home.call_count
                self.revoke(user, mode)
                with self.assertRaises(deepseek.DeepSeekError):
                    deepseek.run_agent_tool(user.pk, call)
                self.assertEqual(home.call_count, before)

    @patch("apps.charm.live_monitor.memory_writes.submit")
    @patch("apps.charm.live_monitor.deepseek.agent_answer")
    def test_revoked_voice_turn_does_not_call_provider_or_memory(self, answer, memory):
        user = self.account()
        handler = live_monitor.ClientDelegation(user.pk)
        self.revoke(user, "inactive")
        try:
            with self.assertRaises(deepseek.DeepSeekError):
                handler._answer([{"role": "user", "content": "Show my devices"}])
            answer.assert_not_called()
            memory.assert_not_called()
        finally:
            handler.close()

    @patch("apps.charm.live_monitor.memory_writes.submit")
    @patch("apps.charm.home_tools.run_home_tool", return_value="[]")
    @patch("apps.charm.deepseek.stream_completion")
    def test_revocation_during_provider_response_blocks_following_tool(self, provider, home, memory):
        user = self.account()
        handler = live_monitor.ClientDelegation(user.pk)

        def response(*args, **kwargs):
            self.revoke(user, "enrollment")
            yield {"type": "tool_calls", "calls": [{"id": "devices", "type": "function",
                   "function": {"name": "list_home_devices", "arguments": "{}"}}],
                   "usage": (10, 2), "reasoning_content": ""}

        provider.side_effect = [response(), iter([{"type": "complete", "completion":
            deepseek.Completion("Private device data", 10, 2)}])]
        try:
            with self.assertRaises(deepseek.DeepSeekError):
                handler._answer([{"role": "user", "content": "Show my devices"}])
            home.assert_not_called()
            memory.assert_not_called()
        finally:
            handler.close()

    def test_revocation_suppresses_private_answer_waiting_for_delivery(self):
        user = self.account()
        handler = live_monitor.ClientDelegation(user.pk)
        socket = FakeSocket([])
        handler.pending = ("private", 0, 1, None)
        handler.active_run = {"settled": lambda: True, "request_id": "private", "reply_aliases": [], "turn": {"role": "user", "content": "Private question"}}
        handler.active_turn_version = handler.input_turn_version
        handler.active_delegation_version = handler.delegation_version
        handler.future = Future()
        handler.future.set_result(SimpleNamespace(text="PRIVATE-ACCOUNT-ANSWER"))
        self.revoke(user, "email")
        try:
            handler.poll(socket)
            self.assertNotIn("PRIVATE-ACCOUNT-ANSWER", str(socket.sent))
        finally:
            handler.close()

    @override_settings(OPENAI_API_KEY="test-key", OPENAI_API_KEY_FILE="")
    def test_revoked_call_is_closed_while_final_usage_is_still_recorded(self):
        user = self.account()
        row = VoiceSession.objects.create(user=user, day=timezone.now().date(),
            status="active", provider_id="test-session", allocated_seconds=900,
            started_at=timezone.now(), monitor_lease_until=timezone.now() + timedelta(seconds=40))
        lease = live_monitor.Lease(row.pk, row.monitor_lease_until)
        self.revoke(user, "inactive")
        socket = FakeSocket([{"type": "session.closed", "usage": {"seconds": 17}}])
        self.assertEqual(live_monitor.run_session(row.pk, lease=lease,
            connector=lambda *args, **kwargs: socket), "closed")
        self.assertIn({"type": "session.close"}, socket.sent)
        row.refresh_from_db()
        self.assertTrue(row.close_requested)
        self.assertEqual(row.used_seconds, 17)
