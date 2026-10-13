import re
from datetime import timedelta
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.core import signing
from django.test import TestCase, override_settings
from django.utils import timezone
from apps.core.models import OutgoingEmail
from .models import BetaEnrollment

User = get_user_model()

@override_settings(PUBLIC_SITE_URL='https://charm.example')
class AccountRecoveryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('test@example.com', 'test@example.com', 'OriginalStrongPhrase439!')

    def test_recovery_queues_safe_origin_link_and_resets_password_once(self):
        response = self.client.post('/account/password-reset/', {'email': self.user.email})
        self.assertRedirects(response, '/account/password-reset/sent/')
        body = OutgoingEmail.objects.get().body
        url = re.search(r'https://charm.example(/account/reset/[^\s]+)', body).group(1)
        response = self.client.get(url)
        form_url = response.url
        response = self.client.post(form_url, {'new_password1': 'AnotherUniquePhrase493!', 'new_password2': 'AnotherUniquePhrase493!'})
        self.assertRedirects(response, '/account/password-reset/complete/')
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('AnotherUniquePhrase493!'))
        self.assertContains(self.client.get(url, follow=True), 'invalid or has expired')

    def test_unknown_email_has_same_response_without_job(self):
        self.assertRedirects(self.client.post('/account/password-reset/', {'email':'missing@example.com'}), '/account/password-reset/sent/')
        self.assertFalse(OutgoingEmail.objects.exists())

    def test_recovery_is_limited_per_address(self):
        for _ in range(5):
            self.client.post('/account/password-reset/', {'email':self.user.email})
        self.assertEqual(OutgoingEmail.objects.count(), 3)

    def test_confirmation_requires_post_and_current_email(self):
        row = BetaEnrollment.objects.create(user=self.user, email=self.user.email)
        token = signing.dumps({'user':self.user.pk, 'email':self.user.email}, salt='beta-email')
        path = '/account/verify/' + token + '/'
        self.assertContains(self.client.get(path), 'Confirm email')
        row.refresh_from_db()
        self.assertIsNone(row.verified_at)
        self.assertContains(self.client.post(path), 'Home Agent is ready for you')
        row.refresh_from_db()
        self.assertTrue(row.is_verified)
        self.user.email = 'changed@example.com'
        self.user.save()
        self.assertContains(self.client.get(path), 'invalid or has expired')
        row.refresh_from_db()
        self.assertFalse(row.is_verified)

    def test_expired_verification_is_rejected(self):
        BetaEnrollment.objects.create(user=self.user, email=self.user.email)
        with patch('django.core.signing.time.time', return_value=1):
            token = signing.dumps({'user':self.user.pk, 'email':self.user.email}, salt='beta-email')
        self.assertEqual(self.client.post('/account/verify/'+token+'/').status_code, 400)

    def test_beta_page_requires_login_and_resend_is_limited(self):
        self.assertEqual(self.client.get('/account/beta/').status_code,302)
        self.client.force_login(self.user)
        for _ in range(5):
            self.client.post('/account/beta/')
        self.assertEqual(OutgoingEmail.objects.count(),3)

    def test_arabic_recovery_page_and_email_link_keep_language(self):
        self.assertEqual(self.client.get('/ar/account/password-reset/').status_code,200)
        self.client.post('/ar/account/password-reset/', {'email':self.user.email})
        self.assertIn('/ar/account/reset/', OutgoingEmail.objects.get().body)

    def test_signup_queues_verification_without_granting_access(self):
        response = self.client.post('/account/signup/', {'first_name':'Noor', 'last_name':'Example',
            'email':'new@example.com', 'password1':'UniqueSignupPhrase493!', 'password2':'UniqueSignupPhrase493!'})
        self.assertEqual(response.status_code,302)
        enrollment = BetaEnrollment.objects.get(email='new@example.com')
        self.assertFalse(enrollment.is_verified)
        self.assertIsNone(enrollment.invited_at)
        self.assertIn('/account/verify/',OutgoingEmail.objects.get().body)

    def test_admin_invites_only_verified_customers_once(self):
        from django.contrib.admin.sites import AdminSite
        from django.test import RequestFactory
        from .admin import BetaEnrollmentAdmin
        row = BetaEnrollment.objects.create(user=self.user,email=self.user.email)
        admin = BetaEnrollmentAdmin(BetaEnrollment,AdminSite())
        with patch.object(admin,'message_user'):
            admin.invite(RequestFactory().post('/'),BetaEnrollment.objects.all())
            self.assertEqual(OutgoingEmail.objects.count(),0)
            row.verified_at=timezone.now()
            row.save()
            admin.invite(RequestFactory().post('/'),BetaEnrollment.objects.all())
            admin.invite(RequestFactory().post('/'),BetaEnrollment.objects.all())
        row.refresh_from_db()
        self.assertIsNotNone(row.invited_at)
        self.assertEqual(OutgoingEmail.objects.count(),1)
