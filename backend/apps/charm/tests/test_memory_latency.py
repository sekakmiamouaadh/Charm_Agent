"""Exact-query recall reuse stays owned, bounded, and invalidates on ingestion."""
import json
from datetime import timedelta
from time import monotonic
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from .. import agent_memory
from ..models import AccountMemoryEvent


@override_settings(HINDSIGHT_URL="")
class MemoryLatencyTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('recall-cache-owner')
        self.other = get_user_model().objects.create_user('recall-cache-other')
        agent_memory._recall_cache.clear()
        agent_memory._refreshing.clear()
        self.query = 'What curtain colour did I choose?'
        self.started_at = timezone.now() - timedelta(seconds=5)

    def cache(self, user=None, query=None, matches=None):
        key = agent_memory._recall_key((user or self.user).pk, query or self.query)
        agent_memory._store_recall(key, ['Human preference: teal curtains'] if matches is None else matches,
                                   started_at=self.started_at)
        return key

    def search(self, user=None, query=None):
        return json.loads(agent_memory.search_memory((user or self.user).pk,
                                                     json.dumps({'query': query or self.query})))

    def indexed(self, user=None, at=None):
        return AccountMemoryEvent.objects.create(user=user or self.user, source_kind='chat_message',
            source_id=str(uuid4()), revision='fixture', content='Human preference changed',
            indexed_at=at or timezone.now())

    @patch.object(agent_memory, '_recall')
    def test_exact_owned_fresh_background_matches_skip_provider_with_honest_provenance(self, provider):
        self.cache()
        result = self.search()
        provider.assert_not_called()
        self.assertEqual(result['source'], 'hindsight_cache')
        self.assertEqual(result['refreshed_at'], self.started_at.isoformat())
        self.assertEqual(result['memories'], ['Human preference: teal curtains'])
        self.assertFalse(result['more_available'])

    @patch.object(agent_memory, '_recall', return_value=['Fresh separate result'])
    def test_cache_does_not_cross_accounts_or_queries(self, provider):
        self.cache()
        for user, query in ((self.other, self.query), (self.user, 'What was my meeting time?')):
            with self.subTest(user=user.pk, query=query):
                self.assertEqual(self.search(user, query)['source'], 'hindsight')
        self.assertEqual(provider.call_count, 2)
        self.assertEqual(provider.call_args_list[0].args, (self.other.pk, self.query))

    @patch.object(agent_memory, '_recall', return_value=['New semantic result'])
    def test_expired_or_unversioned_cache_requires_provider(self, provider):
        key = self.cache()
        cached = agent_memory._recall_cache[key]
        agent_memory._recall_cache[key] = (monotonic() - 121, *cached[1:])
        self.assertEqual(self.search()['source'], 'hindsight')
        agent_memory._recall_cache[key] = (monotonic(), 'Legacy text', 'unknown')
        self.assertEqual(self.search()['source'], 'hindsight')
        self.assertEqual(provider.call_count, 2)

    @patch.object(agent_memory, '_recall', return_value=['New human preference'])
    def test_new_confirmed_own_index_invalidates_even_an_empty_cached_result(self, provider):
        for matches in ([], ['Older human preference']):
            with self.subTest(matches=matches):
                self.cache(matches=matches)
                self.indexed()
                result = self.search()
                self.assertEqual(result['source'], 'hindsight')
                self.assertEqual(result['memories'], ['New human preference'])
        self.assertEqual(provider.call_count, 2)

    @patch.object(agent_memory, '_recall')
    def test_foreign_or_older_index_and_unindexed_work_do_not_invalidate_own_cache(self, provider):
        self.cache()
        self.indexed(user=self.other)
        self.indexed(at=self.started_at - timedelta(seconds=1))
        pending = self.indexed(at=self.started_at - timedelta(seconds=1))
        AccountMemoryEvent.objects.filter(pk=pending.pk).update(indexed_at=None)
        self.assertEqual(self.search()['source'], 'hindsight_cache')
        provider.assert_not_called()

    @patch.object(agent_memory, '_recall')
    def test_index_confirmed_during_provider_call_invalidates_its_later_completed_snapshot(self, provider):
        def recall(user, query):
            self.indexed()
            return ['Snapshot taken before ingestion completed']
        provider.side_effect = recall
        self.assertEqual(self.search()['source'], 'hindsight')
        provider.side_effect = None
        provider.return_value = ['Snapshot includes new ingestion']
        result = self.search()
        self.assertEqual(result['source'], 'hindsight')
        self.assertEqual(provider.call_count, 2)
        self.assertEqual(self.search()['source'], 'hindsight_cache')
        self.assertEqual(provider.call_count, 2)

    @patch.object(agent_memory, 'close_old_connections')
    @patch.object(agent_memory, '_recall', return_value=['Human historical preference'])
    def test_background_hydration_and_explicit_search_share_exact_matches(self, provider, cleanup):
        key = agent_memory._recall_key(self.user.pk, self.query)
        agent_memory._refresh_context(self.user.pk, self.query, key)
        self.assertEqual(self.search()['source'], 'hindsight_cache')
        provider.assert_called_once_with(self.user.pk, self.query, timeout=20)
        self.assertEqual(cleanup.call_count, 2)

    @override_settings(HINDSIGHT_URL="http://fixture-memory.invalid")
    @patch.object(agent_memory, 'Thread')
    @patch.object(agent_memory, '_recall')
    def test_confirmed_index_refreshes_automatic_context_without_foreground_provider(self, provider, thread):
        self.cache()
        self.indexed()
        context = agent_memory.context_for_turn(self.user.pk, self.query)
        self.assertIn('Human preference: teal curtains', context)
        self.assertIn('historical', context.lower())
        thread.return_value.start.assert_called_once()
        provider.assert_not_called()

    @patch.object(agent_memory, '_recall', return_value=['A historical note. ' * 70] * 5)
    def test_long_matches_remain_complete_json_with_explicit_omission(self, provider):
        raw = agent_memory.search_memory(self.user.pk, json.dumps({'query': self.query}))
        self.assertLessEqual(len(raw), 3400)
        result = json.loads(raw)
        self.assertEqual(result['status'], 'ok')
        self.assertTrue(result['more_available'])
        self.assertGreater(len(result['memories']), 0)
        self.assertEqual(self.search()['source'], 'hindsight_cache')

    @patch.object(agent_memory, '_recall', return_value=['Curtains teal.\npassword=fixture-never-return-this'])
    def test_caching_and_search_do_not_reintroduce_credentials(self, provider):
        first = self.search()
        second = self.search()
        for result in (first, second):
            self.assertNotIn('fixture-never-return-this', json.dumps(result))
            self.assertIn('Curtains teal', result['memories'][0])
        provider.assert_called_once()

    @patch.object(agent_memory, '_recall', return_value=None)
    def test_unavailable_provider_is_not_cached_as_a_confirmed_empty_search(self, provider):
        for _ in range(2):
            self.assertEqual(self.search()['status'], 'unavailable')
        self.assertEqual(provider.call_count, 2)
        self.assertFalse(agent_memory._recall_cache)
