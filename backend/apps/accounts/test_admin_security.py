from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from apps.core import rate_limits


@override_settings(ACCOUNT_LOGIN_IP_LIMIT=2, ACCOUNT_LOGIN_ACCOUNT_LIMIT=2)
class AdminLoginThrottleTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            "staff-owner", "staff@example.com", "correct-test-password"
        )

    def test_bad_passwords_are_blocked_before_correct_password_is_checked(self):
        for _ in range(2):
            response = self.client.post("/admin/login/", {
                "username": "staff-owner", "password": "incorrect",
            })
            self.assertEqual(response.status_code, 200)
        response = self.client.post("/admin/login/", {
            "username": "staff-owner", "password": "correct-test-password",
        })
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response["Retry-After"], "900")
        self.assertEqual(rate_limits.count("account-throttle:login:ip:127.0.0.1"), 3)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_account_limit_applies_across_client_addresses(self):
        for address in ("198.51.100.10", "198.51.100.11"):
            response = self.client.post("/admin/login/", {
                "username": "STAFF-OWNER", "password": "incorrect",
            }, REMOTE_ADDR=address)
            self.assertEqual(response.status_code, 200)
        response = self.client.post("/admin/login/", {
            "username": "staff-owner", "password": "correct-test-password",
        }, REMOTE_ADDR="198.51.100.12")
        self.assertEqual(response.status_code, 429)

    def test_csrf_rejected_post_does_not_consume_an_attempt(self):
        from django.test import Client

        browser = Client(enforce_csrf_checks=True)
        response = browser.post("/admin/login/", {
            "username": "staff-owner", "password": "incorrect",
        })
        self.assertEqual(response.status_code, 403)
        self.assertEqual(rate_limits.count("account-throttle:login:ip:127.0.0.1"), 0)

    def test_database_counter_outage_refuses_admin_login(self):
        with patch("apps.accounts.admin_security.throttle.rate_limits.bump", side_effect=RuntimeError("unavailable")):
            response = self.client.post("/admin/login/", {
                "username": "staff-owner", "password": "correct-test-password",
            })
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_staff_lockout_cannot_be_bypassed_on_customer_or_arabic_login(self):
        for _ in range(2):
            self.client.post("/admin/login/", {
                "username": "staff-owner", "password": "incorrect",
            })
        for path in ("/account/login/", "/ar/account/login/"):
            response = self.client.post(path, {
                "username": "staff-owner", "password": "correct-test-password",
            })
            self.assertEqual(response.status_code, 429)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_customer_lockout_cannot_be_bypassed_on_admin_login(self):
        for _ in range(2):
            self.client.post("/account/login/", {
                "username": "staff-owner", "password": "incorrect",
            })
        response = self.client.post("/admin/login/", {
            "username": "staff-owner", "password": "correct-test-password",
        })
        self.assertEqual(response.status_code, 429)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_successful_login_with_available_counter(self):
        response = self.client.post("/admin/login/", {
            "username": "staff-owner", "password": "correct-test-password",
        })
        self.assertEqual(response.status_code, 302)
        self.assertIn("_auth_user_id", self.client.session)

    @override_settings(ACCOUNT_LOGIN_IP_LIMIT=100)
    def test_compatible_unicode_names_share_lockout_across_login_routes(self):
        for name, address in (("staff-owner", "198.51.100.10"),
                              ("ｓtaff-owner", "198.51.100.11")):
            self.assertEqual(self.client.post("/admin/login/", {
                "username": name, "password": "incorrect",
            }, REMOTE_ADDR=address).status_code, 200)
        for path in ("/admin/login/", "/account/login/", "/ar/account/login/"):
            with self.subTest(path=path):
                response = self.client.post(path, {
                    "username": "staｆf-owner", "password": "correct-test-password",
                }, REMOTE_ADDR="198.51.100.12")
                self.assertEqual(response.status_code, 429)
                self.assertNotIn("_auth_user_id", self.client.session)

    @override_settings(ACCOUNT_LOGIN_IP_LIMIT=100)
    def test_compatible_unicode_login_still_succeeds_and_clears_same_counter(self):
        from . import throttle

        self.client.post("/admin/login/", {"username": "staff-owner", "password": "incorrect"})
        response = self.client.post("/admin/login/", {
            "username": "ｓｔａｆｆ-owner", "password": "correct-test-password",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(rate_limits.count(throttle._account_key("staff-owner")), 0)
