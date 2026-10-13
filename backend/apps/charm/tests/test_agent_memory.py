"""Durable private history, truthful receipts, retries and nonblocking hydration."""
import json
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from .. import agent_memory
from ..models import (AccountMemoryCheckpoint, AccountMemoryContext, AccountMemoryEvent,
                      Automation, AutomationEvent, Conversation, DeviceCommand, HomeAssistantCommand,
                      HomeAssistantConnection, HomeAssistantDevice, HomeAssistantEntity, HomeDevice,
                      Message, VoiceSession, VoiceTurn)


@override_settings(HINDSIGHT_URL="")
class AccountMemoryTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("memory-owner")
        self.other = get_user_model().objects.create_user("memory-other")
        self.conversation = Conversation.objects.create(user=self.user, title="Private room")
        self.session = VoiceSession.objects.create(user=self.user, day=timezone.localdate())
        self.device = HomeDevice.objects.create(user=self.user, installation_id=uuid4(),
                                                node_id="1234", name="Desk light")
        self.connection = HomeAssistantConnection.objects.create(user=self.user, installation_id=uuid4(),
            instance_id="fixture", name="Home", inventory_hash="a" * 64, last_seen_at=timezone.now())
        self.entity = HomeAssistantEntity.objects.create(connection=self.connection, entity_id="light.desk",
                                                          name="Desk lamp", domain="light")
        agent_memory._ready.clear()
        agent_memory._recall_cache.clear()
        agent_memory._refreshing.clear()

    def memory_client(self):
        client = MagicMock()
        client.__enter__.return_value = client
        client.retain.return_value = SimpleNamespace(success=True)
        return client

    def command(self, **kwargs):
        return DeviceCommand.objects.create(device=self.device, action="power", value=1,
            expires_at=timezone.now() + timedelta(minutes=1), **kwargs)

    def payload(self, kind):
        return json.loads(AccountMemoryEvent.objects.filter(source_kind=kind).latest("created_at").content)

    @patch.object(agent_memory, "_client")
    def test_compatibility_retain_queues_request_without_provider_or_unverified_answer(self, factory):
        self.assertTrue(agent_memory.retain(self.user.pk, "Please turn off the hall light",
                                            "Done, the hall light is off"))
        event = AccountMemoryEvent.objects.get()
        self.assertIn("Please turn off the hall light", event.content)
        self.assertNotIn("Done, the hall light is off", event.content)
        self.assertIn("not proof of completion", event.content)
        factory.assert_not_called()

    def test_chat_keeps_both_roles_as_transcripts_with_explicit_assistant_provenance(self):
        user = Message.objects.create(conversation=self.conversation, text="Remember my office is upstairs")
        reply = Message.objects.create(conversation=self.conversation, role="assistant", text="All lights are off")
        self.assertTrue(agent_memory.enqueue_message(user))
        self.assertTrue(agent_memory.enqueue_message(reply))
        self.assertEqual(AccountMemoryEvent.objects.count(), 2)
        self.assertIn("Unverified assistant transcript", self.payload("chat_message")["provenance"])
        self.assertIn("not action evidence", self.payload("chat_message")["provenance"])

    def test_enqueue_is_idempotent_and_redacts_credentials_before_storage(self):
        message = Message.objects.create(conversation=self.conversation,
            text="Keep lights warm.\nMy password is never-save-this\nBearer fixture-secret-value\napi_key=sk-fixture12345678901234567890")
        self.assertTrue(agent_memory.enqueue_message(message))
        self.assertTrue(agent_memory.enqueue_message(message))
        event = AccountMemoryEvent.objects.get()
        self.assertIn("Keep lights warm", event.content)
        for secret in ("never-save-this", "fixture-secret-value", "sk-fixture"):
            self.assertNotIn(secret, event.content)

    def test_invalid_account_and_guest_have_no_memory_bank_or_events(self):
        for user in (None, 0, -1, True, "../other", "1/../../"):
            self.assertFalse(agent_memory.retain(user, "remember this"))
        guest = Conversation.objects.create(title="Guest", guest_token="private-guest")
        self.assertFalse(agent_memory.enqueue_message(Message.objects.create(conversation=guest, text="guest note")))
        self.assertEqual(AccountMemoryEvent.objects.count(), 0)

    def test_final_voice_turn_is_durable_idempotent_owned_and_redacted(self):
        text = "Please remember blue curtains.\npassword=never-index-this"
        self.assertTrue(agent_memory.record_voice_turn(self.user.pk, self.session.pk, "user", text, turn_id="turn-1"))
        self.assertTrue(agent_memory.record_voice_turn(self.user.pk, self.session.pk, "user", text, turn_id="turn-1"))
        self.assertFalse(agent_memory.record_voice_turn(self.other.pk, self.session.pk, "user", "foreign", turn_id="turn-2"))
        self.assertEqual(VoiceTurn.objects.count(), 1)
        self.assertEqual(AccountMemoryEvent.objects.count(), 1)
        self.assertNotIn("never-index-this", VoiceTurn.objects.get().text)

    def test_amended_voice_turn_creates_a_new_revision_without_duplicate_transcript(self):
        agent_memory.record_voice_turn(self.user.pk, self.session.pk, "assistant", "I will check", turn_id="turn-1")
        agent_memory.record_voice_turn(self.user.pk, self.session.pk, "assistant", "The command is queued", turn_id="turn-1")
        self.assertEqual(VoiceTurn.objects.count(), 1)
        self.assertEqual(VoiceTurn.objects.get().text, "The command is queued")
        self.assertEqual(AccountMemoryEvent.objects.count(), 2)
        self.assertIn("Unverified assistant transcript", self.payload("voice_turn")["provenance"])

    def test_voice_source_survives_outbox_failure_and_is_reconciled_later(self):
        with patch.object(agent_memory, "enqueue_voice_turn", return_value=False):
            self.assertTrue(agent_memory.record_voice_turn(self.user.pk, self.session.pk, "user",
                                                          "Keep my living room warm", turn_id="recover"))
        self.assertEqual(VoiceTurn.objects.get().text, "Keep my living room warm")
        self.assertFalse(AccountMemoryEvent.objects.exists())
        agent_memory.reconcile_memory_sources(limit=10)
        self.assertEqual(AccountMemoryEvent.objects.filter(source_kind="voice_turn").count(), 1)

    def test_full_long_voice_turn_is_split_without_losing_tail(self):
        text = "begin " + ("curtains " * 3300) + " distinctive final words"
        self.assertTrue(agent_memory.record_voice_turn(self.user.pk, self.session.pk, "user", text, turn_id="long"))
        self.assertEqual(VoiceTurn.objects.get().text, text)
        chunks = list(AccountMemoryEvent.objects.order_by("source_id").values_list("content", flat=True))
        self.assertGreater(len(chunks), 1)
        content = json.loads("".join(chunks))
        self.assertEqual(content["text"], text)

    def test_command_acceptance_and_mismatched_observation_never_become_physical_success(self):
        command = self.command(status="accepted", accepted_at=timezone.now())
        agent_memory.enqueue_command(command)
        self.assertFalse(self.payload("device_command")["physical_completion_verified"])
        command.status = "succeeded"
        command.observed_at = timezone.now()
        command.observed_value = 0
        command.save()
        agent_memory.enqueue_command(command)
        self.assertFalse(self.payload("device_command")["physical_completion_verified"])
        command.observed_value = 1
        command.save()
        agent_memory.enqueue_command(command)
        self.assertTrue(self.payload("device_command")["physical_completion_verified"])
        command.observed_at = command.created_at - timedelta(seconds=1)
        command.save()
        agent_memory.enqueue_command(command)
        self.assertFalse(self.payload("device_command")["physical_completion_verified"])

    def test_home_assistant_receipt_preserves_status_and_omits_secret_parameters(self):
        command = HomeAssistantCommand.objects.create(entity=self.entity, service="turn_on", status="accepted",
            data={"brightness": 42, "password": "nope", "nested": {"access_token": "secret"}},
            expires_at=timezone.now() + timedelta(minutes=1))
        agent_memory.enqueue_command(command)
        payload = self.payload("ha_command")
        self.assertEqual(payload["status"], "accepted")
        self.assertFalse(payload["physical_completion_verified"])
        self.assertEqual(payload["parameters"]["brightness"], 42)
        self.assertNotIn("nope", json.dumps(payload))
        self.assertNotIn("access_token", json.dumps(payload))

    def test_automation_plan_and_delivery_outcome_keep_separate_provenance(self):
        plan = Automation.objects.create(user=self.user, title="Tea reminder", trigger="at_time",
                                        due_at=timezone.now(), actions=[{"type": "notify_user"}])
        event = AutomationEvent.objects.create(automation=plan, title=plan.title, offered_at=timezone.now())
        agent_memory.enqueue_automation(plan)
        agent_memory.enqueue_automation_event(event)
        self.assertEqual(self.payload("automation")["phase"], "")
        payload = self.payload("automation_event")
        self.assertEqual(payload["outcome"], "notification")
        self.assertIsNone(payload["notification_scheduled_at"])
        self.assertIn("does not prove", payload["provenance"])

    @patch.object(agent_memory, "_client")
    def test_worker_confirms_indexing_in_own_bank_and_stable_document(self, factory):
        client = self.memory_client()
        factory.return_value = client
        agent_memory.retain(self.user.pk, "I prefer warm light")
        self.assertEqual(agent_memory.process_pending_memory(limit=1), 1)
        event = AccountMemoryEvent.objects.get()
        self.assertIsNotNone(event.indexed_at)
        payload = client.retain.call_args.kwargs
        self.assertEqual(payload["bank_id"], f"charm-user-{self.user.pk}")
        self.assertFalse(payload["retain_async"])
        self.assertEqual(payload["update_mode"], "replace")
        self.assertIn("not completed actions", payload["context"])
        self.assertLess(client.mock_calls.index(next(call for call in client.mock_calls if call[0] == "create_bank")),
                        client.mock_calls.index(next(call for call in client.mock_calls if call[0] == "retain")))

    @patch.object(agent_memory, "_client")
    def test_failure_remains_durable_and_retries_same_document_after_backoff(self, factory):
        client = self.memory_client()
        client.retain.side_effect = [TimeoutError("sensitive provider diagnostics"), SimpleNamespace(success=True)]
        factory.return_value = client
        agent_memory.retain(self.user.pk, "Remember tomorrow's meeting")
        self.assertEqual(agent_memory.process_pending_memory(limit=1), 0)
        event = AccountMemoryEvent.objects.get()
        self.assertIsNone(event.indexed_at)
        self.assertEqual(event.last_error, "TimeoutError")
        self.assertGreater(event.next_attempt_at, timezone.now())
        self.assertEqual(agent_memory.process_pending_memory(limit=1), 0)
        AccountMemoryEvent.objects.update(next_attempt_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(agent_memory.process_pending_memory(limit=1), 1)
        documents = [call.kwargs["document_id"] for call in client.retain.call_args_list]
        self.assertEqual(documents[0], documents[1])
        event.refresh_from_db()
        self.assertEqual(event.attempts, 2)
        self.assertEqual(event.last_error, "")

    @patch.object(agent_memory, "_client")
    def test_unconfirmed_provider_response_is_not_marked_indexed(self, factory):
        client = self.memory_client()
        client.retain.return_value = SimpleNamespace(success=False)
        factory.return_value = client
        agent_memory.retain(self.user.pk, "My office is upstairs")
        self.assertEqual(agent_memory.process_pending_memory(limit=1), 0)
        self.assertIsNone(AccountMemoryEvent.objects.get().indexed_at)

    @patch.object(agent_memory, "_client")
    def test_live_lease_is_skipped_and_expired_lease_is_reclaimed(self, factory):
        factory.return_value = self.memory_client()
        agent_memory.retain(self.user.pk, "Meeting at noon")
        AccountMemoryEvent.objects.update(lease_token=uuid4(), lease_until=timezone.now() + timedelta(minutes=1))
        self.assertEqual(agent_memory.process_pending_memory(limit=1), 0)
        factory.assert_not_called()
        AccountMemoryEvent.objects.update(lease_until=timezone.now() - timedelta(seconds=1))
        self.assertEqual(agent_memory.process_pending_memory(limit=1), 1)

    @patch.object(agent_memory, "_client")
    def test_old_worker_cannot_clear_or_finish_a_replacement_lease(self, factory):
        client = self.memory_client()
        replacement = uuid4()
        def lose_lease(**kwargs):
            AccountMemoryEvent.objects.update(lease_token=replacement, lease_until=timezone.now() + timedelta(minutes=1))
            return SimpleNamespace(success=True)
        client.retain.side_effect = lose_lease
        factory.return_value = client
        agent_memory.retain(self.user.pk, "Remember the appointment")
        self.assertEqual(agent_memory.process_pending_memory(limit=1), 0)
        event = AccountMemoryEvent.objects.get()
        self.assertEqual(event.lease_token, replacement)
        self.assertIsNone(event.indexed_at)

    def test_bounded_reconciliation_backfills_failed_chat_and_revisits_queryset_receipts(self):
        Message.objects.create(conversation=self.conversation, text="Request without an assistant reply")
        command = self.command()
        agent_memory.reconcile_memory_sources(limit=1)
        self.assertEqual(AccountMemoryEvent.objects.filter(source_kind="chat_message").count(), 1)
        DeviceCommand.objects.filter(pk=command.pk).update(status="failed", finished_at=timezone.now())
        # A full cursor page wraps on the next pass, then revisits changed rows.
        agent_memory.reconcile_memory_sources(limit=1)
        agent_memory.reconcile_memory_sources(limit=1)
        self.assertEqual(AccountMemoryEvent.objects.filter(source_kind="device_command").count(), 2)
        self.assertEqual(self.payload("device_command")["status"], "failed")

    @patch.object(agent_memory, "_client")
    def test_inventory_preserves_more_than_forty_identities_and_marks_only_complete_revision(self, factory):
        HomeAssistantDevice.objects.bulk_create([
            HomeAssistantDevice(connection=self.connection, external_id=f"device-{i}", name=f"Device {i}") for i in range(75)])
        HomeAssistantEntity.objects.bulk_create([
            HomeAssistantEntity(connection=self.connection, entity_id=f"sensor.extra_{i}",
                                name=f"Sensor {i}", domain="sensor") for i in range(75)])
        self.assertTrue(agent_memory.queue_home_assistant_inventory(self.connection.pk))
        events = AccountMemoryEvent.objects.filter(source_kind="ha_inventory").order_by("source_id")
        payload = json.loads("".join(events.values_list("content", flat=True)))
        self.assertEqual(len(payload["devices"]), 75)
        self.assertEqual(len(payload["entities"]), 76)
        count = events.count()
        self.connection.last_seen_at = timezone.now()
        self.connection.save()
        agent_memory.queue_home_assistant_inventory(self.connection.pk)
        self.assertEqual(events.count(), count)
        factory.return_value = self.memory_client()
        self.assertEqual(agent_memory.process_pending_memory(limit=1), 1)
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.memory_hash, "")
        agent_memory.process_pending_memory(limit=100)
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.memory_hash, self.connection.inventory_hash)

    @patch.object(agent_memory, "_recall")
    def test_turn_context_is_immediate_private_bounded_and_does_not_call_network(self, provider):
        agent_memory.retain(self.user.pk, "Blue curtains in my office")
        agent_memory.retain(self.other.pk, "Other customer's private note")
        AccountMemoryContext.objects.create(user=self.user, text="Historical preference: warm light")
        AccountMemoryContext.objects.create(user=self.other, text="Other customer's secret")
        context = agent_memory.context_for_turn(self.user.pk, "curtains", max_chars=2000)
        self.assertIn("Blue curtains", context)
        self.assertIn("warm light", context)
        self.assertNotIn("Other customer's", context)
        self.assertLessEqual(len(context), 2000)
        provider.assert_not_called()

    def test_short_startup_context_preserves_new_preference_and_long_hindsight_snapshot(self):
        user_turn = Message.objects.create(conversation=self.conversation,
            text="I now prefer teal curtains in the living room")
        assistant_turn = Message.objects.create(conversation=self.conversation, role="assistant",
            text="Here is a lengthy assistant response. " * 40)
        agent_memory.enqueue_message(user_turn)
        agent_memory.enqueue_message(assistant_turn)
        AccountMemoryContext.objects.create(user=self.user, text="Historical warm light preference. " * 200)
        context = agent_memory.context_for_turn(self.user.pk, "", max_chars=1800)
        self.assertIn("I now prefer teal curtains", context)
        self.assertIn("Historical warm light preference", context)
        self.assertIn("Recent saved account records", context)
        self.assertLessEqual(len(context), 1800)

    @override_settings(HINDSIGHT_URL="http://fixture-memory.invalid")
    @patch.object(agent_memory, "Thread")
    @patch.object(agent_memory, "_recall")
    def test_cold_semantic_refresh_starts_background_work_without_waiting(self, provider, thread):
        agent_memory.retain(self.user.pk, "Recent local preference")
        context = agent_memory.context_for_turn(self.user.pk, "old preference")
        self.assertIn("Recent local preference", context)
        thread.return_value.start.assert_called_once()
        provider.assert_not_called()
        agent_memory.context_for_turn(self.user.pk, "another query")
        self.assertEqual(thread.return_value.start.call_count, 1)

    @patch.object(agent_memory, "close_old_connections")
    @patch.object(agent_memory, "_client")
    def test_background_refresh_can_cache_a_recall_slower_than_the_foreground_deadline(self, factory, _close):
        client = self.memory_client()
        client.recall.return_value = SimpleNamespace(results=[SimpleNamespace(text="Prefer the available light")])

        def bounded_client(*, timeout=5):
            if timeout < 10:
                raise TimeoutError("Slow synthetic recall")
            return client

        factory.side_effect = bounded_client
        self.assertEqual(agent_memory.recall(self.user.pk, "Which light?"), "")
        self.assertFalse(AccountMemoryContext.objects.filter(user=self.user).exists())
        key = agent_memory._recall_key(self.user.pk, "Which light?")
        agent_memory._refreshing.add(self.user.pk)
        agent_memory._refresh_context(self.user.pk, "Which light?", key)
        self.assertEqual(AccountMemoryContext.objects.get(user=self.user).text, "Prefer the available light")
        self.assertNotIn(self.user.pk, agent_memory._refreshing)
        self.assertIn("Prefer the available light", agent_memory.context_for_turn(self.user.pk, "Which light?"))

    def test_healthcheck_requires_recent_durable_worker_heartbeat(self):
        with self.assertRaises(CommandError):
            call_command("run_account_memory", healthcheck=True, stdout=StringIO())
        AccountMemoryCheckpoint.objects.create(source_kind="worker_health", last_pk=timezone.now().isoformat())
        output = StringIO()
        call_command("run_account_memory", healthcheck=True, stdout=output)
        self.assertIn("current", output.getvalue())
        AccountMemoryCheckpoint.objects.filter(source_kind="worker_health").update(
            last_pk=(timezone.now() - timedelta(minutes=11)).isoformat())
        with self.assertRaises(CommandError):
            call_command("run_account_memory", healthcheck=True, stdout=StringIO())

    @patch("apps.charm.management.commands.run_account_memory.close_old_connections")
    @patch.object(agent_memory, "_client", return_value=None)
    def test_worker_once_saves_heartbeat_and_preserves_pending_history_if_unconfigured(self, _, cleanup):
        Message.objects.create(conversation=self.conversation, text="Remember my blue curtains")
        output = StringIO()
        call_command("run_account_memory", once=True, stdout=output)
        self.assertIn("indexed=0", output.getvalue())
        self.assertIn("pending=2", output.getvalue())  # chat plus inventory snapshot
        self.assertTrue(AccountMemoryCheckpoint.objects.filter(source_kind="worker_health").exists())
        self.assertIsNone(AccountMemoryEvent.objects.get(source_kind="chat_message").indexed_at)
        # TestCase owns a transaction. Real worker cleanup correctly closes
        # connections between passes, but must not close this test transaction.
        self.assertEqual(cleanup.call_count, 2)
