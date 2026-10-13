"""Security contract for one-use native refresh credentials."""

from datetime import timedelta
from uuid import uuid4
from hashlib import sha256

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, TestCase
from django.utils import timezone

from .models import BetaEnrollment, MatterController, MobileSession, UsedMobileRefreshToken


class MobileSessionTests(TestCase):
    def test_matter_registration_binds_token_to_session_and_installation(self):
        installation = uuid4()
        response = self.app.post(
            "/account/mobile-session/",
            data='{"matter_installation_id":"' + str(installation) + '"}',
            content_type="application/json",
            HTTP_X_CSRFTOKEN=self.app.cookies["csrftoken"].value,
        )
        self.assertEqual(response.status_code, 201)
        token = response.json()["matter_controller_token"]
        bound = MobileSession.objects.get()
        self.assertEqual(bound.matter_installation_id, installation)
        self.assertEqual(
            MatterController.objects.get(user=self.user, installation_id=installation).token_hash,
            sha256(token.encode()).hexdigest(),
        )
        self.assertNotIn(token, bound.token_hash)

        # Signing in again must prove possession of the original phone's
        # controller credential before replacing its session family.
        second = self.app.post(
            "/account/mobile-session/",
            data='{"matter_installation_id":"' + str(installation) + '"}',
            content_type="application/json",
            HTTP_X_CSRFTOKEN=self.app.cookies["csrftoken"].value,
        )
        self.assertEqual(second.status_code, 409)
        self.assertIsNone(bound.__class__.objects.get(pk=bound.pk).revoked_at)
        second = self.app.post(
            "/account/mobile-session/",
            data='{"matter_installation_id":"' + str(installation) +
                 '","matter_controller_token":"' + token + '"}',
            content_type="application/json",
            HTTP_X_CSRFTOKEN=self.app.cookies["csrftoken"].value,
        )
        self.assertEqual(second.status_code, 201)
        self.assertNotIn("matter_controller_token", second.json())
        self.assertIsNotNone(bound.__class__.objects.get(pk=bound.pk).revoked_at)

    def test_client_pre_saved_matter_secret_survives_a_lost_registration_response(self):
        installation = uuid4()
        token = "client-saved-" + "x" * 48
        data = ('{"matter_installation_id":"' + str(installation) +
                '","matter_controller_token":"' + token + '"}')
        first = self.app.post(
            "/account/mobile-session/", data=data, content_type="application/json",
            HTTP_X_CSRFTOKEN=self.app.cookies["csrftoken"].value,
        )
        self.assertEqual(first.status_code, 201)
        self.assertNotIn("matter_controller_token", first.json())
        self.assertEqual(
            MatterController.objects.get(installation_id=installation).token_hash,
            sha256(token.encode()).hexdigest(),
        )
        retry = self.app.post(
            "/account/mobile-session/", data=data, content_type="application/json",
            HTTP_X_CSRFTOKEN=self.app.cookies["csrftoken"].value,
        )
        self.assertEqual(retry.status_code, 201)
        self.assertEqual(MatterController.objects.filter(installation_id=installation).count(), 1)

    def test_registration_and_refresh_history_have_hard_caps(self):
        from .mobile_sessions import MAX_ACTIVE_SESSIONS, MAX_REFRESH_ROTATIONS
        now = timezone.now()
        MobileSession.objects.bulk_create([
            MobileSession(user=self.user, token_hash=sha256(str(n).encode()).hexdigest(),
                          auth_hash=self.user.get_session_auth_hash(), last_used_at=now,
                          expires_at=now + timedelta(days=90))
            for n in range(MAX_ACTIVE_SESSIONS)
        ])
        self.assertEqual(self.post("/account/mobile-session/").status_code, 429)
        installation = uuid4()
        full = self.app.post(
            "/account/mobile-session/",
            data='{"matter_installation_id":"' + str(installation) + '"}',
            content_type="application/json",
            HTTP_X_CSRFTOKEN=self.app.cookies["csrftoken"].value,
        )
        self.assertEqual(full.status_code, 429)
        self.assertFalse(MatterController.objects.filter(installation_id=installation).exists())
        MobileSession.objects.all().delete()
        token = self.register()
        MobileSession.objects.update(refresh_count=MAX_REFRESH_ROTATIONS)
        self.assertEqual(self.post("/account/mobile-session/refresh/", token).status_code, 401)
        self.assertIsNotNone(MobileSession.objects.get().revoked_at)

    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(
            "phone@example.com", "phone@example.com", "a-long-and-unusual-passphrase",
        )
        BetaEnrollment.objects.create(
            user=self.user, email=self.user.email, verified_at=timezone.now(),
        )
        self.app = Client(enforce_csrf_checks=True)
        self.app.force_login(self.user)
        self.app.get("/design-preview/charm/")

    def post(self, path, token=None, *, app=None):
        client = app or self.app
        data = "{}" if token is None else '{"refresh_token":"' + token + '"}'
        headers = {}
        if path == "/account/mobile-session/":
            headers["HTTP_X_CSRFTOKEN"] = client.cookies["csrftoken"].value
        return client.post(path, data=data, content_type="application/json", **headers)

    def register(self):
        response = self.post("/account/mobile-session/")
        self.assertEqual(response.status_code, 201)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(self.app.session.get_expiry_age() // 60, 60)
        self.assertEqual(self.app.cookies["sessionid"]["max-age"], 3600)
        return response.json()["refresh_token"]

    def test_registration_requires_verified_account_and_csrf(self):
        other = Client(enforce_csrf_checks=True)
        other.force_login(self.user)
        self.assertEqual(other.post(
            "/account/mobile-session/", data="{}", content_type="application/json",
        ).status_code, 403)
        BetaEnrollment.objects.filter(user=self.user).update(verified_at=None)
        self.assertEqual(self.post("/account/mobile-session/").status_code, 403)
        self.assertFalse(MobileSession.objects.exists())

    def test_refresh_rotates_token_and_invalidates_old_access_cookie(self):
        first = self.register()
        old_cookie = self.app.cookies["sessionid"].value
        response = self.post("/account/mobile-session/refresh/", first)
        self.assertEqual(response.status_code, 200)
        second = response.json()["refresh_token"]
        self.assertNotEqual(first, second)
        self.assertEqual(UsedMobileRefreshToken.objects.count(), 1)
        self.assertEqual(self.app.get("/design-preview/charm/voice/usage/").status_code, 200)
        old_app = Client()
        old_app.cookies["sessionid"] = old_cookie
        self.assertEqual(old_app.get("/design-preview/charm/voice/usage/").status_code, 404)

    def test_reuse_revokes_family_and_current_access_cookie(self):
        first = self.register()
        second = self.post("/account/mobile-session/refresh/", first).json()["refresh_token"]
        self.assertEqual(self.post("/account/mobile-session/refresh/", first).status_code, 401)
        self.assertIsNotNone(MobileSession.objects.get().revoked_at)
        self.assertEqual(self.post("/account/mobile-session/refresh/", second).status_code, 401)
        self.assertEqual(self.app.get("/design-preview/charm/voice/usage/").status_code, 404)

    def test_random_token_cannot_revoke_a_valid_family(self):
        first = self.register()
        fake = first.split(".")[0] + "." + "A" * 64
        self.assertEqual(self.post("/account/mobile-session/refresh/", fake).status_code, 401)
        self.assertEqual(self.post("/account/mobile-session/refresh/", first).status_code, 200)

    def test_older_consumed_token_is_still_detected(self):
        first = self.register()
        second = self.post("/account/mobile-session/refresh/", first).json()["refresh_token"]
        third = self.post("/account/mobile-session/refresh/", second).json()["refresh_token"]
        self.assertEqual(UsedMobileRefreshToken.objects.count(), 2)
        self.assertEqual(self.post("/account/mobile-session/refresh/", first).status_code, 401)
        self.assertEqual(self.post("/account/mobile-session/refresh/", third).status_code, 401)

    def test_absolute_and_idle_limits_are_enforced(self):
        token = self.register()
        MobileSession.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.post("/account/mobile-session/refresh/", token).status_code, 401)
        self.assertIsNotNone(MobileSession.objects.get().revoked_at)

        self.app.force_login(self.user)
        self.app.get("/design-preview/charm/")
        second = self.register()
        MobileSession.objects.filter(revoked_at__isnull=True).update(
            last_used_at=timezone.now() - timedelta(days=31)
        )
        self.assertEqual(self.post("/account/mobile-session/refresh/", second).status_code, 401)

    def test_losing_verified_access_revokes_refresh(self):
        token = self.register()
        BetaEnrollment.objects.filter(user=self.user).update(verified_at=None)
        self.assertEqual(self.post("/account/mobile-session/refresh/", token).status_code, 401)
        self.assertIsNotNone(MobileSession.objects.get().revoked_at)

    def test_password_change_invalidates_refresh_and_access(self):
        token = self.register()
        self.user.set_password("another-long-and-unusual-passphrase")
        self.user.save()
        self.assertEqual(self.post("/account/mobile-session/refresh/", token).status_code, 401)
        self.assertIsNotNone(MobileSession.objects.get().revoked_at)
        self.assertEqual(self.app.get("/design-preview/charm/voice/usage/").status_code, 404)

    def test_revoke_invalidates_refresh_and_access(self):
        token = self.register()
        self.assertEqual(self.post("/account/mobile-session/revoke/", token).status_code, 200)
        self.assertEqual(self.post("/account/mobile-session/refresh/", token).status_code, 401)
        self.assertEqual(self.app.get("/design-preview/charm/voice/usage/").status_code, 404)

    def test_signing_back_in_after_revoke_restores_chat_and_voice_access(self):
        first = self.register()
        self.assertEqual(self.post("/account/mobile-session/revoke/", first).status_code, 200)

        self.app.get("/account/login/")
        login = self.app.post(
            "/account/login/",
            {"username": self.user.email, "password": "a-long-and-unusual-passphrase",
             "next": "/design-preview/charm/"},
            HTTP_X_CSRFTOKEN=self.app.cookies["csrftoken"].value,
        )
        self.assertEqual(login.status_code, 302)
        self.assertEqual(self.app.get("/design-preview/charm/voice/usage/").status_code, 200)

        self.app.get("/design-preview/charm/")
        second = self.register()
        self.assertNotEqual(first, second)
        voice = self.app.post(
            "/design-preview/charm/voice/sessions/", data="{}",
            content_type="application/json",
            HTTP_X_CSRFTOKEN=self.app.cookies["csrftoken"].value,
        )
        self.assertEqual(voice.status_code, 400)  # Authorized; invalid SDP, no provider call.
        message = self.app.post(
            "/design-preview/charm/conversations/", {"message": "Hello again"},
            HTTP_X_CSRFTOKEN=self.app.cookies["csrftoken"].value,
        )
        self.assertEqual(message.status_code, 201)

    def test_regular_logout_also_revokes_the_device_session(self):
        token = self.register()
        response = self.app.post(
            "/account/logout/", data={},
            HTTP_X_CSRFTOKEN=self.app.cookies["csrftoken"].value,
        )
        self.assertEqual(response.status_code, 302)
        self.assertIsNotNone(MobileSession.objects.get().revoked_at)
        self.assertEqual(self.post("/account/mobile-session/refresh/", token).status_code, 401)

    def test_revoking_one_device_does_not_sign_out_another(self):
        first = self.register()
        second_app = Client(enforce_csrf_checks=True)
        second_app.force_login(self.user)
        second_app.get("/design-preview/charm/")
        second = self.post("/account/mobile-session/", app=second_app).json()["refresh_token"]

        self.assertEqual(self.post("/account/mobile-session/revoke/", first).status_code, 200)
        self.assertEqual(self.app.get("/design-preview/charm/voice/usage/").status_code, 404)
        self.assertEqual(second_app.get("/design-preview/charm/voice/usage/").status_code, 200)
        self.assertEqual(self.post("/account/mobile-session/refresh/", second, app=second_app).status_code, 200)
