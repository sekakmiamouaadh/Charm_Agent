"""
Accounts: sign up, log in, log out, their rate limits, and the header and
Charm panel that lead to them.
"""

from django.contrib.auth import get_user_model
from django.test import Client
from django.core.cache import cache
from django.test import TestCase, override_settings

User = get_user_model()

PASSWORD = "a-long-and-unusual-passphrase"


def signup_data(**overrides):
    data = {
        "first_name": "Layla",
        "last_name": "Haddad",
        "email": "Layla@Example.com",
        "password1": PASSWORD,
        "password2": PASSWORD,
    }
    data.update(overrides)
    return data


class AccountTestCase(TestCase):
    def setUp(self):
        # The rate limits count in the cache, which outlives each test's
        # database transaction. Without this, attempts would pile up across the
        # suite and unrelated tests would start being refused.
        cache.clear()

    def assertSignedIn(self, user):
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)

    def assertSignedOut(self):
        self.assertNotIn("_auth_user_id", self.client.session)


class SignUpTests(AccountTestCase):
    def test_app_signup_requires_csrf_and_unlocks_only_after_email_confirmation(self):
        from django.core import signing
        from apps.accounts.models import BetaEnrollment

        app = Client(enforce_csrf_checks=True)
        app.get("/account/signup/")
        self.assertEqual(app.post("/account/signup/", signup_data(),
                                  HTTP_ACCEPT="application/json").status_code, 403)
        response = app.post("/account/signup/", signup_data(),
                            HTTP_ACCEPT="application/json",
                            HTTP_X_CSRFTOKEN=app.cookies["csrftoken"].value)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(app.get("/design-preview/charm/voice/usage/").status_code, 404)
        enrollment = BetaEnrollment.objects.get(email="layla@example.com")
        token = signing.dumps({"user": enrollment.user_id, "email": enrollment.email}, salt="beta-email")
        verify_path = f"/account/verify/{token}/"
        app.get(verify_path)
        self.assertEqual(app.post(verify_path,
                                  HTTP_X_CSRFTOKEN=app.cookies["csrftoken"].value).status_code, 200)
        allowance = app.get("/design-preview/charm/voice/usage/")
        self.assertEqual(allowance.status_code, 200)
        self.assertFalse(allowance.json()["allowance"]["unlimited"])

    def test_app_signup_returns_validation_and_confirmation_without_leaking_password(self):
        invalid = self.client.post("/account/signup/", signup_data(password2="wrong"),
                                   HTTP_ACCEPT="application/json")
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("password2", invalid.json()["errors"])
        self.assertNotIn(PASSWORD, invalid.content.decode())

        response = self.client.post("/account/signup/", signup_data(),
                                    HTTP_ACCEPT="application/json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["email"], "layla@example.com")
        self.assertTrue(response.json()["verification_required"])
        self.assertSignedIn(User.objects.get())
        self.assertEqual(self.client.get("/design-preview/charm/voice/usage/").status_code, 404)

    def test_signing_up_creates_a_signed_in_account_keyed_on_the_lowercased_email(self):
        response = self.client.post("/account/signup/", signup_data())

        self.assertRedirects(response, "/", fetch_redirect_response=False)
        user = User.objects.get()
        self.assertEqual(user.email, "layla@example.com")
        self.assertEqual(user.username, "layla@example.com")
        self.assertEqual(user.get_full_name(), "Layla Haddad")
        self.assertTrue(user.check_password(PASSWORD))
        self.assertFalse(user.is_staff)
        self.assertSignedIn(user)

    def test_an_address_already_in_use_is_refused_whatever_its_case(self):
        User.objects.create_user("someone", "layla@example.com", PASSWORD)

        response = self.client.post("/account/signup/", signup_data(email="LAYLA@example.COM"))

        self.assertContains(response, "An account already uses this email address.")
        self.assertEqual(User.objects.count(), 1)

    def test_mismatched_and_weak_passwords_are_refused(self):
        response = self.client.post("/account/signup/", signup_data(password2="something-else-entirely"))
        self.assertContains(response, "The two passwords do not match.")

        response = self.client.post("/account/signup/", signup_data(password1="12345678", password2="12345678"))
        self.assertContains(response, 'aria-invalid="true"')

        self.assertFalse(User.objects.exists())

    def test_errors_are_wired_to_their_fields_for_screen_readers(self):
        response = self.client.post("/account/signup/", signup_data(first_name=""))
        # Django points aria-describedby at `<id>_error`; the template must
        # render the message under that id or the link goes nowhere.
        self.assertContains(response, 'aria-describedby="id_first_name_error"')
        self.assertContains(response, 'id="id_first_name_error"')
        self.assertContains(response, 'id="id_password1_helptext"')

    def test_the_return_address_is_followed_but_only_within_this_site(self):
        response = self.client.post("/account/signup/?next=/quote/", signup_data())
        self.assertRedirects(response, "/quote/", fetch_redirect_response=False)

        self.client.logout()
        response = self.client.post(
            "/account/signup/?next=https://elsewhere.example/", signup_data(email="other@example.com")
        )
        self.assertRedirects(response, "/", fetch_redirect_response=False)

    def test_the_honeypot_pretends_to_succeed_and_creates_nothing(self):
        response = self.client.post("/account/signup/", signup_data(company_website="https://spam.example"))

        self.assertEqual(response.status_code, 302)
        self.assertFalse(User.objects.exists())
        self.assertSignedOut()

    def test_a_signed_in_visitor_is_sent_on_rather_than_shown_the_form(self):
        self.client.force_login(User.objects.create_user("layla@example.com", "layla@example.com", PASSWORD))
        self.assertRedirects(self.client.get("/account/signup/"), "/", fetch_redirect_response=False)

    def test_arabic_sign_up_stays_in_arabic(self):
        self.assertContains(self.client.get("/ar/account/signup/"), 'lang="ar"')
        response = self.client.post("/ar/account/signup/", signup_data())
        self.assertRedirects(response, "/ar/", fetch_redirect_response=False)

    @override_settings(ACCOUNT_SIGNUP_IP_LIMIT=2)
    def test_account_creation_is_rate_limited_per_address(self):
        for n in range(2):
            self.client.post("/account/signup/", signup_data(email=f"person{n}@example.com"))
            self.client.logout()

        response = self.client.post("/account/signup/", signup_data(email="third@example.com"))

        self.assertEqual(response.status_code, 429)
        self.assertIn("Retry-After", response)
        self.assertContains(response, "Several accounts have already been created", status_code=429)
        # What they typed survives, so trying again later is not starting over.
        self.assertContains(response, 'value="third@example.com"', status_code=429)
        self.assertEqual(User.objects.count(), 2)

    @override_settings(ACCOUNT_SIGNUP_IP_LIMIT=1)
    def test_submissions_that_fail_validation_do_not_count_towards_the_limit(self):
        for _ in range(3):
            self.client.post("/account/signup/", signup_data(password2="does-not-match-at-all"))

        response = self.client.post("/account/signup/", signup_data())

        self.assertRedirects(response, "/", fetch_redirect_response=False)


class LogInTests(AccountTestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            "layla@example.com", "layla@example.com", PASSWORD, first_name="Layla"
        )

    def attempt(self, password, email="layla@example.com", path="/account/login/"):
        return self.client.post(path, {"username": email, "password": password})

    def test_logging_in_by_email_ignores_case_and_returns_to_the_page(self):
        response = self.attempt(PASSWORD, email=" LAYLA@example.com ", path="/account/login/?next=/quote/")

        self.assertRedirects(response, "/quote/", fetch_redirect_response=False)
        self.assertSignedIn(self.user)

    def test_a_wrong_password_is_explained_without_saying_which_part_was_wrong(self):
        response = self.attempt("not-the-password")

        self.assertContains(response, "That email address and password do not match an account.")
        self.assertSignedOut()

    def test_the_page_keeps_this_sites_settings_rather_than_djangos_site(self):
        """`LoginView` sets `site` to Django's site, which would blank the header, footer and title."""
        from apps.core.models import SiteSettings

        response = self.client.get("/account/login/")

        self.assertIsInstance(response.context["site"], SiteSettings)
        self.assertEqual(response.content.decode().count("<h1"), 1)

    @override_settings(ACCOUNT_LOGIN_ACCOUNT_LIMIT=3, ACCOUNT_LOGIN_IP_LIMIT=100)
    def test_repeated_failures_lock_the_account_before_the_password_is_checked(self):
        for _ in range(3):
            self.attempt("not-the-password")

        # Even the right password is refused now, and nothing on the page
        # reveals whether it was right.
        response = self.attempt(PASSWORD)

        self.assertEqual(response.status_code, 429)
        self.assertIn("Retry-After", response)
        self.assertContains(response, "too many attempts", status_code=429)
        self.assertNotContains(response, "do not match an account", status_code=429)
        self.assertSignedOut()

    @override_settings(ACCOUNT_LOGIN_ACCOUNT_LIMIT=100, ACCOUNT_LOGIN_IP_LIMIT=3)
    def test_failures_across_many_accounts_lock_the_address(self):
        for n in range(3):
            self.attempt("not-the-password", email=f"guess{n}@example.com")

        self.assertEqual(self.attempt(PASSWORD).status_code, 429)

    @override_settings(ACCOUNT_LOGIN_ACCOUNT_LIMIT=100, ACCOUNT_LOGIN_IP_LIMIT=1)
    def test_blocked_address_does_not_allocate_counters_for_more_account_names(self):
        from apps.accounts import throttle
        from apps.core import rate_limits
        self.attempt("wrong", email="first@example.com")
        self.assertEqual(self.attempt("wrong", email="second@example.com").status_code, 429)
        self.assertEqual(rate_limits.count(throttle._account_key("second@example.com")), 0)

    @override_settings(ACCOUNT_LOGIN_ACCOUNT_LIMIT=3, ACCOUNT_LOGIN_IP_LIMIT=100)
    def test_a_successful_log_in_clears_the_accounts_earlier_failures(self):
        for _ in range(2):
            self.attempt("not-the-password")
        self.attempt(PASSWORD)
        self.client.logout()
        for _ in range(2):
            self.attempt("not-the-password")

        self.assertEqual(self.attempt(PASSWORD).status_code, 302)

    @override_settings(ACCOUNT_LOGIN_ACCOUNT_LIMIT=3, ACCOUNT_LOGIN_IP_LIMIT=100)
    def test_blank_submissions_are_not_counted_as_failures(self):
        for _ in range(5):
            self.attempt("")

        self.assertEqual(self.attempt(PASSWORD).status_code, 302)


class LogOutTests(AccountTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(User.objects.create_user("layla@example.com", "layla@example.com", PASSWORD))

    def test_log_out_is_a_post_that_returns_to_the_page(self):
        self.assertEqual(self.client.get("/account/logout/").status_code, 405)

        response = self.client.post("/account/logout/", {"next": "/quote/"})

        self.assertRedirects(response, "/quote/", fetch_redirect_response=False)
        self.assertSignedOut()

    def test_log_out_never_tries_to_render_a_logged_out_page(self):
        # Django renders `registration/logged_out.html` when the target is the
        # log-out address itself, and this site has no such template.
        response = self.client.post("/account/logout/", {"next": "/account/logout/"})
        self.assertRedirects(response, "/", fetch_redirect_response=False)
