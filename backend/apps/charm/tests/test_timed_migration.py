"""Migration preserves existing reminders, watches and observation records."""
from datetime import timedelta
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone


class TimedMigrationCompatibilityTests(TransactionTestCase):
    before = [("charm", "0013_tokenreservation")]
    after = [("charm", "0014_durable_timed_actions")]

    def setUp(self):
        super().setUp()
        executor = MigrationExecutor(connection)
        self.current_targets = executor.loader.graph.leaf_nodes()
        self.schema_restored = False
        # A setUp failure must not leave the shared test database downgraded.
        self.addCleanup(self.restore_current_schema)
        executor.migrate(self.before)
        self.old_apps = executor.loader.project_state(self.before).apps

    def restore_current_schema(self):
        if not self.schema_restored:
            MigrationExecutor(connection).migrate(self.current_targets)
            self.schema_restored = True

    def tearDown(self):
        try:
            self.restore_current_schema()
        finally:
            super().tearDown()

    def test_existing_plans_commands_and_events_keep_their_meaning(self):
        old = self.old_apps
        try:
            User = old.get_model(settings.AUTH_USER_MODEL)
            user = User.objects.create(**{get_user_model().USERNAME_FIELD: "migration-fixture"})
            due = timezone.now() + timedelta(days=1)
            Reminder = old.get_model("charm", "Automation")
            Device = old.get_model("charm", "HomeDevice")
            Command = old.get_model("charm", "DeviceCommand")
            Entity = old.get_model("charm", "IntegrationEntity")
            Event = old.get_model("charm", "AutomationEvent")
            reminder = Reminder.objects.create(user_id=user.pk, title="Existing reminder",
                trigger="at_time", due_at=due,
                actions=[{"tool": "notify_user", "message": "Existing reminder"}])
            entity = Entity.objects.create(user_id=user.pk, provider="matter",
                external_id="existing-fixture", name="Existing endpoint", kind="switch")
            watch = Reminder.objects.create(user_id=user.pk, title="Existing watch",
                trigger="state_change", entity_id=entity.pk, state_key="matter.6.0",
                match="equals", target_value="false", actions=[])
            device = Device.objects.create(user_id=user.pk, installation_id=uuid4(),
                node_id="123", name="Existing endpoint")
            command = Command.objects.create(device_id=device.pk, action="power", value=1,
                status="accepted", expires_at=due)
            event = Event.objects.create(automation_id=reminder.pk, command_id=command.pk,
                title="Existing action", pending=True, outcome="command_pending")
            MigrationExecutor(connection).migrate(self.after)
            # Verify the exact historic target without loading newer ORM fields.
            migrated = MigrationExecutor(connection).loader.project_state(self.after).apps
            migrated_reminder = migrated.get_model("charm", "Automation").objects.get(pk=reminder.pk)
            self.assertEqual((migrated_reminder.trigger, migrated_reminder.due_at, migrated_reminder.actions),
                             ("at_time", due, reminder.actions))
            self.assertEqual(migrated_reminder.phase, "")
            self.assertIsNone(migrated_reminder.anchor_command_id)
            # Current model classes must only query a current schema. Subsequent
            # migrations add fields to these same rows, including HA receipts.
            self.restore_current_schema()
            from ..models import Automation, AutomationEvent, AutomationExecution, DeviceCommand
            saved = Automation.objects.get(pk=reminder.pk)
            self.assertEqual((saved.trigger, saved.due_at, saved.actions),
                             ("at_time", due, reminder.actions))
            self.assertTrue(saved.enabled)
            self.assertEqual(saved.phase, "")
            self.assertEqual(saved.execution_key, "")
            self.assertIsNone(saved.anchor_command_id)
            self.assertIsNone(saved.timed_device_id)
            preserved = Automation.objects.get(pk=watch.pk)
            self.assertEqual((preserved.trigger, preserved.entity_id, preserved.target_value),
                             ("state_change", entity.pk, "false"))
            self.assertEqual(DeviceCommand.objects.get(pk=command.pk).status, "accepted")
            existing_event = AutomationEvent.objects.get(pk=event.pk)
            self.assertTrue(existing_event.pending)
            self.assertEqual(existing_event.command_id, command.pk)
            self.assertIsNone(existing_event.home_assistant_command_id)
            self.assertEqual(existing_event.outcome, "command_pending")
            self.assertFalse(AutomationExecution.objects.exists())
        finally:
            # Restore the current schema even if a compatibility assertion fails.
            self.restore_current_schema()
