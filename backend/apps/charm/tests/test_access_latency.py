"""Keep live authority checks fresh and equivalent to the web access policy."""
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounts.models import BetaEnrollment
from .. import deepseek, views


@override_settings(CHARM_OWNER_USERNAME="configured-owner")
class AuthorityQueryTests(TestCase):
    def user(self, name, **options):
        return get_user_model().objects.create_user(name, **options)

    def verify(self, user, **options):
        return BetaEnrollment.objects.create(user=user, email=options.get("email", user.email),
            verified_at=options.get("verified_at", timezone.now()))

    def test_one_query_matches_web_policy_for_owner_and_customer_boundaries(self):
        owner = self.user("configured-owner", is_superuser=True, is_staff=True)
        other_superuser = self.user("other-superuser", is_superuser=True, email="other@example.com")
        staff = self.user("staff", is_staff=True, email="staff@example.com")
        self.verify(other_superuser)
        self.verify(staff)
        customer = self.user("verified", email="verified@example.com")
        self.verify(customer)
        pending = self.user("unverified", email="pending@example.com")
        self.verify(pending, verified_at=None)
        missing = self.user("unenrolled", email="missing@example.com")
        changed = self.user("changed-email", email="new@example.com")
        self.verify(changed, email="old@example.com")
        inactive = self.user("inactive", is_active=False, email="inactive@example.com")
        self.verify(inactive)
        empty = self.user("empty-email", email="")
        self.verify(empty)
        whitespace = self.user("space-email", email=" ")
        self.verify(whitespace)
        differently_cased = self.user("Configured-Owner", is_superuser=True)
        for user in (owner, other_superuser, staff, customer, pending, missing,
                     changed, inactive, empty, whitespace, differently_cased):
            with self.subTest(username=user.username):
                expected = views.has_charm_access(SimpleNamespace(user=user))
                with self.assertNumQueries(1):
                    actual = deepseek.account_access_allowed(user.pk)
                self.assertEqual(actual, expected)
        for user_id in (None, 987654321):
            with self.subTest(user_id=user_id), self.assertNumQueries(1):
                self.assertFalse(deepseek.account_access_allowed(user_id))

    def test_each_check_observes_revocation_and_reverification_without_caching(self):
        customer = self.user("changing-customer", email="customer@example.com")
        enrollment = self.verify(customer)
        self.assertTrue(deepseek.account_access_allowed(customer.pk))
        BetaEnrollment.objects.filter(pk=enrollment.pk).update(verified_at=None)
        self.assertFalse(deepseek.account_access_allowed(customer.pk))
        BetaEnrollment.objects.filter(pk=enrollment.pk).update(verified_at=timezone.now())
        self.assertTrue(deepseek.account_access_allowed(customer.pk))
        get_user_model().objects.filter(pk=customer.pk).update(email="changed@example.com")
        self.assertFalse(deepseek.account_access_allowed(customer.pk))
        BetaEnrollment.objects.filter(pk=enrollment.pk).update(email="changed@example.com")
        self.assertTrue(deepseek.account_access_allowed(customer.pk))
        get_user_model().objects.filter(pk=customer.pk).update(is_staff=True)
        self.assertFalse(deepseek.account_access_allowed(customer.pk))
        get_user_model().objects.filter(pk=customer.pk).update(is_staff=False, is_active=False)
        self.assertFalse(deepseek.account_access_allowed(customer.pk))
        get_user_model().objects.filter(pk=customer.pk).update(is_active=True)
        self.assertTrue(deepseek.account_access_allowed(customer.pk))
        customer.delete()
        self.assertFalse(deepseek.account_access_allowed(customer.pk))

    def test_configured_owner_still_needs_superuser_and_active_flags(self):
        owner = self.user("configured-owner", is_superuser=True, is_staff=False)
        self.assertTrue(deepseek.account_access_allowed(owner.pk))
        get_user_model().objects.filter(pk=owner.pk).update(is_superuser=False)
        self.assertFalse(deepseek.account_access_allowed(owner.pk))
        get_user_model().objects.filter(pk=owner.pk).update(is_superuser=True, is_active=False)
        self.assertFalse(deepseek.account_access_allowed(owner.pk))
