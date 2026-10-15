"""Persisted procedures must never turn an already-off TV on or invent success."""
import json
import hashlib
from concurrent.futures import ThreadPoolExecutor
from unittest import skipUnless
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, TransactionTestCase
from django.db import connection, connections
from django.utils import timezone

from .. import automations, deepseek, home_assistant as ha, home_skills as skills
from ..models import Automation, AutomationEvent, HomeAssistantCommand, HomeAssistantConnection, HomeAssistantEntity, HomeSkill, HomeSkillUse


class SkillFixtures:
    def setUp(self):
        self.user = get_user_model().objects.create_user('skill-owner', email='skill@example.com')
        self.other = get_user_model().objects.create_user('skill-other', email='other@example.com')
        now = timezone.now()
        self.connection = HomeAssistantConnection.objects.create(user=self.user, installation_id=uuid4(), instance_id='fixture', last_seen_at=now,
            services={'remote': {'send_command': {'target': {'entity': [{'domain': 'remote'}]}, 'fields': {'command': {'required': True}}}}})
        self.tv = HomeAssistantEntity.objects.create(connection=self.connection, entity_id='media_player.tv', domain='media_player', name='TV', state='off', observed_at=now)
        self.remote = HomeAssistantEntity.objects.create(connection=self.connection, entity_id='remote.tv', domain='remote', name='TV remote', state='on', observed_at=now)
        self.recipe = {'name': 'TV power', 'description': 'Use the power key once when the reported state differs.', 'state_entity_id': str(self.tv.pk), 'state_key': 'state',
            'actions': {value: {'entity_id': str(self.remote.pk), 'service': 'send_command', 'data': {'command': 'KEY_POWER'}} for value in ('on', 'off')}}
        self.skill = self.learn()

    def learn(self):
        result = json.loads(skills.run_tool(self.user.pk, 'learn_home_skill', self.recipe))
        self.assertEqual(result['status'], 'learned', result)
        return HomeSkill.objects.get(pk=result['id'])

    def queue(self, value='on', **kwargs):
        return skills.queue_use(self.user.pk, {'skill_id': str(self.skill.pk), 'value': value}, **kwargs)

    def accepted(self, use):
        use.command.status = 'accepted'
        use.command.started_at = timezone.now()
        use.command.accepted_at = timezone.now()
        use.command.save()

    def report(self, state, **kwargs):
        with patch('apps.charm.home_assistant._publish_states'):
            ha.apply_states(self.connection, {'batch_id': str(uuid4()), 'states': [{'entity_id': self.tv.entity_id, 'state': state, 'attributes': {}, 'age_seconds': 0, **kwargs}]})


