"""Real timer deadlines must not move while the model reviews the request."""
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.core.management import call_command, CommandError
from django.test import TestCase, SimpleTestCase
from django.utils import timezone

from .. import automations, deepseek, request_clock
from ..live_monitor import ClientDelegation
from ..models import Automation


class RequestClockTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('timer-clock')
        self.start = timezone.now()
        self.proposal = {'title': 'Five second reminder', 'delay_seconds': 5,
                         'actions': [{'tool': 'notify_user', 'message': 'Timer done'}]}

    def test_delayed_tool_does_not_restart_countdown(self):
        with request_clock.bind(self.start):
            with patch('apps.charm.automations.timezone.now', return_value=self.start + timedelta(seconds=7)):
                data = json.loads(automations.schedule_action(self.user.pk, self.proposal))
        self.assertEqual(data['status'], 'created')
        rule = Automation.objects.get(pk=data['id'])
        self.assertEqual(rule.due_at, self.start + timedelta(seconds=5))
        self.assertEqual(automations.fire_due(now=self.start + timedelta(seconds=7)), 1)
        self.assertEqual(automations.fire_due(now=self.start + timedelta(seconds=8)), 0)

    def test_preview_and_creation_keep_same_anchor(self):
        with request_clock.bind(self.start):
            first, _ = automations._due_time(self.proposal)
            with patch('apps.charm.automations.timezone.now', return_value=self.start + timedelta(seconds=4)):
                second, _ = automations._due_time(self.proposal)
        self.assertEqual(first, second)

    def test_very_late_turn_rejected_and_no_rule_written(self):
        with request_clock.bind(self.start):
            with patch('apps.charm.automations.timezone.now', return_value=self.start + timedelta(seconds=40)):
                data = automations.schedule_action(self.user.pk, self.proposal)
        self.assertIn('deadline passed', data)
        self.assertFalse(Automation.objects.exists())

    def test_absolute_deadline_validation_unchanged(self):
        with request_clock.bind(self.start - timedelta(minutes=1)):
            due, error = automations._due_time({'due_at': (self.start - timedelta(seconds=1)).isoformat()})
        self.assertIsNone(due)
        self.assertIn('future', error)

    def test_retry_keeps_original_deadline_after_it_has_elapsed(self):
        with request_clock.bind(self.start):
            first = json.loads(automations.schedule_action(self.user.pk, self.proposal, 'stable-timer'))
        with request_clock.bind(self.start + timedelta(minutes=2)):
            second = json.loads(automations.schedule_action(self.user.pk, self.proposal, 'stable-timer'))
        self.assertEqual(second['status'], 'already_exists')
        self.assertEqual(first['due_at'], second['due_at'])
        self.assertEqual(Automation.objects.count(), 1)

    def test_clock_without_bound_turn_uses_current_time(self):
        with patch('apps.charm.automations.timezone.now', return_value=self.start):
            due, error = automations._due_time(self.proposal)
        self.assertIsNone(error)
        self.assertEqual(due, self.start + timedelta(seconds=5))


class ClockIsolationTests(SimpleTestCase):
    def test_nested_clock_restored_after_error(self):
        first = timezone.now()
        with request_clock.bind(first):
            with request_clock.bind():
                self.assertEqual(request_clock.current(), first)
            with self.assertRaises(RuntimeError):
                with request_clock.bind(first + timedelta(seconds=2)):
                    raise RuntimeError('test')
            self.assertEqual(request_clock.current(), first)
        self.assertIsNone(request_clock.current())

    def test_thread_has_separate_clock(self):
        with request_clock.bind(timezone.now()):
            with ThreadPoolExecutor(max_workers=1) as worker:
                self.assertIsNone(worker.submit(request_clock.current).result())
        self.assertIsNone(request_clock.current())

    def test_voice_worker_binds_timestamp_without_changing_answer_contract(self):
        clock = timezone.now() - timedelta(seconds=3)
        handler = ClientDelegation(None)
        try:
            with patch.object(handler, '_answer', side_effect=lambda *args: request_clock.current()) as answer:
                self.assertEqual(handler._answer_at([], None, None, 'id', clock), clock)
                answer.assert_called_once_with([], None, None, 'id')
            self.assertIsNone(request_clock.current())
        finally:
            handler.close()

    def test_only_unique_human_fragments_move_voice_anchor(self):
        handler = ClientDelegation(None, dispatch_all_inputs=False)
        first = timezone.now()
        event = {"type": "session.input_transcript.delta", "delta": "In five seconds ",
                 "start_ms": 0, "end_ms": 300}
        try:
            with patch('apps.charm.live_monitor.timezone.now', return_value=first):
                handler.receive(event)
            with patch('apps.charm.live_monitor.timezone.now', return_value=first + timedelta(seconds=1)):
                handler.receive(event)
                self.assertEqual(handler.turns[-1]['received_at'], first)
                handler.receive({**event, 'delta': 'turn off the light', 'start_ms': 300, 'end_ms': 700})
                self.assertEqual(handler.turns[-1]['received_at'], first + timedelta(seconds=1))
            handler.receive({"type": "session.output_transcript.delta", "delta": "Saved", "start_ms": 700, "end_ms": 900})
            self.assertNotIn('received_at', handler.turns[-1])
        finally:
            handler.close()

    def test_agent_turn_cleans_clock_on_provider_failure(self):
        def fail(*args, **kwargs):
            self.assertIsNotNone(request_clock.current())
            raise deepseek.DeepSeekError('unavailable')
        with patch('apps.charm.deepseek._stream_agent_completion', side_effect=fail), \
             patch('apps.charm.deepseek._emit_diagnostic'):
            with self.assertRaises(deepseek.DeepSeekError):
                list(deepseek.stream_agent_completion([], 100))
        self.assertIsNone(request_clock.current())


