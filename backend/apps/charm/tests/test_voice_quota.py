"""Daily voice ledger and authorization tests; every provider operation is mocked."""
import math
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.db import close_old_connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from apps.core.models import RateLimitCounter
from ..live_monitor import HEARTBEAT_KEY

from .. import live, voice_quota as quota
from ..models import VoiceSession
from .test_live import BASE, RESULT, OFFER, SESSIONS

NOW = datetime(2026, 9, 23, 10, tzinfo=UTC)


@override_settings(CHARM_VOICE_DAILY_SECONDS=900, CHARM_VOICE_TIME_ZONE="Asia/Dubai")
class VoiceQuotaTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("voice-customer")
        cls.other = get_user_model().objects.create_user("voice-second")
        cls.admin = get_user_model().objects.create_user("voice-admin", is_superuser=True)

    def setUp(self):
        patcher = patch("apps.charm.voice_quota.timezone.now", return_value=NOW)
        self.now = patcher.start()
        self.addCleanup(patcher.stop)
        RateLimitCounter.objects.create(key=HEARTBEAT_KEY, count=16, expires_at=NOW + timedelta(days=2))

    def activate(self, user=None):
        return quota.activate(quota.reserve(user or self.user), "provider-mocked")

    def assert_denied(self, code, function, *args):
        with self.assertRaises(quota.VoiceQuotaError) as caught:
            function(*args)
        self.assertEqual(caught.exception.code, code)

    def test_default_allowance_and_anonymous_safe_snapshot(self):
        balance = quota.snapshot(self.user)
        self.assertEqual(balance["daily_limit_seconds"], 900)
        self.assertEqual(balance["remaining_seconds"], 900)
        self.assertEqual(balance["timezone"], "Asia/Dubai")
        self.assertEqual(balance["reset_at"], "2026-09-24T00:00:00+04:00")
        self.assertFalse(balance["unlimited"])
        self.assertFalse(balance["active"])
        self.assertFalse(balance["countdown_active"])
        anonymous = quota.snapshot(AnonymousUser())
        self.assertEqual(anonymous["remaining_seconds"], 0)
        self.assertFalse(VoiceSession.objects.exists())
        self.assert_denied("authentication_required", quota.reserve, AnonymousUser())
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        self.assert_denied("authentication_required", quota.reserve, self.user)

    def test_one_900_second_reservation_per_account_and_isolation(self):
        first = quota.reserve(self.user)
        self.assertEqual(first.allocated_seconds, 900)
        self.assertEqual(first.status, "pending")
        self.assertEqual(quota.snapshot(self.user)["remaining_seconds"], 0)
        self.assert_denied("active_session", quota.reserve, self.user)
        second = quota.reserve(self.other)
        self.assertEqual(second.allocated_seconds, 900)
        self.assertNotEqual(first.pk, second.pk)

    @override_settings(CHARM_VOICE_GLOBAL_MONTHLY_SECONDS=900)
    def test_shared_monthly_pool_blocks_other_accounts_before_provider_call(self):
        first = quota.reserve(self.user)
        self.assertEqual(first.allocated_seconds, 900)
        self.assertEqual(quota.snapshot(self.other)["remaining_seconds"], 0)
        self.assert_denied("quota", quota.reserve, self.other)
        self.assertEqual(VoiceSession.objects.count(), 1)
        quota.fail(first)
        self.assertEqual(quota.reserve(self.other).allocated_seconds, 900)

    def test_active_snapshot_uses_provider_floor_and_server_elapsed(self):
        item = self.activate()
        snapshot = quota.snapshot(self.user)
        self.assertEqual(snapshot["used_seconds"], 15)
        self.assertEqual(snapshot["remaining_seconds"], 885)
        self.assertEqual(snapshot["countdown_delay_seconds"], 15)
        self.assertTrue(snapshot["countdown_active"])
        self.now.return_value = NOW + timedelta(seconds=10)
        self.assertEqual(quota.snapshot(self.user)["countdown_delay_seconds"], 5)
        self.now.return_value = NOW + timedelta(seconds=31)
        self.assertEqual(quota.snapshot(self.user)["remaining_seconds"], 869)
        quota.record_usage(item.pk, 40)
        self.assertEqual(quota.snapshot(self.user)["used_seconds"], 40)
        self.assertEqual(quota.snapshot(self.user)["countdown_delay_seconds"], 9)
        self.now.return_value = NOW + timedelta(seconds=1000)
        self.assertEqual(quota.snapshot(self.user)["used_seconds"], 900)
        self.assertEqual(quota.snapshot(self.user)["remaining_seconds"], 0)
        self.assert_denied("active_session", quota.reserve, self.user)

    def test_final_actual_usage_releases_reservation_without_rounding_minutes(self):
        item = self.activate()
        quota.record_usage(item.pk, 32.75, final=True)
        balance = quota.snapshot(self.user)
        self.assertEqual(balance["used_seconds"], 32.75)
        self.assertEqual(balance["remaining_seconds"], 867.25)
        self.assertFalse(balance["active"])
        next_call = quota.reserve(self.user)
        self.assertEqual(next_call.allocated_seconds, 867)

    def test_fifteen_seconds_minimum_and_exhaustion(self):
        item = self.activate()
        quota.record_usage(item.pk, 885, final=True)
        last = quota.reserve(self.user)
        self.assertEqual(last.allocated_seconds, 15)
        quota.activate(last, "last")
        quota.record_usage(last.pk, 15, final=True)
        self.assert_denied("quota", quota.reserve, self.user)
        self.assertEqual(quota.snapshot(self.user)["remaining_seconds"], 0)

    def test_less_than_minimum_does_not_reach_new_session(self):
        item = self.activate()
        quota.record_usage(item.pk, 885.01, final=True)
        self.assert_denied("quota", quota.reserve, self.user)
        self.assertEqual(VoiceSession.objects.filter(user=self.user).count(), 1)

    def test_failed_pending_start_releases_allocation(self):
        item = quota.reserve(self.user)
        quota.fail(item)
        self.assertEqual(quota.snapshot(self.user)["remaining_seconds"], 900)
        self.assertEqual(quota.reserve(self.user).allocated_seconds, 900)
        # A failure helper cannot release an already-open provider call.
        active = self.activate(self.other)
        quota.fail(active)
        active.refresh_from_db()
        self.assertEqual(active.status, "active")

    def test_unconfirmed_conservatively_holds_then_late_final_reconciles(self):
        item = self.activate()
        quota.record_usage(item.pk, 20)
        quota.mark_unconfirmed(item.pk)
        item.refresh_from_db()
        self.assertEqual(item.used_seconds, 20)
        self.assertEqual(item.status, "unconfirmed")
        self.assertEqual(quota.snapshot(self.user)["remaining_seconds"], 0)
        self.assert_denied("quota", quota.reserve, self.user)
        quota.record_usage(item.pk, 30, final=True)
        self.assertEqual(quota.snapshot(self.user)["remaining_seconds"], 870)
        self.assertEqual(quota.reserve(self.user).allocated_seconds, 870)

    def test_stale_pending_marks_unconfirmed_and_does_not_release_budget(self):
        item = quota.reserve(self.user)
        self.now.return_value = NOW + timedelta(seconds=119)
        self.assert_denied("active_session", quota.reserve, self.user)
        self.now.return_value = NOW + timedelta(seconds=121)
        self.assert_denied("quota", quota.reserve, self.user)
        item.refresh_from_db()
        self.assertEqual(item.status, "unconfirmed")
        self.assertEqual(item.used_seconds, 0)
        self.assertEqual(quota.snapshot(self.user)["remaining_seconds"], 0)

    def test_usage_is_finite_bounded_monotonic_and_server_final(self):
        item = self.activate()
        for invalid in (-1, math.nan, math.inf, -math.inf, "30", None, True, 604801):
            with self.subTest(invalid=invalid):
                self.assert_denied("invalid_usage", quota.record_usage, item.pk, invalid)
        quota.record_usage(item.pk, 20)
        quota.record_usage(item.pk, 10)
        item.refresh_from_db()
        self.assertEqual(item.used_seconds, 20)
        # Preserve actual provider usage even if server close latency exceeded allocation.
        quota.record_usage(item.pk, 904.5, final=True)
        quota.record_usage(item.pk, 900, final=True)
        item.refresh_from_db()
        self.assertEqual(item.used_seconds, 904.5)
        self.assertEqual(item.status, "closed")
        self.assertEqual(quota.snapshot(self.user)["remaining_seconds"], 0)
        quota.mark_unconfirmed(item.pk)
        item.refresh_from_db()
        self.assertEqual(item.status, "closed")

    def test_uae_midnight_reset_and_previous_day_live_gate(self):
        self.now.return_value = datetime(2026, 9, 23, 19, 59, tzinfo=UTC)
        item = self.activate()
        self.assertEqual(item.day.isoformat(), "2026-09-23")
        self.now.return_value += timedelta(minutes=2)
        balance = quota.snapshot(self.user)
        self.assertEqual(balance["remaining_seconds"], 900)
        self.assertTrue(balance["active"])
        self.assertFalse(balance["countdown_active"])
        self.assert_denied("active_session", quota.reserve, self.user)
        quota.record_usage(item.pk, 120, final=True)
        self.assertEqual(quota.snapshot(self.user)["used_seconds"], 0)
        self.assertEqual(quota.reserve(self.user).day.isoformat(), "2026-09-24")
        item.refresh_from_db()
        self.assertEqual(item.day.isoformat(), "2026-09-23")

    def test_active_superuser_is_unlimited_and_failed_pending_does_not_block(self):
        first = quota.reserve(self.admin)
        second = quota.reserve(self.admin)
        self.assertIsNone(first.allocated_seconds)
        self.assertIsNone(second.allocated_seconds)
        snapshot = quota.snapshot(self.admin)
        self.assertTrue(snapshot["unlimited"])
        self.assertIsNone(snapshot["daily_limit_seconds"])
        self.assertIsNone(snapshot["remaining_seconds"])
        self.now.return_value += timedelta(minutes=3)
        quota.snapshot(self.admin)
        first.refresh_from_db()
        self.assertEqual(first.status, "failed")
        self.assertIsNone(quota.reserve(self.admin).allocated_seconds)
        self.admin.is_superuser = False
        self.admin.save(update_fields=["is_superuser"])
        self.assert_denied("active_session", quota.reserve, self.admin)

    def test_atomic_capacity_gate_rejects_stale_or_full_monitor(self):
        RateLimitCounter.objects.filter(pk=HEARTBEAT_KEY).update(count=1)
        first = quota.reserve(self.user)
        self.assert_denied("monitor_unavailable", quota.reserve, self.other)
        quota.fail(first)
        RateLimitCounter.objects.filter(pk=HEARTBEAT_KEY).update(expires_at=NOW)
        self.assert_denied("monitor_unavailable", quota.reserve, self.other)
        self.assertIsNone(quota.reserve(self.admin).allocated_seconds)

    def test_close_request_is_user_bound_and_never_trusts_duration(self):
        item = self.activate()
        self.assert_denied("not_found", quota.request_close, self.other, item.pk)
        result = quota.request_close(self.user, item.pk)
        self.assertTrue(result.close_requested)
        self.assertEqual(result.status, "active")
        self.assertEqual(result.used_seconds, 0)