class HomeSkillTests(SkillFixtures, TestCase):
    def test_already_off_sends_nothing_instead_of_toggling_on(self):
        use = self.queue('off')
        self.assertTrue(use.already_satisfied)
        self.assertEqual(use.status, 'observed')
        self.assertEqual(HomeAssistantCommand.objects.count(), 0)
        self.skill.refresh_from_db()
        self.assertEqual(self.skill.successes, 0)  # A no-op is not evidence this recipe works.

    def test_acceptance_alone_never_teaches_success_but_real_state_does_once(self):
        use = self.queue()
        self.accepted(use)
        skills.reconcile(self.user.pk)
        use.refresh_from_db()
        self.assertEqual(use.status, 'pending')
        self.report('on')
        skills.reconcile(self.user.pk)
        use.refresh_from_db(); self.skill.refresh_from_db()
        self.assertEqual(use.status, 'observed')
        self.assertEqual(self.skill.successes, 1)
        self.assertFalse(skills.use_info(use)['physical_completion_verified'])

    def test_state_event_can_arrive_before_service_acknowledgment(self):
        use = self.queue()
        use.command.status = 'started'; use.command.started_at = timezone.now(); use.command.save()
        self.report('on')
        use.refresh_from_db(); self.assertEqual(use.status, 'pending')
        use.command.status = 'accepted'; use.command.accepted_at = timezone.now(); use.command.save()
        skills.reconcile(self.user.pk)
        use.refresh_from_db(); self.assertEqual(use.status, 'observed')

    def test_same_execution_key_returns_original_receipt_after_bridge_offline(self):
        use = self.queue(execution_key='original')
        self.connection.last_seen_at = timezone.now() - timedelta(hours=1); self.connection.save()
        self.assertEqual(self.queue(execution_key='original').pk, use.pk)
        self.assertEqual(HomeAssistantCommand.objects.count(), 1)
        with self.assertRaisesMessage(ValueError, 'identity changed'):
            self.queue('off', execution_key='original')

    def test_no_second_toggle_while_first_action_pending(self):
        self.queue()
        for value in ('on', 'off'):
            with self.assertRaisesMessage(ValueError, 'pending'):
                self.queue(value)
        self.assertEqual(HomeAssistantCommand.objects.count(), 1)

    def test_stale_unknown_or_offline_guard_cannot_toggle(self):
        for state, observed in [('off', timezone.now()-timedelta(minutes=5)), ('unknown', timezone.now()), ('unavailable', timezone.now())]:
            self.tv.state, self.tv.observed_at = state, observed; self.tv.save()
            with self.assertRaisesMessage(ValueError, 'fresh, available'):
                self.queue()
        self.assertEqual(HomeAssistantCommand.objects.count(), 0)

    def test_cross_account_skills_entities_and_result_are_hidden(self):
        use = self.queue()
        for name, arguments in [('use_home_skill', {'skill_id': str(self.skill.pk), 'value': 'off'}), ('get_home_skill_result', {'use_id': str(use.pk)}), ('forget_home_skill', {'skill_id': str(self.skill.pk)}), ('learn_home_skill', self.recipe)]:
            result = json.loads(skills.run_tool(self.other.pk, name, arguments))
            self.assertEqual(result['status'], 'error', name)
        result = json.loads(skills.run_tool(self.other.pk, 'list_home_skills', {}))
        self.assertEqual(result['items'], [])

    def test_failures_learn_once_without_replaying_and_recipe_changes_reset_evidence(self):
        use = self.queue()
        use.command.status = 'uncertain'; use.command.save()
        for _ in range(2): skills.reconcile(self.user.pk)
        self.skill.refresh_from_db(); self.assertEqual(self.skill.failures, 1)
        self.recipe['actions']['on']['data']['command'] = 'A_NEW_KEY'
        self.learn(); self.skill.refresh_from_db()
        self.assertEqual(self.skill.version, 2)
        self.assertEqual(self.skill.failures, 0)
        self.assertEqual(HomeAssistantCommand.objects.count(), 1)

    def test_newer_control_and_late_report_cannot_confirm_old_skill(self):
        use = self.queue(); self.accepted(use)
        HomeAssistantCommand.objects.create(entity=self.remote, service='send_command', data={'command': 'OTHER'}, expires_at=timezone.now()+timedelta(seconds=60))
        self.report('on'); use.refresh_from_db()
        self.assertEqual(use.status, 'pending')
        HomeSkillUse.objects.filter(pk=use.pk).update(expires_at=timezone.now()-timedelta(seconds=1))
        skills.reconcile(self.user.pk); use.refresh_from_db(); self.skill.refresh_from_db()
        self.assertEqual(use.status, 'unconfirmed'); self.assertEqual(self.skill.failures, 1)

    def test_skill_can_be_retrieved_and_disabled_across_conversations(self):
        result = json.loads(skills.run_tool(self.user.pk, 'list_home_skills', {'query': 'TV'}))
        self.assertEqual(result['items'][0]['id'], str(self.skill.pk))
        skills.run_tool(self.user.pk, 'forget_home_skill', {'skill_id': str(self.skill.pk)})
        with self.assertRaisesMessage(ValueError, 'not found'): self.queue()

    def test_automation_uses_state_guard_and_settles_from_target_feedback(self):
        plan, error = automations._validated_actions(self.user.pk, [{'tool': 'use_home_skill', 'skill_id': str(self.skill.pk), 'desired_value': 'off'}])
        self.assertIsNone(error)
        rule = Automation.objects.create(user=self.user, title='Light on -> TV off', trigger='at_time', due_at=timezone.now(), actions=plan)
        automations._execute_registered_actions(rule, timezone.now())
        event = rule.events.get()
        self.assertFalse(event.pending); self.assertEqual(HomeAssistantCommand.objects.count(), 0)
        self.tv.state = 'on'; self.tv.observed_at=timezone.now(); self.tv.save()
        automations._execute_registered_actions(rule, timezone.now())
        event = rule.events.filter(pending=True).get(); use = event.home_skill_use
        self.accepted(use); self.report('off')
        automations.settle_pending_events()
        event.refresh_from_db(); self.assertFalse(event.pending)
        self.assertEqual(event.outcome, 'command_succeeded')

    def test_cancel_automation_cancels_undispatched_skill_command(self):
        rule = Automation.objects.create(user=self.user, title='TV on later', trigger='at_time', due_at=timezone.now(), actions=[{'tool': 'use_home_skill', 'skill_id': str(self.skill.pk), 'desired_value': 'on'}])
        automations._execute_registered_actions(rule, timezone.now())
        self.assertEqual(automations.cancel(self.user.pk, str(rule.pk)), 'Automation cancelled.')
        automations.settle_pending_events()
        self.assertEqual(HomeAssistantCommand.objects.get().status, 'cancelled')
        self.assertFalse(rule.events.get().pending)

    @patch('apps.charm.deepseek.account_access_allowed', return_value=True)
    def test_dispatch_rechecks_guard_and_cancels_toggle_if_state_already_changed(self, access):
        use = self.queue()
        use.command.status = 'sent'; use.command.save()
        self.tv.state = 'on'; self.tv.observed_at = timezone.now(); self.tv.save()
        secret = 'fixture-' + 'x'*50
        self.connection.bridge_token_hash = hashlib.sha256(secret.encode()).hexdigest(); self.connection.save()
        response = Client().post(f'/design-preview/charm/home-assistant/{self.connection.pk}/commands/{use.command_id}/',
            json.dumps({'status': 'started'}), content_type='application/json', HTTP_AUTHORIZATION='Bearer '+secret)
        self.assertEqual(response.status_code, 409)
        use.refresh_from_db(); use.command.refresh_from_db()
        self.assertEqual(use.status, 'observed'); self.assertTrue(use.already_satisfied)
        self.assertEqual(use.command.status, 'cancelled'); self.assertIsNone(use.command.started_at)

    def test_after_deadline_state_is_unconfirmed_not_learned_success(self):
        use = self.queue(); self.accepted(use)
        HomeSkillUse.objects.filter(pk=use.pk).update(expires_at=timezone.now()-timedelta(seconds=1))
        self.report('on'); use.refresh_from_db(); self.skill.refresh_from_db()
        self.assertEqual(use.status, 'unconfirmed'); self.assertEqual(self.skill.successes, 0)

    @patch('apps.charm.deepseek.account_access_allowed', return_value=True)
    def test_agent_executor_routes_skill_tools(self, access):
        result = deepseek.run_agent_tool(self.user.pk, {'function': {'name': 'list_home_skills', 'arguments': '{}'}})
        self.assertEqual(json.loads(result)['items'][0]['id'], str(self.skill.pk))


class HomeSkillTransactionTests(SkillFixtures, TransactionTestCase):
    def test_reconciliation_nullable_command_joins_work_on_postgres(self):
        use = self.queue(); self.accepted(use); self.report('on')
        use.refresh_from_db(); self.assertEqual(use.status, 'observed')

    @skipUnless(connection.vendor == 'postgresql', 'Row-lock concurrency requires PostgreSQL')
    def test_concurrent_requests_queue_only_one_power_toggle(self):
        def submit():
            connections.close_all()
            try:
                return str(self.queue().pk)
            except ValueError:
                return 'blocked'
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: submit(), range(2)))
        self.assertEqual(results.count('blocked'), 1)
        self.assertEqual(HomeAssistantCommand.objects.count(), 1)
