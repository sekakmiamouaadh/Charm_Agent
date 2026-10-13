"""Private PDF tools never cross an account boundary or invent image content."""
import json
from io import BytesIO
from tempfile import TemporaryDirectory
import subprocess
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from pypdf import PdfWriter

from .. import plan_tools, pdf_isolation
from ..models import Attachment, Conversation, Message


class PlanToolTests(TestCase):
    def setUp(self):
        self.uploads = TemporaryDirectory()
        self.settings = override_settings(CHARM_UPLOAD_ROOT=self.uploads.name)
        self.settings.enable()
        users = get_user_model()
        self.owner = users.objects.create_user("plan-owner")
        self.other = users.objects.create_user("plan-other")
        conversation = Conversation.objects.create(user=self.owner, title="House")
        message = Message.objects.create(conversation=conversation, role="user", text="Review plan")
        writer = PdfWriter()
        writer.add_blank_page(width=300, height=300)
        buffer = BytesIO()
        writer.write(buffer)
        content = buffer.getvalue()
        self.plan = Attachment(message=message, name="ground-floor.pdf", size=len(content), pages=1)
        self.plan.file.save("ground-floor.pdf", ContentFile(content), save=True)

    def tearDown(self):
        self.settings.disable()
        self.uploads.cleanup()

    def test_list_and_read_are_account_scoped(self):
        own = json.loads(plan_tools.list_uploaded_plans(self.owner.pk))
        self.assertEqual(own["items"][0]["plan_id"], str(self.plan.pk))
        self.assertEqual(json.loads(plan_tools.list_uploaded_plans(self.other.pk))["items"], [])
        denied = json.loads(plan_tools.read_uploaded_plan(self.other.pk, str(self.plan.pk)))
        self.assertEqual(denied["error"], "Plan not found for this account.")
        content = json.loads(plan_tools.read_uploaded_plan(self.owner.pk, str(self.plan.pk)))
        self.assertEqual(content["pages"], [{"page": 1, "text": ""}])
        self.assertIn("image-only", content["note"])

    def test_invalid_page_and_identifier_are_rejected(self):
        self.assertIn("Invalid page", plan_tools.read_uploaded_plan(self.owner.pk,
                      str(self.plan.pk), start_page=0))
        self.assertIn("Invalid plan ID", plan_tools.read_uploaded_plan(self.owner.pk, "../etc/passwd"))

    def test_parser_timeout_is_an_error_not_an_unbounded_request(self):
        with patch("apps.charm.pdf_isolation.subprocess.run",
                   side_effect=subprocess.TimeoutExpired("pdf_worker", 5)):
            self.assertIsNone(pdf_isolation.inspect_pdf(b"%PDF-1.7\n"))
            self.assertIn("could not be extracted", plan_tools.read_uploaded_plan(
                self.owner.pk, str(self.plan.pk)))
