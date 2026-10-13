from django.conf import settings
from django.db import models
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _
import uuid


class BetaEnrollment(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='beta_enrollment')
    email = models.EmailField()
    verified_at = models.DateTimeField(null=True, blank=True)
    joined_at = models.DateTimeField(auto_now_add=True)
    invited_at = models.DateTimeField(null=True, blank=True)

    def clean(self):
        if self.invited_at and (not self.verified_at or self.email != self.user.email):
            raise ValidationError(_('Verify the current email address before inviting this account.'))

    @property
    def is_verified(self):
        return bool(self.verified_at and self.email == self.user.email)

    @property
    def status(self):
        if not self.is_verified:
            return _('Email confirmation needed')
        return _('Home Agent ready')

    def __str__(self):
        return self.email


class MobileSession(models.Model):
    """One revocable refresh-token family for one installation of the iOS app."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="mobile_sessions")
    token_hash = models.CharField(max_length=64, unique=True)
    auth_hash = models.CharField(max_length=128)
    session_key = models.CharField(max_length=40, blank=True)
    matter_installation_id = models.UUIDField(null=True, blank=True)
    refresh_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["user", "revoked_at"])]


class UsedMobileRefreshToken(models.Model):
    """Consumed hashes remain until their family expires, enabling replay detection."""

    session = models.ForeignKey(MobileSession, on_delete=models.CASCADE, related_name="used_tokens")
    token_hash = models.CharField(max_length=64, unique=True)
    consumed_at = models.DateTimeField(auto_now_add=True)


class MatterController(models.Model):
    """Persistent proof that an app installation may report for its paired fabric."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                             related_name="matter_controllers")
    installation_id = models.UUIDField()
    token_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "installation_id"],
                                           name="matter_controller_user_installation")]
