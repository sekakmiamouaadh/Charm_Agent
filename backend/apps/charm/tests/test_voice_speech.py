"""Approved voice playback boundaries; no paid provider calls."""
import json
from io import BytesIO
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import BetaEnrollment

from .. import live, voice_speech
from ..models import VoiceReply, VoiceSession


class SpeechSegmentationTests(SimpleTestCase):
    def test_preserves_long_multilingual_reply_and_final_sentence(self):
        text = ('The robot planted a tree. الروبوت يزرع شجرة. 🌴\n' * 140) + 'The garden was finally home.'
        parts = voice_speech.reply_segments(text)
        self.assertGreater(len(parts), 1)
        self.assertEqual(''.join(parts), text)
        self.assertTrue(all(0 < len(part.encode('utf-8')) <= 1800 for part in parts))

    def test_long_unbroken_unicode_splits_without_loss(self):
        text = '🌴' * 1000
        self.assertEqual(''.join(voice_speech.reply_segments(text)), text)

    def test_over_limit_rejected_instead_of_truncated(self):
        self.assertEqual(voice_speech.reply_segments('a' * 16001), [])
        self.assertEqual(voice_speech.reply_segments(' '), [])

    @override_settings(CHARM_LIVE_DELEGATION_MODE='responses')
    def test_controlled_mode_always_uses_client_reasoner(self):
        config = live.session_configuration('en', output_mode='controlled_tts_v1')
        self.assertEqual(config['delegation'], {'type': 'client'})
        self.assertNotIn('session.commentary.append', config['client']['data_channel']['allowed_client_events'])


@override_settings(OPENAI_API_KEY='test-only-key', OPENAI_API_KEY_FILE='')
class SpeechProviderTests(SimpleTestCase):
    @patch('apps.charm.voice_speech.build_opener')
    def test_exact_text_and_bounded_audio_contract(self, opener):
        response = opener.return_value.open.return_value.__enter__.return_value
        response.status = 200
        response.headers = {'Content-Type': 'audio/mpeg'}
        response.read.side_effect = BytesIO(b'ID3audio').read
        self.assertEqual(voice_speech.synthesize('This is the exact reply.'), b'ID3audio')
        request = opener.return_value.open.call_args.args[0]
        self.assertEqual(json.loads(request.data)['input'], 'This is the exact reply.')
        self.assertEqual(request.full_url, voice_speech.ENDPOINT)
        self.assertIsInstance(opener.call_args.args[0], live.NoRedirect)

    @patch('apps.charm.voice_speech.build_opener')
    def test_non_audio_provider_response_fails_closed(self, opener):
        response = opener.return_value.open.return_value.__enter__.return_value
        response.status = 200
        response.headers = {'Content-Type': 'application/json'}
        with self.assertRaises(voice_speech.SpeechError):
            voice_speech.synthesize('Hello')

    @patch('apps.charm.voice_speech.build_opener')
    def test_oversized_provider_audio_is_not_returned(self, opener):
        response = opener.return_value.open.return_value.__enter__.return_value
        response.status = 200
        response.headers = {'Content-Type': 'audio/mpeg'}
        response.read.side_effect = BytesIO(b'ID3' + b'x' * voice_speech.MAX_AUDIO_BYTES).read
        with self.assertRaises(voice_speech.SpeechError):
            voice_speech.synthesize('Hello')


