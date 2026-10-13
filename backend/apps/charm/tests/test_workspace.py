from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from pypdf import PdfWriter

from ..models import Attachment, Conversation, Message

BASE = "/design-preview/charm/"


def pdf(name="ground-floor.pdf", pages=1, password=None):
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=600, height=800)
    if password:
        writer.encrypt(password)
    data = BytesIO()
    writer.write(data)
    return SimpleUploadedFile(name, data.getvalue(), content_type="application/pdf")


@override_settings(DEBUG=True, DEEPSEEK_API_KEY="", DEEPSEEK_API_KEY_FILE="")
class CharmWorkspaceTests(TestCase):
    def setUp(self):
        # These tests exercise the underlying conversation and quota behavior;
        # the public/owner access boundary is tested separately below.
        owner_override = patch("apps.charm.views.has_charm_access", return_value=True)
        owner_override.start()
        self.addCleanup(owner_override.stop)
        self.files = TemporaryDirectory()
        self.addCleanup(self.files.cleanup)
        field = Attachment._meta.get_field("file")
        original = field.storage
        field.storage = FileSystemStorage(location=self.files.name)
        self.addCleanup(setattr, field, "storage", original)

    def create_project(self, client=None, **data):
        return (client or self.client).post(BASE + "conversations/", {"message": "My villa lighting", **data})

    def test_localized_workspace_and_standalone_entry(self):
        response = self.client.get('/ar/design-preview/charm/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'dir="rtl"')
        self.assertRedirects(self.client.get('/'), BASE, fetch_redirect_response=False)

    def test_message_upload_persists_and_does_not_fabricate_analysis_or_quotes(self):
        response = self.create_project(plans=pdf())
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data["reply_status"], "not_connected")
        self.assertEqual([item["role"] for item in data["messages"]], ["user"])
        self.assertEqual(data["messages"][0]["attachments"][0]["pages"], 1)
        restored = self.client.get(data["url"]).json()
        self.assertEqual(restored, data)
        self.assertEqual(self.client.get(BASE + "conversations/").json()["conversations"][0]["id"], data["id"])
        self.assertEqual(self.client.post(data["messages_url"], {"message": "Three bedrooms"}).status_code, 201)
        self.assertEqual(Message.objects.count(), 2)

    def test_other_sessions_cannot_read_change_or_download_a_project(self):
        data = self.create_project(plans=pdf()).json()
        other = Client()
        self.assertEqual(other.get(BASE + "conversations/").json()["conversations"], [])
        for url in [data["url"], data["messages"][0]["attachments"][0]["url"]]:
            self.assertEqual(other.get(url).status_code, 404)
        self.assertEqual(other.delete(data["url"]).status_code, 404)
        self.assertEqual(other.post(data["messages_url"], {"message": "overwrite"}).status_code, 404)
        self.assertEqual(Conversation.objects.count(), 1)

    def test_archive_moves_chat_out_of_recent_and_can_be_restored(self):
        item = self.create_project().json()
        path = item["url"]
        archived = self.client.patch(path, '{"archived": true}', content_type="application/json")
        self.assertEqual(archived.status_code, 200)
        self.assertIsNotNone(archived.json()["archived_at"])
        self.assertEqual(self.client.get(BASE + "conversations/").json()["conversations"], [])
        self.assertEqual(self.client.get(BASE + "conversations/?archived=1").json()["conversations"][0]["id"], item["id"])
        self.assertEqual(self.client.get(path).status_code, 200)
        self.assertEqual(self.client.patch(path, '{"archived": false}', content_type="application/json").status_code, 200)
        self.assertEqual(self.client.get(BASE + "conversations/").json()["conversations"][0]["id"], item["id"])

    def test_private_download_and_deleting_project_removes_file(self):
        data = self.create_project(plans=pdf()).json()
        path = Path(Attachment.objects.get().file.path)
        self.assertTrue(path.is_file())
        response = self.client.get(data["messages"][0]["attachments"][0]["url"])
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn("attachment;", response["Content-Disposition"])
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertTrue(b"".join(response.streaming_content).startswith(b"%PDF-"))
        self.assertEqual(self.client.delete(data["url"]).status_code, 200)
        self.assertFalse(path.exists())
        self.assertFalse(Attachment.objects.exists())

    def test_rejects_invalid_encrypted_overlong_and_oversized_plans_atomically(self):
        for upload in [SimpleUploadedFile("plan.pdf", b"<html>bad</html>"), pdf(password="secret"), pdf(pages=51),
                       pdf(name="plan.txt"), SimpleUploadedFile("huge.pdf", b"%PDF-" + b"x" * (10 * 1024 * 1024))]:
            with self.subTest(name=upload.name, size=upload.size):
                self.assertIn(self.create_project(plans=upload).status_code, (400, 413))
        self.assertIn(self.create_project(plans=[pdf(), pdf(), pdf(), pdf()]).status_code, (400, 413))
        self.assertFalse(Conversation.objects.exists())
        self.assertFalse(Attachment.objects.exists())
        self.assertEqual(list(Path(self.files.name).rglob("*.pdf")), [])

    def test_empty_and_overlong_messages_are_rejected(self):
        self.assertEqual(self.client.post(BASE + "conversations/", {}).status_code, 400)
        self.assertEqual(self.create_project(message="x" * 5001).status_code, 400)
        self.assertFalse(Message.objects.exists())

    def test_storage_is_rechecked_after_another_save_during_pdf_validation(self):
        from .. import views

        first = self.create_project(plans=pdf()).json()
        upload = pdf()
        cap = Attachment.objects.get().size + upload.size
        validate = views.validate_plan

        def competing_save(plan):
            # Another request commits after admission checks but before this
            # request reaches its persistence transaction.
            with patch("apps.charm.views.validate_plan", side_effect=validate):
                self.assertEqual(self.create_project(plans=pdf()).status_code, 201)
            return validate(plan)

        with patch("apps.charm.views.MAX_STORED_BYTES", cap), patch(
                "apps.charm.views.validate_plan", side_effect=competing_save):
            response = self.client.post(first["messages_url"], {"message": "More plans", "plans": upload})
        self.assertEqual(response.status_code, 413)
        self.assertEqual(Attachment.objects.count(), 2)
        self.assertEqual(sum(Attachment.objects.values_list("size", flat=True)), cap)
        self.assertEqual(len(list(Path(self.files.name).rglob("*.pdf"))), 2)

    def test_project_limit_is_rechecked_after_pdf_validation(self):
        from .. import views

        first = self.create_project().json()
        scope = Conversation.objects.get(pk=first["id"])
        Conversation.objects.bulk_create([
            Conversation(guest_token=scope.guest_token, title=f"Project {n}") for n in range(48)
        ])
        validate = views.validate_plan

        def competing_save(plan):
            self.assertEqual(self.create_project().status_code, 201)
            return validate(plan)

        with patch("apps.charm.views.validate_plan", side_effect=competing_save):
            response = self.create_project(plans=pdf())
        self.assertEqual(response.status_code, 429)
        self.assertEqual(Conversation.objects.count(), 50)
        self.assertFalse(Attachment.objects.exists())

    def test_message_limit_is_rechecked_after_pdf_validation(self):
        from .. import views

        first = self.create_project().json()
        item = Conversation.objects.get(pk=first["id"])
        Message.objects.bulk_create([Message(conversation=item, text="Earlier") for _ in range(198)])
        validate = views.validate_plan

        def competing_save(plan):
            self.assertEqual(self.client.post(first["messages_url"], {"message": "Other tab"}).status_code, 201)
            return validate(plan)

        with patch("apps.charm.views.validate_plan", side_effect=competing_save):
            response = self.client.post(first["messages_url"], {"message": "More plans", "plans": pdf()})
        self.assertEqual(response.status_code, 429)
        self.assertEqual(item.messages.count(), 200)
        self.assertFalse(Attachment.objects.exists())

    def test_csrf_required_for_mutations(self):
        browser = Client(enforce_csrf_checks=True)
        self.assertEqual(self.create_project(browser).status_code, 403)
        browser.get(BASE)
        token = browser.cookies["csrftoken"].value
        response = browser.post(BASE + "conversations/", {"message": "Hello"}, HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(browser.delete(response.json()["url"]).status_code, 403)
        self.assertEqual(browser.delete(response.json()["url"], HTTP_X_CSRFTOKEN=token).status_code, 200)

    def test_sign_in_claims_only_own_guest_project_and_logout_hides_it(self):
        own = self.create_project().json()
        stranger = self.create_project(Client()).json()
        user = get_user_model().objects.create_user(username="customer", password="test")
        self.client.force_login(user)
        self.assertEqual(self.client.get(own["url"]).status_code, 200)
        self.assertEqual(self.client.get(stranger["url"]).status_code, 404)
        self.assertEqual(Conversation.objects.get(pk=own["id"]).user, user)
        another_device = Client()
        another_device.force_login(user)
        self.assertEqual(another_device.get(own["url"]).status_code, 200)
        self.client.logout()
        self.assertEqual(self.client.get(own["url"]).status_code, 404)


@override_settings(CHARM_OWNER_USERNAME="mouaadh", DEEPSEEK_API_KEY="", DEEPSEEK_API_KEY_FILE="")
class CharmAccessTests(TestCase):
    def test_public_page_and_all_private_endpoints_are_owner_only(self):
        owner = get_user_model().objects.create_superuser(username="mouaadh", email="owner@example.com", password="test")
        other_superuser = get_user_model().objects.create_superuser(username="another-admin", email="another@example.com", password="test")
        staff = get_user_model().objects.create_user(username="staff", is_staff=True)
        customer = get_user_model().objects.create_user(username="customer")
        for user in (None, customer, staff, other_superuser):
            with self.subTest(user=getattr(user, "username", "visitor")):
                self.client.logout()
                if user:
                    self.client.force_login(user)
                self.assertContains(self.client.get("/charm/"), "Charm is coming to your home.")
                self.assertContains(self.client.get("/ar/charm/"), "Charm قادم إلى منزلك.")
                for path in (BASE, "/ar" + BASE, BASE + "usage/", BASE + "conversations/"):
                    self.assertEqual(self.client.get(path).status_code, 404)
                self.assertEqual(self.client.post(BASE + "conversations/", {"message": "hello"}).status_code, 404)
        self.client.force_login(owner)
        self.assertRedirects(self.client.get("/charm/"), BASE, fetch_redirect_response=False)
        self.assertRedirects(self.client.get("/ar/charm/"), "/ar" + BASE, fetch_redirect_response=False)
        self.assertContains(self.client.get(BASE), "data-chat-app")
        self.assertEqual(self.client.get(BASE + "usage/").status_code, 200)

    @override_settings(DEBUG=True)
    def test_local_development_does_not_bypass_owner_login(self):
        self.assertEqual(self.client.get(BASE).status_code, 404)

    def test_verified_customer_gets_private_home_agent_but_unverified_does_not(self):
        from apps.accounts.models import BetaEnrollment
        from django.utils import timezone

        customer = get_user_model().objects.create_user(
            username="customer@example.com", email="customer@example.com")
        enrollment = BetaEnrollment.objects.create(user=customer, email=customer.email)
        self.client.force_login(customer)
        self.assertEqual(self.client.get(BASE).status_code, 404)
        self.assertEqual(self.client.get(BASE + "voice/usage/").status_code, 404)
        enrollment.verified_at = timezone.now()
        enrollment.save(update_fields=["verified_at"])
        self.assertRedirects(self.client.get("/charm/"), BASE, fetch_redirect_response=False)
        self.assertEqual(self.client.get(BASE).status_code, 200)
        response = self.client.get(BASE + "voice/usage/")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["allowance"]["unlimited"])
        self.assertEqual(response.json()["allowance"]["daily_limit_seconds"], 900)
        customer.email = "changed@example.com"
        customer.save(update_fields=["email"])
        self.assertEqual(self.client.get(BASE).status_code, 404)
