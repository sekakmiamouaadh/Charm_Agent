"""Private install/launch contract, without microphone access or provider calls."""
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from PIL import Image

BASE = "/design-preview/charm/"


@override_settings(CHARM_OWNER_USERNAME="app-owner", DEEPSEEK_API_KEY="", DEEPSEEK_API_KEY_FILE="",
                   OPENAI_API_KEY="", OPENAI_API_KEY_FILE="")
class PrivateHomeAgentAppTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user("app-owner", is_superuser=True, is_staff=True)
        cls.other_admin = users.create_user("other-admin", is_superuser=True, is_staff=True)
        cls.staff = users.create_user("staff", is_staff=True)
        cls.customer = users.create_user("customer")

    def setUp(self):
        self.provider = patch("apps.charm.live.create_session").start()
        self.addCleanup(patch.stopall)
        self.addCleanup(self.provider.assert_not_called)

    def assert_private(self, response):
        self.assertEqual(response.headers["X-Robots-Tag"], "noindex, nofollow")
        self.assertIn("private", response.headers["Cache-Control"])
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_anonymous_entry_uses_localized_login_and_fixed_safe_next(self):
        for prefix in ("", "/ar"):
            entry = prefix + BASE + "app/"
            response = self.client.get(entry + "?next=https://example.invalid/")
            self.assertEqual(response.status_code, 302)
            self.assert_private(response)
            target = urlsplit(response.url)
            self.assertEqual(target.path, prefix + "/account/login/")
            self.assertEqual(parse_qs(target.query), {"next": [entry]})
            self.assertEqual(self.client.get(response.url).status_code, 200)
            self.assertEqual(self.client.get(entry + "manifest.webmanifest").status_code, 404)

    def test_only_configured_superuser_can_open_entry_and_manifest(self):
        for user in (self.customer, self.staff, self.other_admin):
            self.client.force_login(user)
            for prefix in ("", "/ar"):
                for suffix in ("app/", "app/manifest.webmanifest"):
                    with self.subTest(user=user.username, locale=prefix, path=suffix):
                        self.assertEqual(self.client.get(prefix + BASE + suffix).status_code, 404)
        self.owner.is_superuser = False
        self.owner.save(update_fields=["is_superuser"])
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(BASE + "app/").status_code, 404)
        self.assertEqual(self.client.get(BASE + "app/manifest.webmanifest").status_code, 404)

    @override_settings(DEBUG=True)
    def test_local_development_does_not_bypass_owner_access(self):
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(BASE + "app/").status_code, 404)
        self.assertEqual(self.client.get(BASE + "app/manifest.webmanifest").status_code, 404)

    def test_installed_entry_rechecks_authentication_and_preserves_locale(self):
        self.client.force_login(self.owner)
        for prefix in ("", "/ar"):
            entry = prefix + BASE + "app/"
            response = self.client.get(entry)
            self.assertRedirects(response, prefix + BASE + "?mode=home", fetch_redirect_response=False)
            self.assert_private(response)
            page = self.client.get(response.url)
            self.assertContains(page, "data-agent-open")
            self.assertContains(page, "data-voice-preview")
            self.assert_private(page)
        self.client.logout()
        self.assertEqual(self.client.get(BASE + "app/").status_code, 302)
        self.assertEqual(self.client.get(BASE).status_code, 404)

    def test_manifest_identity_scope_and_launch_contract_both_languages(self):
        self.client.force_login(self.owner)
        for prefix, locale in (("", "en"), ("/ar", "ar")):
            response = self.client.get(prefix + BASE + "app/manifest.webmanifest")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Content-Type"], "application/manifest+json")
            self.assert_private(response)
            data = response.json()
            self.assertEqual(data["id"], "/charm-home-agent")
            self.assertEqual(data["scope"], "/")
            self.assertEqual(data["start_url"], prefix + BASE + "app/")
            self.assertEqual(data["name"], "Charm Home Agent")
            self.assertEqual(data["display"], "standalone")
            self.assertEqual(data["lang"], locale)
            self.assertEqual(data["dir"], "rtl" if locale == "ar" else "ltr")
            self.assertEqual([i["sizes"] for i in data["icons"]], ["192x192", "512x512"])
            self.assertTrue(all(i["src"].startswith("/static/home_designs/v5/app/") for i in data["icons"]))
            self.assertNotIn("app-owner", response.content.decode())

    def test_install_metadata_is_only_in_private_preview_and_keeps_scripts(self):
        self.client.force_login(self.owner)
        for prefix in ("", "/ar"):
            page = self.client.get(prefix + BASE)
            self.assertContains(page, f'rel="manifest" href="{prefix}{BASE}app/manifest.webmanifest" crossorigin="use-credentials"')
            self.assertContains(page, 'name="apple-mobile-web-app-capable" content="yes"')
            self.assertContains(page, 'sizes="180x180"')
            self.assertContains(page, "voice-particles.js")
            self.assertContains(page, "voice-preview.js")
            self.assertRedirects(self.client.get(prefix + "/"), prefix + BASE, fetch_redirect_response=False)
        self.client.logout()
        for prefix in ("", "/ar"):
            self.assertNotContains(self.client.get(prefix + "/charm/"), 'rel="manifest"')

    def test_app_routes_are_read_only(self):
        self.client.force_login(self.owner)
        for suffix in ("app/", "app/manifest.webmanifest"):
            self.assertEqual(self.client.post(BASE + suffix).status_code, 405)

    def test_real_brand_pngs_have_expected_sizes_and_maskable_padding(self):
        folder = Path(settings.FRONTEND_DIR) / "static/home_designs/v5/app"
        for name, size in (("icon-192.png", 192), ("icon-512.png", 512), ("apple-touch-icon.png", 180)):
            with Image.open(folder / name) as image:
                self.assertEqual(image.size, (size, size))
                self.assertEqual(image.format, "PNG")
                rgba = image.convert("RGBA")
                self.assertEqual(rgba.getpixel((0, 0)), (10, 10, 10, 255))
                colors = []
                for y in range(size):
                    for x in range(size):
                        red, green, blue, alpha = rgba.getpixel((x, y))
                        self.assertEqual(alpha, 255)
                        if red > 35:
                            colors.append((red, green, blue))
                            self.assertLess(((x-size/2)**2+(y-size/2)**2)**.5, size*.4)
                self.assertGreater(len(colors), 100)
                self.assertTrue(any(red > green > blue for red, green, blue in colors))