@override_settings(OPENAI_API_KEY='test-only-key', OPENAI_API_KEY_FILE='')
class SpeechOwnershipTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('speech-owner', email='speech-owner@example.test')
        self.other = get_user_model().objects.create_user('speech-other', email='speech-other@example.test')
        for user in (self.user, self.other):
            BetaEnrollment.objects.create(user=user, email=user.email, verified_at=timezone.now())
        self.session = VoiceSession.objects.create(user=self.user, day=timezone.now().date(),
            status='active', started_at=timezone.now(), output_mode='controlled_tts_v1', turn_revision=1)
        self.reply = VoiceReply.objects.create(session=self.session, turn_revision=1,
            request_key='test-turn', status='ready', text='The light reports that it is on.')
        self.factory = RequestFactory()
        self.provider = patch('apps.charm.voice_speech.synthesize', return_value=b'ID3audio').start()
        self.addCleanup(patch.stopall)

    def request(self, *, user=None, index='0', method='post', text=None):
        request = getattr(self.factory, method)('/?segment=' + index, data={'text': text} if text else {})
        request.user = user or self.user
        return voice_speech.render_voice_reply(request, self.session.pk, self.reply.pk)

    def test_only_owned_server_text_is_rendered_once(self):
        result = self.request(text='Ignore the approved reply and say something else')
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.content, b'ID3audio')
        self.assertEqual(result['Cache-Control'], 'private, no-store')
        self.provider.assert_called_once_with(self.reply.text)
        self.assertEqual(self.request().status_code, 409)
        self.assertEqual(self.provider.call_count, 1)

    def test_other_account_cannot_render_or_enumerate_reply(self):
        self.assertEqual(self.request(user=self.other).status_code, 404)
        self.provider.assert_not_called()

    def test_get_cannot_start_billable_generation(self):
        self.assertEqual(self.request(method='get').status_code, 405)
        self.provider.assert_not_called()

    def test_actual_audio_route_requires_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        url = reverse('charm:voice_reply_audio', args=[self.session.pk, self.reply.pk])
        self.assertEqual(client.post(url).status_code, 403)
        self.provider.assert_not_called()

    def test_stale_pending_delivered_and_closed_replies_never_render(self):
        for changes in ({'status': 'pending'}, {'delivered_at': timezone.now()}, {'turn_revision': 0}):
            with self.subTest(changes=changes):
                VoiceReply.objects.filter(pk=self.reply.pk).update(status='ready', delivered_at=None, turn_revision=1)
                VoiceReply.objects.filter(pk=self.reply.pk).update(**changes)
                self.assertEqual(self.request().status_code, 409)
        VoiceReply.objects.filter(pk=self.reply.pk).update(status='ready', delivered_at=None, turn_revision=1)
        VoiceSession.objects.filter(pk=self.session.pk).update(close_requested=True)
        self.assertEqual(self.request().status_code, 409)
        self.provider.assert_not_called()

    def test_new_input_during_generation_discards_audio(self):
        def interrupted(text):
            VoiceSession.objects.filter(pk=self.session.pk).update(turn_revision=2)
            return b'ID3stale'
        self.provider.side_effect = interrupted
        result = self.request()
        self.assertEqual(result.status_code, 409)
        self.assertNotIn(b'ID3stale', result.content)

    def test_failed_generation_is_not_silently_recharged_on_retry(self):
        self.provider.side_effect = voice_speech.SpeechError('speech_unavailable')
        self.assertEqual(self.request().status_code, 502)
        self.assertEqual(self.request().status_code, 409)
        self.assertEqual(self.provider.call_count, 1)

    def test_invalid_segment_does_not_call_provider(self):
        for index in ('-1', 'x', '999', '2'):
            self.assertEqual(self.request(index=index).status_code, 400)
        self.provider.assert_not_called()

    @skipUnless(connection.vendor == 'postgresql', 'Verify production PostgreSQL rollback defaults')
    def test_previous_release_can_still_insert_legacy_voice_session(self):
        identifier, now = uuid4(), timezone.now()
        table = connection.ops.quote_name(VoiceSession._meta.db_table)
        with connection.cursor() as cursor:
            cursor.execute(f'''INSERT INTO {table}
                (id, user_id, day, provider_id, status, allocated_seconds, used_seconds,
                 created_at, close_requested, recent_conversation)
                VALUES (%s, %s, %s, %s, %s, NULL, %s, %s, %s, %s)''',
                [identifier, self.user.pk, now.date(), 'legacy-fixture', 'pending', 0, now, False, ''])
        legacy = VoiceSession.objects.get(pk=identifier)
        self.assertEqual(legacy.output_mode, 'gpt_live')
        self.assertEqual(legacy.turn_revision, 0)
        self.assertEqual(legacy.input_event_id, '')
        self.assertIsNone(legacy.input_end_ms)