@override_settings(CHARM_VOICE_DAILY_SECONDS=900, CHARM_VOICE_TIME_ZONE="Asia/Dubai",
                   OPENAI_API_KEY="test-private-key", OPENAI_API_KEY_FILE="")
class VoiceAllowanceApiTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("limited-preview-customer")
        cls.other = get_user_model().objects.create_user("other-limited-customer")

    def setUp(self):
        self.client.force_login(self.user)
        # Exercise the normal-account implementation without opening production's
        # current private owner boundary. Separate tests preserve that boundary.
        self.owner_patch = patch("apps.charm.views.is_charm_owner", side_effect=lambda r: r.user.is_authenticated).start()
        self.provider = patch("apps.charm.live.create_session", return_value=RESULT).start()
        self.monitor = patch("apps.charm.live_monitor.monitor_available", return_value=True).start()
        RateLimitCounter.objects.create(key=HEARTBEAT_KEY, count=16, expires_at=timezone.now() + timedelta(minutes=5))
        self.addCleanup(patch.stopall)

    def post(self):
        return self.client.post(SESSIONS, {"sdp": OFFER}, content_type="application/json")

    def test_create_metadata_usage_and_account_bound_close(self):
        response = self.post()
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data["max_duration_seconds"], 900)
        self.assertFalse(data["allowance"]["unlimited"])
        self.assertEqual(data["allowance"]["remaining_seconds"], 885)
        self.assertEqual(data["session"], RESULT["session"])
        usage = self.client.get(BASE + "voice/usage/")
        self.assertEqual(usage.status_code, 200)
        self.assertEqual(usage.json()["active_session"]["usage_id"], data["usage_id"])
        self.assertEqual(usage["Cache-Control"], "private, no-store")
        self.assertEqual(self.post().json()["code"], "active_session")
        self.assertEqual(self.provider.call_count, 1)
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(data["close_url"]).status_code, 404)
        self.assertEqual(self.client.get(BASE + "voice/usage/").json()["allowance"]["remaining_seconds"], 900)
        self.client.force_login(self.user)
        close = self.client.post(data["close_url"], {"seconds": 0, "usage": {"seconds": 0}}, content_type="application/json")
        self.assertEqual(close.status_code, 202)
        item = VoiceSession.objects.get(pk=data["usage_id"])
        self.assertTrue(item.close_requested)
        self.assertEqual(item.status, "active")
        self.assertEqual(item.used_seconds, 0)

    def test_exhaustion_and_monitor_readiness_stop_provider_calls(self):
        self.monitor.return_value = False
        response = self.post()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["code"], "monitor_unavailable")
        self.assertFalse(VoiceSession.objects.exists())
        self.provider.assert_not_called()
        self.monitor.return_value = True
        item = quota.activate(quota.reserve(self.user), "mocked")
        quota.record_usage(item.pk, 900, final=True)
        response = self.post()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()["code"], "quota")
        self.assertEqual(response.json()["allowance"]["remaining_seconds"], 0)
        self.provider.assert_not_called()

    def test_provider_failure_releases_start_and_config_contains_no_secret(self):
        self.provider.side_effect = live.LiveError("credentials")
        self.assertEqual(self.post().status_code, 503)
        self.assertEqual(quota.snapshot(self.user)["remaining_seconds"], 900)
        self.provider.side_effect = None
        self.assertEqual(self.post().status_code, 201)
        config = live.client_config(self.user)
        self.assertEqual(config["usage_url"], BASE + "voice/usage/")
        self.assertNotIn("test-private-key", str(config))

    def test_ambiguous_provider_failures_keep_conservative_hold(self):
        for code in ("connection", "invalid_response", "provider_error"):
            with self.subTest(code=code):
                VoiceSession.objects.all().delete()
                self.provider.side_effect = live.LiveError(code)
                response = self.post()
                self.assertEqual(response.status_code, 502)
                self.assertEqual(quota.snapshot(self.user)["remaining_seconds"], 0)
                item = VoiceSession.objects.get(user=self.user)
                self.assertEqual(item.status, "unconfirmed")
                self.assertEqual(item.used_seconds, 0)
                self.assertEqual(self.post().json()["code"], "quota")

    def test_atomic_readiness_denial_has_503_and_correct_message(self):
        # Advisory check may become stale between checking and acquiring the slot.
        self.monitor.return_value = True
        RateLimitCounter.objects.filter(pk=HEARTBEAT_KEY).update(count=0)
        response = self.post()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["code"], "monitor_unavailable")
        self.assertIn("temporarily unavailable", response.json()["error"])
        self.provider.assert_not_called()


