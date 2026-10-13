"""A rollback app can enqueue HA commands after additive receipt migrations."""
from datetime import timedelta
from unittest import skipUnless
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.utils import timezone

from ..models import HomeAssistantCommand, HomeAssistantConnection, HomeAssistantEntity


@skipUnless(connection.vendor == "postgresql", "Verify the deployed PostgreSQL column default")
class HomeAssistantRollbackSchemaTests(TestCase):
    def test_pre_observation_app_insert_uses_permanent_postgresql_default(self):
        owner = get_user_model().objects.create_user("rollback-ha-fixture")
        home = HomeAssistantConnection.objects.create(user=owner, installation_id=uuid4(),
            instance_id="rollback-fixture", name="Fictional rollback home")
        entity = HomeAssistantEntity.objects.create(connection=home, entity_id="light.fixture",
            name="Fictional rollback light", domain="light")
        table = HomeAssistantCommand._meta.db_table
        with connection.cursor() as cursor:
            cursor.execute("""SELECT pg_get_expr(defaults.adbin, defaults.adrelid)
                FROM pg_attribute AS columns
                JOIN pg_attrdef AS defaults ON defaults.adrelid = columns.attrelid
                    AND defaults.adnum = columns.attnum
                WHERE columns.attrelid = %s::regclass AND columns.attname = 'observation'""", [table])
            default = cursor.fetchone()
            self.assertIsNotNone(default, "Old app inserts require a permanent database default")
            self.assertIn("{}", default[0])
            identifier, now = uuid4(), timezone.now()
            # These are exactly the command columns known by release a1ddbcb.
            # The old ORM omits every newly added receipt column.
            cursor.execute(f"""INSERT INTO {connection.ops.quote_name(table)}
                (id, entity_id, service, data, status, created_at, expires_at, finished_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, NULL)""",
                [identifier, entity.pk, "turn_on", "{}", "queued", now, now + timedelta(seconds=60)])
        command = HomeAssistantCommand.objects.get(pk=identifier)
        self.assertEqual(command.observation, {})
        self.assertEqual(command.status, "queued")
        self.assertIsNone(command.started_at)
        self.assertIsNone(command.accepted_at)
        self.assertIsNone(command.observed_at)
