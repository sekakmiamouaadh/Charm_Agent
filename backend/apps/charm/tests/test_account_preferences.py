"""Human-only learning, durable corrections, quota, retries and local hydration."""
import json
from datetime import timedelta
from io import StringIO
from unittest.mock import MagicMock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from .. import account_preferences as preferences, agent_memory, deepseek
from ..models import (AccountMemoryCheckpoint, AccountMemoryEvent, AccountPreference,
                      AccountPreferenceExtraction, Conversation, Message, TokenBudget,
                      TokenReservation, VoiceSession, VoiceTurn)


@override_settings(HINDSIGHT_URL="")
class AccountPreferenceTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("learning-owner")
        self.other = get_user_model().objects.create_user("learning-other")
        self.conversation = Conversation.objects.create(user=self.user, title="Fixture learning")
        self.session = VoiceSession.objects.create(user=self.user, day=timezone.localdate())
        access = patch("apps.charm.deepseek.account_access_allowed", return_value=True)
        access.start()
        self.addCleanup(access.stop)

    def message(self, text="Always choose the sole online matching light.", **fields):
        return Message.objects.create(conversation=self.conversation, text=text, **fields)

    def result(self, evidence="Always choose the sole online matching light.", **fields):
        entry = {"key": "target_resolution.light", "category": "target_resolution",
                 "value": "prefer_unique_online_match", "operation": "set", "evidence": evidence, **fields}
        return deepseek.Completion(json.dumps({"preferences": [entry]}), 20, 10)

    def save(self, value="prefer_unique_online_match", **fields):
        return preferences.save_preference(self.user.pk, "target_resolution.light", value,
            evidence="Always choose the sole online matching light.", source_id="explicit-fixture",
            category="target_resolution", **fields)

    def test_human_chat_and_voice_enqueue_locally_but_assistant_and_foreign_sources_do_not(self):
        human = self.message()
        assistant = self.message("I will always choose the online light.", role="assistant")
        with patch("apps.charm.deepseek.complete") as provider:
            self.assertTrue(agent_memory.enqueue_message(human))
            self.assertTrue(agent_memory.enqueue_message(assistant))
            self.assertFalse(preferences.queue_human_source(self.other.pk, "chat_message", human.pk))
            self.assertFalse(preferences.queue_human_source(self.user.pk, "chat_message", assistant.pk))
            self.assertTrue(agent_memory.record_voice_turn(self.user.pk, self.session.pk, "user",
                "Please keep answers brief.", turn_id="human-voice"))
            self.assertTrue(agent_memory.record_voice_turn(self.user.pk, self.session.pk, "assistant",
                "You prefer long answers.", turn_id="assistant-voice"))
            provider.assert_not_called()
        self.assertEqual(AccountPreferenceExtraction.objects.count(), 2)
        self.assertEqual(set(AccountPreferenceExtraction.objects.values_list("source_kind", flat=True)),
                         {"chat_message", "voice_turn"})

    @patch("apps.charm.deepseek.complete")
    def test_semantic_learning_checks_exact_human_evidence_and_accounts_provider_usage(self, provider):
        human = self.message()
        agent_memory.enqueue_message(human)
        provider.return_value = self.result()
        self.assertEqual(preferences.process_learning(limit=1), 1)
        saved = AccountPreference.objects.get(user=self.user)
        self.assertEqual(saved.key, "target_resolution.light")
        self.assertEqual(saved.value, "prefer_unique_online_match")
        self.assertEqual(saved.evidence, human.text)
        self.assertEqual(saved.source_id, str(human.pk))
        self.assertEqual(provider.call_args.kwargs["timeout"], 15)
        reservation = TokenReservation.objects.get()
        self.assertEqual(reservation.status, "settled")
        self.assertEqual(reservation.usage.prompt_tokens, 20)
        self.assertEqual(reservation.usage.completion_tokens, 10)
        self.assertIsNotNone(AccountPreferenceExtraction.objects.get().completed_at)

    @patch("apps.charm.deepseek.complete")
    def test_extractor_context_contains_prior_humans_but_no_assistant_claims(self, provider):
        self.message("Turn on the light.")
        self.message("Assistant-only private invented preference", role="assistant")
        human = self.message("Always use the online one when exactly one matches.")
        agent_memory.enqueue_message(human)
        provider.return_value = self.result(evidence=human.text)
        preferences.process_learning(limit=1)
        payload = json.loads(provider.call_args.args[0][1]["content"])
        self.assertIn("Turn on the light.", payload["previous_human_context"])
        self.assertNotIn("Assistant-only", json.dumps(payload))
        self.assertEqual(payload["latest_human_text"], human.text)

    @patch("apps.charm.deepseek.complete")
    def test_hallucinated_quote_cannot_become_a_preference_and_retries_are_durable(self, provider):
        agent_memory.enqueue_message(self.message("Turn on the light."))
        provider.return_value = self.result(evidence="Always use the online light.")
        self.assertEqual(preferences.process_learning(limit=1), 0)
        self.assertFalse(AccountPreference.objects.exists())
        job = AccountPreferenceExtraction.objects.get()
        self.assertEqual(job.last_error, "invalid_preference_response")
        self.assertIsNone(job.completed_at)
        self.assertGreater(job.next_attempt_at, timezone.now())
        self.assertEqual(TokenReservation.objects.get().status, "settled")

    @patch("apps.charm.deepseek.complete")
    def test_command_only_statement_is_not_saved_when_semantic_extractor_returns_no_preference(self, provider):
        agent_memory.enqueue_message(self.message("Turn on the light now."))
        provider.return_value = deepseek.Completion('{"preferences":[]}', 20, 4)
        self.assertEqual(preferences.process_learning(limit=1), 1)
        self.assertFalse(AccountPreference.objects.exists())

    @patch("apps.charm.deepseek.complete")
    def test_general_human_preference_preserves_natural_language_conditions(self, provider):
        human = self.message("Use Celsius for room temperatures, but Fahrenheit for my oven.")
        agent_memory.enqueue_message(human)
        value = "Use Celsius for room temperatures and Fahrenheit for the oven."
        provider.return_value = self.result(evidence=human.text, key="units.temperature_display",
                                            category="units", value=value)
        self.assertEqual(preferences.process_learning(limit=1), 1)
        saved = AccountPreference.objects.get(user=self.user)
        self.assertEqual(saved.key, "units.temperature_display")
        self.assertEqual(saved.value, value)
        self.assertEqual(saved.evidence, human.text)
        self.assertEqual(json.loads(preferences.preference_context(self.user.pk))[0]["value"], value)

    def test_newer_correction_and_forget_tombstone_block_old_history_resurrection(self):
        old = timezone.now() - timedelta(days=2)
        current = timezone.now() - timedelta(days=1)
        self.assertTrue(self.save(source_at=old))
        self.assertTrue(self.save(value="ask_when_multiple_matches", source_at=current))
        self.assertFalse(self.save(source_at=old + timedelta(hours=1)))
        self.assertTrue(self.save(value=None, active=False, source_at=timezone.now()))
        self.assertFalse(self.save(source_at=current + timedelta(hours=1)))
        self.assertEqual(preferences.preference_records(self.user.pk), [])
        self.assertFalse(AccountPreference.objects.get().active)

    @patch("apps.charm.deepseek.complete")
    def test_newest_human_correction_is_processed_before_older_backfill(self, provider):
        older = self.message("Always choose the sole online matching light.")
        Message.objects.filter(pk=older.pk).update(created_at=timezone.now() - timedelta(days=5))
        latest = self.message("Ask me whenever several lights match.")
        agent_memory.enqueue_message(older)
        agent_memory.enqueue_message(latest)
        provider.return_value = self.result(evidence=latest.text, value="ask_when_multiple_matches")
        self.assertEqual(preferences.process_learning(limit=1), 1)
        self.assertEqual(AccountPreference.objects.get().value, "ask_when_multiple_matches")
        provider.return_value = self.result()
        self.assertEqual(preferences.process_learning(limit=1), 1)
        self.assertEqual(AccountPreference.objects.get().value, "ask_when_multiple_matches")

    def test_profile_is_owner_isolated_immediate_valid_json_and_target_preference_survives_budget(self):
        self.save()
        for index in range(12):
            preferences.save_preference(self.user.pk, f"personal.fixture_{index}", "x" * 350,
                evidence="Fixture personal fact", source_id=f"fixture-{index}")
        with patch("apps.charm.deepseek.complete") as provider:
            text = preferences.preference_context(self.user.pk, max_chars=1800)
            provider.assert_not_called()
        self.assertLessEqual(len(text), 1800)
        self.assertEqual(json.loads(text)[0]["key"], "target_resolution.light")
        self.assertEqual(preferences.preference_context(self.other.pk), "")
        self.assertEqual(preferences.preference_context(self.user.pk, max_chars=0), "")

    def test_redaction_happens_before_source_job_and_profile_persistence(self):
        message = self.message("Keep replies short. password: fixture-secret-value")
        agent_memory.enqueue_message(message)
        self.assertNotIn("fixture-secret-value", AccountPreferenceExtraction.objects.get().text)
        preferences.save_preference(self.user.pk, "communication.style", "password: fixture-secret-value",
            evidence="password: fixture-secret-value", source_id="fixture-secret")
        self.assertNotIn("fixture-secret-value", preferences.preference_context(self.user.pk))
        with self.assertRaises(ValueError):
            preferences.save_preference(self.user.pk, "api_key", "fixture-secret-value",
                evidence="fixture", source_id="fixture-secret")

    @patch("apps.charm.deepseek.complete")
    def test_superseded_voice_revision_never_calls_provider_and_latest_revision_is_queued(self, provider):
        turn = VoiceTurn.objects.create(session=self.session, turn_key="changing-voice", role="user",
                                       text="Always choose the online light.")
        agent_memory.enqueue_voice_turn(turn)
        old = AccountPreferenceExtraction.objects.get()
        turn.text = "Ask whenever several lights match."
        turn.save(update_fields=["text"])
        self.assertEqual(preferences.process_learning(limit=1), 0)
        provider.assert_not_called()
        old.refresh_from_db()
        self.assertEqual(old.last_error, "source_superseded")
        self.assertIsNotNone(old.completed_at)
        latest = AccountPreferenceExtraction.objects.exclude(pk=old.pk).get()
        self.assertEqual(latest.text, turn.text)
        self.assertIsNone(latest.completed_at)

    @patch("apps.charm.deepseek.complete")
    def test_voice_revision_changed_during_provider_is_revalidated_before_apply(self, provider):
        turn = VoiceTurn.objects.create(session=self.session, turn_key="mid-call-voice", role="user",
                                       text="Always choose the sole online matching light.")
        agent_memory.enqueue_voice_turn(turn)
        old = AccountPreferenceExtraction.objects.get()
        def update_source(*args, **kwargs):
            VoiceTurn.objects.filter(pk=turn.pk).update(text="Ask whenever several lights match.")
            return self.result()
        provider.side_effect = update_source
        self.assertEqual(preferences.process_learning(limit=1), 0)
        self.assertFalse(AccountPreference.objects.exists())
        old.refresh_from_db()
        self.assertEqual(old.last_error, "source_superseded")
        self.assertEqual(AccountPreferenceExtraction.objects.filter(completed_at__isnull=True).count(), 1)

    @patch("apps.charm.deepseek.complete")
    def test_malformed_second_preference_rolls_back_entire_learning_application(self, provider):
        human = self.message()
        agent_memory.enqueue_message(human)
        payload = json.loads(self.result().text)
        payload["preferences"].append({**payload["preferences"][0], "key": "api_key"})
        provider.return_value = deepseek.Completion(json.dumps(payload), 20, 10)
        self.assertEqual(preferences.process_learning(limit=1), 0)
        self.assertFalse(AccountPreference.objects.exists())
        self.assertFalse(AccountMemoryEvent.objects.filter(source_kind="account_preference").exists())

    @patch("apps.charm.deepseek.complete")
    def test_length_limited_response_is_not_saved_even_when_json_is_parseable(self, provider):
        agent_memory.enqueue_message(self.message())
        provider.return_value = deepseek.Completion(self.result().text, 20, 10, finish_reason="length")
        self.assertEqual(preferences.process_learning(limit=1), 0)
        self.assertFalse(AccountPreference.objects.exists())
        self.assertEqual(AccountPreferenceExtraction.objects.get().last_error, "invalid_preference_response")

    def test_context_exposes_retraction_so_old_semantic_match_cannot_override_it(self):
        before = timezone.now() - timedelta(seconds=1)
        self.save(source_at=before)
        self.save(value=None, active=False, source_at=timezone.now())
        self.assertEqual(preferences.preference_records(self.user.pk), [])
        context = json.loads(preferences.preference_context(self.user.pk))
        self.assertFalse(context[0]["active"])
        self.assertEqual(context[0]["key"], "target_resolution.light")

    def test_human_correction_remains_in_short_context_despite_newer_command_spam(self):
        from ..models import AccountMemoryContext
        human = self.message("I now prefer teal curtains in the office.")
        agent_memory.enqueue_message(human)
        foreign = Conversation.objects.create(user=self.other, title="Foreign fixture")
        Message.objects.create(conversation=foreign, text="Foreign private correction")
        for index in range(30):
            AccountMemoryEvent.objects.create(user=self.user, source_kind="ha_command",
                source_id=f"fixture-{index}", revision="a" * 64, content="Newer command receipt metadata " * 20)
        snapshot = AccountMemoryContext.objects.create(user=self.user, text="Older preference reference " * 100)
        context = agent_memory.context_for_turn(self.user.pk, "", max_chars=1800)
        self.assertIn("I now prefer teal curtains", context)
        self.assertIn(human.created_at.isoformat(), context)
        self.assertIn("Generic historical Hindsight cache", context)
        self.assertIn(snapshot.refreshed_at.isoformat(), context)
        self.assertNotIn("Foreign private", context)
        self.assertLessEqual(len(context), 1800)

    @patch("apps.charm.deepseek.complete")
    def test_quota_exhaustion_does_not_call_provider_or_drop_learning_job(self, provider):
        TokenBudget.objects.create(user=self.user, monthly_cap=10)
        agent_memory.enqueue_message(self.message())
        self.assertEqual(preferences.process_learning(limit=1), 0)
        provider.assert_not_called()
        self.assertEqual(AccountPreferenceExtraction.objects.get().last_error, "quota")
        self.assertIsNone(AccountPreferenceExtraction.objects.get().completed_at)

    @patch("apps.charm.account_preferences._extract")
    def test_old_worker_cannot_apply_or_finish_replaced_lease(self, extractor):
        agent_memory.enqueue_message(self.message())
        replacement = uuid4()
        def replace(job):
            AccountPreferenceExtraction.objects.filter(pk=job.pk).update(lease_token=replacement)
            return [{"key": "target_resolution.light", "value": "prefer_unique_online_match",
                     "category": "target_resolution", "operation": "set", "evidence": job.text}]
        extractor.side_effect = replace
        self.assertEqual(preferences.process_learning(limit=1), 0)
        self.assertFalse(AccountPreference.objects.exists())
        job = AccountPreferenceExtraction.objects.get()
        self.assertEqual(job.lease_token, replacement)
        self.assertIsNone(job.completed_at)

    def test_reconciliation_repairs_source_enqueue_failure_and_profile_hindsight_outbox_failure(self):
        human = self.message()
        VoiceTurn.objects.create(session=self.session, turn_key="fixture-human", role="user", text="Keep replies brief.")
        VoiceTurn.objects.create(session=self.session, turn_key="fixture-assistant", role="assistant", text="Invented fact")
        with patch("apps.charm.account_preferences.enqueue_preference", return_value=False):
            self.assertTrue(self.save())
        self.assertEqual(AccountPreference.objects.count(), 1)
        self.assertFalse(AccountMemoryEvent.objects.filter(source_kind="account_preference").exists())
        preferences.reconcile_learning_sources(limit=10)
        self.assertEqual(AccountPreferenceExtraction.objects.count(), 2)
        self.assertTrue(AccountPreferenceExtraction.objects.filter(source_id=str(human.pk)).exists())
        self.assertTrue(AccountMemoryEvent.objects.filter(source_kind="account_preference").exists())

    @patch("apps.charm.account_preferences.process_learning", return_value=0)
    @patch("apps.charm.management.commands.run_account_memory.close_old_connections")
    def test_learning_worker_has_independent_health_and_never_waits_for_hindsight(self, cleanup, processor):
        with patch("apps.charm.management.commands.run_account_memory.process_pending_memory") as indexer:
            output = StringIO()
            call_command("run_account_memory", learning_only=True, once=True, stdout=output)
            processor.assert_called_once()
            indexer.assert_not_called()
        self.assertTrue(AccountMemoryCheckpoint.objects.filter(source_kind="learning_health").exists())
        call_command("run_account_memory", learning_only=True, healthcheck=True, stdout=StringIO())
        AccountMemoryCheckpoint.objects.filter(source_kind="learning_health").update(
            last_pk=(timezone.now() - timedelta(minutes=11)).isoformat())
        with self.assertRaises(CommandError):
            call_command("run_account_memory", learning_only=True, healthcheck=True, stdout=StringIO())

    @patch("apps.charm.agent_memory._client")
    def test_human_memory_indexes_before_command_backfill(self, factory):
        command = AccountMemoryEvent.objects.create(user=self.user, source_kind="ha_command",
            source_id="fixture-command", revision="a" * 64, content="older command backlog")
        human = self.message()
        agent_memory.enqueue_message(human)
        client = MagicMock()
        client.retain.return_value.success = True
        factory.return_value = client
        agent_memory._ready.clear()
        self.assertEqual(agent_memory.process_pending_memory(limit=1), 1)
        self.assertIn(human.text, client.retain.call_args.kwargs["content"])
        command.refresh_from_db()
        self.assertIsNone(command.indexed_at)