@override_settings(CHARM_VOICE_DAILY_SECONDS=900, CHARM_VOICE_TIME_ZONE="Asia/Dubai")
class VoiceReservationConcurrencyTests(TransactionTestCase):
    def test_separate_connections_cannot_double_reserve(self):
        user = get_user_model().objects.create_user("concurrent-voice")
        RateLimitCounter.objects.create(key=HEARTBEAT_KEY, count=16, expires_at=timezone.now() + timedelta(minutes=5))
        barrier = threading.Barrier(2)

        def attempt():
            close_old_connections()
            account = get_user_model().objects.get(pk=user.pk)
            barrier.wait(timeout=5)
            try:
                return ("created", str(quota.reserve(account).pk))
            except quota.VoiceQuotaError as exc:
                return ("denied", exc.code)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: attempt(), range(2)))
        self.assertEqual(sum(result[0] == "created" for result in results), 1, results)
        self.assertIn(("denied", "active_session"), results)
        self.assertEqual(VoiceSession.objects.filter(user=user, status="pending").count(), 1)

    def test_different_accounts_cannot_race_one_monitor_slot(self):
        users = [get_user_model().objects.create_user(f"slot-user-{i}") for i in range(2)]
        RateLimitCounter.objects.create(key=HEARTBEAT_KEY, count=1, expires_at=timezone.now() + timedelta(minutes=5))
        barrier = threading.Barrier(2)

        def attempt(user_id):
            close_old_connections()
            account = get_user_model().objects.get(pk=user_id)
            barrier.wait(timeout=5)
            try:
                quota.reserve(account)
                return "created"
            except quota.VoiceQuotaError as exc:
                return exc.code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, [user.pk for user in users]))
        self.assertCountEqual(results, ["created", "monitor_unavailable"])
        self.assertEqual(VoiceSession.objects.filter(status="pending").count(), 1)