class SchedulerCadenceTests(SimpleTestCase):
    def tick(self, duration, interval=0.1):
        stop = Mock()
        stop.is_set.side_effect = [False, True]
        with patch('apps.charm.management.commands.run_automations.threading.Event', return_value=stop), \
             patch('apps.charm.management.commands.run_automations.signal.signal'), \
             patch('apps.charm.management.commands.run_automations.close_old_connections'), \
             patch('apps.charm.management.commands.run_automations.fire_due') as fire, \
             patch('apps.charm.management.commands.run_automations.monotonic', side_effect=[0, duration]):
            call_command('run_automations', poll_interval=interval)
        fire.assert_called_once_with()
        return stop.wait.call_args.args[0]

    def test_default_tick_excludes_scan_duration(self):
        self.assertAlmostEqual(self.tick(0.02), 0.08)

    def test_slow_batch_does_not_add_another_poll_interval(self):
        self.assertEqual(self.tick(0.3), 0)

    def test_invalid_poll_intervals_rejected(self):
        for interval in (0, -1, 6, float('nan'), float('inf')):
            with self.subTest(interval=interval), self.assertRaises(CommandError):
                call_command('run_automations', poll_interval=interval)


class FreshScheduleReceiptTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user('receipt-owner')
        self.other = get_user_model().objects.create_user('receipt-other')
        from apps.accounts.models import BetaEnrollment
        self.owner.email = 'receipt-owner@example.com'
        self.owner.save(update_fields=['email'])
        BetaEnrollment.objects.create(user=self.owner, email=self.owner.email, verified_at=timezone.now())
        self.data = json.loads(automations.schedule_action(self.owner.pk, {
            'title': 'Reminder', 'delay_seconds': 5,
            'actions': [{'tool': 'notify_user', 'message': 'Reminder done'}]}))
        self.rule = Automation.objects.get(pk=self.data['id'])
        self.receipt = deepseek.ToolReceipt('schedule_action', json.dumps(self.data), '{}')

    def test_fired_receipt_is_refreshed_without_repeating_execution(self):
        now = self.rule.due_at
        with patch('apps.charm.automations.timezone.now', return_value=now):
            automations.fire_due(now=now)
        receipts = deepseek._refresh_schedule_receipts(self.owner.pk, [self.receipt])
        data = json.loads(receipts[0].result)
        self.assertEqual(data['execution_state'], 'fired')
        self.assertEqual(data['action_outcomes'][0]['outcome'], 'notification')
        self.assertEqual(self.rule.events.count(), 1)
        answer = deepseek._mutation_receipt_answer('', receipts)
        self.assertIn('app inbox', answer)
        self.assertIn('delivery to the phone is unconfirmed', answer)
        self.assertNotIn('schedule remains enabled', answer)

    def test_foreign_plan_cannot_refresh_an_account_receipt(self):
        self.assertIsNone(automations.current_creation_receipt(self.other.pk, self.data['id']))
        self.assertEqual(deepseek._refresh_schedule_receipts(self.other.pk, [self.receipt]), [self.receipt])

    def test_invalid_ids_do_not_raise_or_leak(self):
        for identifier in ('invalid', None, 99):
            self.assertIsNone(automations.current_creation_receipt(self.owner.pk, identifier))

    def test_untrusted_legacy_tuple_is_not_upgraded_to_server_provenance(self):
        receipt = ('schedule_action', json.dumps(self.data))
        self.assertEqual(deepseek._refresh_schedule_receipts(self.owner.pk, [receipt]), [receipt])
