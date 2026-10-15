"""Private project conversations. Uploaded plans are never public media."""
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.storage import FileSystemStorage
from django.db import models
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.utils import timezone


def private_storage():
    return FileSystemStorage(location=settings.CHARM_UPLOAD_ROOT, file_permissions_mode=0o600, directory_permissions_mode=0o700)


def plan_path(instance, filename):
    return f"plans/{instance.message.conversation_id}/{instance.pk}.pdf"


def default_user_cap():
    return settings.CHARM_USER_MONTHLY_TOKEN_CAP


class Conversation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE)
    guest_token = models.CharField(max_length=64, blank=True, db_index=True)
    title = models.CharField(max_length=100)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    archived_at = models.DateTimeField(null=True, blank=True)
    reply_token = models.UUIDField(null=True, blank=True, editable=False)
    reply_started_at = models.DateTimeField(null=True, blank=True)
    reply_error = models.CharField(max_length=32, blank=True)

    class Meta:
        ordering = ["-updated_at"]


class Message(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(Conversation, related_name="messages", on_delete=models.CASCADE)
    role = models.CharField(max_length=12, default="user", choices=[("user", "User"), ("assistant", "Assistant")])
    text = models.TextField(blank=True)
    reply_to = models.OneToOneField("self", null=True, blank=True, related_name="assistant_reply", on_delete=models.CASCADE)
    prompt_tokens = models.PositiveIntegerField(null=True, blank=True)
    completion_tokens = models.PositiveIntegerField(null=True, blank=True)
    thinking_enabled = models.BooleanField(default=False)
    reasoning_text = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]


class Attachment(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    message = models.ForeignKey(Message, related_name="attachments", on_delete=models.CASCADE)
    file = models.FileField(storage=private_storage, upload_to=plan_path)
    name = models.CharField(max_length=160)
    size = models.PositiveIntegerField()
    pages = models.PositiveIntegerField()


class TokenBudget(models.Model):
    """One allowance per account, or per anonymous browser session."""
    user = models.OneToOneField(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE, related_name="charm_token_budget")
    guest_token = models.CharField(max_length=64, unique=True, null=True, blank=True)
    monthly_cap = models.PositiveIntegerField(default=default_user_cap)

    def clean(self):
        if bool(self.user_id) == bool(self.guest_token):
            raise ValidationError("Choose exactly one account or guest session.")

    def __str__(self):
        return str(self.user) if self.user_id else f"Guest {self.guest_token[:8]}"


class TokenUsage(models.Model):
    budget = models.ForeignKey(TokenBudget, related_name="months", on_delete=models.CASCADE)
    month = models.DateField()  # First day of the month, UTC.
    prompt_tokens = models.PositiveBigIntegerField(default=0)
    completion_tokens = models.PositiveBigIntegerField(default=0)
    held_tokens = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["budget", "month"], name="charm_budget_month_unique")]

    @property
    def used_tokens(self):
        return self.prompt_tokens + self.completion_tokens


class TokenReservation(models.Model):
    """Auditable hold for one DeepSeek provider request."""

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        SETTLED = "settled", "Settled"
        RELEASED = "released", "Released"
        UNCERTAIN = "uncertain", "Uncertain"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    usage = models.ForeignKey(TokenUsage, related_name="reservations", on_delete=models.CASCADE)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.ACTIVE)
    reserved_tokens = models.PositiveBigIntegerField()
    max_output_tokens = models.PositiveIntegerField()
    prompt_tokens = models.PositiveBigIntegerField(null=True, blank=True)
    completion_tokens = models.PositiveBigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    failure_code = models.CharField(max_length=40, blank=True)
    resolution_source = models.CharField(max_length=40, blank=True)
    resolution_note = models.CharField(max_length=500, blank=True)
    reconciled_by = models.CharField(max_length=150, blank=True)

    class Meta:
        indexes = [models.Index(fields=["status", "created_at"], name="charm_token_hold_review")]


@receiver(post_delete, sender=Attachment)
def remove_private_plan(sender, instance, **kwargs):
    if instance.file:
        instance.file.delete(save=False)


class VoiceSession(models.Model):
    """Provider-verified voice usage, reserved against the session's UAE day."""
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        ACTIVE = "active", "Active"
        CLOSED = "closed", "Closed"
        FAILED = "failed", "Failed"
        UNCONFIRMED = "unconfirmed", "Unconfirmed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="charm_voice_sessions")
    day = models.DateField()
    provider_id = models.CharField(max_length=256, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    allocated_seconds = models.PositiveIntegerField(null=True, blank=True)
    used_seconds = models.FloatField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    monitor_lease_until = models.DateTimeField(null=True, blank=True)
    close_requested = models.BooleanField(default=False)
    # A short, account-private transcript excerpt for recent-conversation recall.
    # Audio is never stored here.
    recent_conversation = models.TextField(blank=True)
    # Negotiated before activation. Permanent defaults allow the preceding app
    # release to insert sessions while this additive migration is installed.
    output_mode = models.CharField(max_length=32, default="gpt_live", db_default="gpt_live")
    turn_revision = models.PositiveBigIntegerField(default=0, db_default=0)
    input_end_ms = models.PositiveBigIntegerField(null=True)
    input_event_id = models.CharField(max_length=128, blank=True, default="", db_default="")

    class Meta:
        indexes = [
            models.Index(fields=["user", "day"], name="charm_voice_user_day"),
            models.Index(fields=["status", "created_at"], name="charm_voice_status_created"),
        ]
        constraints = [
            models.CheckConstraint(condition=models.Q(used_seconds__gte=0), name="charm_voice_usage_nonnegative"),
            models.UniqueConstraint(fields=["user"], condition=models.Q(
                status__in=["pending", "active"], allocated_seconds__isnull=False),
                name="charm_voice_one_limited_live"),
        ]


class VoiceReply(models.Model):
    """Approved text for controlled playback; never audio or client-authored speech."""
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        READY = "ready", "Ready"
        ERROR = "error", "Error"
        CANCELLED = "cancelled", "Cancelled"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(VoiceSession, on_delete=models.CASCADE, related_name="replies")
    turn_revision = models.PositiveBigIntegerField()
    request_key = models.CharField(max_length=64)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    text = models.TextField(blank=True)
    needs_confirmation = models.BooleanField(default=False)
    original_request = models.TextField(blank=True)
    error_code = models.CharField(max_length=32, blank=True)
    speech_claims = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    ready_at = models.DateTimeField(null=True)
    delivered_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["session", "turn_revision"], name="charm_voice_reply_revision"),
            models.UniqueConstraint(fields=["session", "request_key"], name="charm_voice_reply_request"),
        ]


class HomeDevice(models.Model):
    """Last state reported by one account's iPhone Matter controller."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="charm_devices")
    installation_id = models.UUIDField()
    node_id = models.CharField(max_length=20)
    name = models.CharField(max_length=100)
    endpoint = models.PositiveSmallIntegerField(default=1)
    kind = models.CharField(max_length=16, default="light")
    product_name = models.CharField(max_length=100, blank=True)
    device_type = models.PositiveBigIntegerField(null=True, blank=True)
    supports_on_off = models.BooleanField(default=True)
    supports_level = models.BooleanField(default=False)
    is_on = models.BooleanField(null=True, blank=True)
    brightness = models.PositiveSmallIntegerField(null=True, blank=True)
    # Power and level reports arrive independently. A fresh level must not
    # make an old power observation appear fresh.
    brightness_observed_at = models.DateTimeField(null=True, blank=True)
    observed_at = models.DateTimeField(null=True, blank=True)
    last_seen_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["user", "installation_id", "node_id", "endpoint"],
            name="charm_device_owner_install_endpoint"
        )]


class IntegrationEntity(models.Model):
    """One account-owned entity supplied by any connected home integration."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                             related_name="charm_entities")
    provider = models.CharField(max_length=40)
    external_id = models.CharField(max_length=120)
    name = models.CharField(max_length=100)
    kind = models.CharField(max_length=40, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["user", "provider", "external_id"], name="charm_entity_source_id"
        )]


class EntityState(models.Model):
    """Latest scalar state reported by an integration; no device type is assumed."""

    entity = models.ForeignKey(IntegrationEntity, on_delete=models.CASCADE, related_name="states")
    key = models.CharField(max_length=80)
    value = models.CharField(max_length=100)
    observed_at = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["entity", "key"], name="charm_entity_state_key")]


class HomeAssistantConnection(models.Model):
    """An outbound home bridge. Home Assistant credentials never enter Django."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    installation_id = models.UUIDField()
    instance_id = models.CharField(max_length=100)
    name = models.CharField(max_length=100)
    enabled = models.BooleanField(default=True)
    bridge_token_hash = models.CharField(max_length=64, blank=True)
    services = models.JSONField(default=dict)
    inventory_hash = models.CharField(max_length=64, blank=True)
    memory_hash = models.CharField(max_length=64, blank=True)
    memory_lease_until = models.DateTimeField(null=True)
    last_seen_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "instance_id"],
                                                name="charm_ha_owner_instance")]


class HomeAssistantDevice(models.Model):
    connection = models.ForeignKey(HomeAssistantConnection, on_delete=models.CASCADE, related_name="devices")
    external_id = models.CharField(max_length=100)
    name = models.CharField(max_length=200, blank=True)
    area = models.CharField(max_length=200, blank=True)
    manufacturer = models.CharField(max_length=200, blank=True)
    model = models.CharField(max_length=200, blank=True)
    present = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["connection", "external_id"],
                                                name="charm_ha_device_source")]


class HomeAssistantEntity(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    connection = models.ForeignKey(HomeAssistantConnection, on_delete=models.CASCADE, related_name="entities")
    entity_id = models.CharField(max_length=255)
    device = models.ForeignKey(HomeAssistantDevice, null=True, on_delete=models.SET_NULL, related_name="entities")
    name = models.CharField(max_length=200)
    domain = models.CharField(max_length=80)
    area = models.CharField(max_length=200, blank=True)
    disabled = models.BooleanField(default=False)
    present = models.BooleanField(default=True)
    state = models.CharField(max_length=255, default="unknown")
    attributes = models.JSONField(default=dict)
    observed_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["connection", "entity_id"],
                                                name="charm_ha_entity_source")]


class HomeAssistantStateBatch(models.Model):
    connection = models.ForeignKey(HomeAssistantConnection, on_delete=models.CASCADE)
    batch_id = models.UUIDField()
    body_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["connection", "batch_id"], name="charm_ha_state_batch_unique")]


class HomeAssistantCommand(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    entity = models.ForeignKey(HomeAssistantEntity, on_delete=models.CASCADE)
    service = models.CharField(max_length=80)
    data = models.JSONField(default=dict)
    status = models.CharField(max_length=16, default="queued")
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True)
    started_at = models.DateTimeField(null=True)
    accepted_at = models.DateTimeField(null=True)
    observed_at = models.DateTimeField(null=True)
    # A bounded, post-service HA software-state read; never physical proof.
    observation = models.JSONField(default=dict, db_default={})


class DeviceCommand(models.Model):
    """Short-lived command; only the owning iPhone may execute it."""
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        CLAIMED = "claimed", "Claimed"
        ACCEPTED = "accepted", "Accepted"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"
        EXPIRED = "expired", "Expired"
        CANCELLED = "cancelled", "Cancelled before dispatch"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    device = models.ForeignKey(HomeDevice, on_delete=models.CASCADE, related_name="commands")
    action = models.CharField(max_length=16, choices=[("power", "Power"), ("brightness", "Brightness")])
    value = models.PositiveSmallIntegerField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    error = models.CharField(max_length=160, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    claimed_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    observed_at = models.DateTimeField(null=True, blank=True)
    observed_value = models.PositiveSmallIntegerField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField()

    class Meta:
        indexes = [models.Index(fields=["device", "status", "expires_at"], name="charm_command_poll")]


class Automation(models.Model):
    """A durable, account-owned reminder, state watch, or timed device action."""

    class Trigger(models.TextChoices):
        AT_TIME = "at_time", "At time"
        STATE_CHANGE = "state_change", "State change"
        AFTER_COMMAND = "after_command", "After confirmed command"

    class Phase(models.TextChoices):
        WAITING = "waiting", "Waiting for initial observation"
        ARMED = "armed", "Countdown armed"
        FINISHING = "finishing", "Waiting for final observation"
        COMPLETED = "completed", "Final state observed"
        FAILED = "failed", "Failed or unconfirmed"
        CANCELLED = "cancelled", "Future steps cancelled"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                             related_name="charm_automations")
    title = models.CharField(max_length=160)
    trigger = models.CharField(max_length=24, choices=Trigger.choices)
    # Time reminders fire once. Device watches fire on each matching transition.
    due_at = models.DateTimeField(null=True, blank=True)
    entity = models.ForeignKey(IntegrationEntity, null=True, blank=True, on_delete=models.CASCADE,
                               related_name="automations")
    state_key = models.CharField(max_length=80, blank=True)
    match = models.CharField(max_length=12, default="equals",
                             choices=[("equals", "Equals"), ("changes", "Changes")])
    target_value = models.CharField(max_length=100, blank=True)
    # Only registered server executors may interpret these bounded action plans.
    actions = models.JSONField(default=list, blank=True)
    enabled = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_fired_at = models.DateTimeField(null=True, blank=True)
    # Only the server supplies execution identities. They survive HTTP/voice
    # retries without changing the original relative deadline.
    execution_key = models.CharField(max_length=64, blank=True, default="")
    execution_payload = models.JSONField(default=dict, blank=True)
    phase = models.CharField(max_length=16, choices=Phase.choices, blank=True, default="")
    timed_device = models.ForeignKey(HomeDevice, null=True, blank=True,
                                     on_delete=models.SET_NULL, related_name="timed_plans")
    timed_action = models.CharField(max_length=16, blank=True, default="")
    duration_seconds = models.PositiveIntegerField(null=True, blank=True)
    anchor_command = models.OneToOneField(DeviceCommand, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="timed_plan_start")
    followup_command = models.OneToOneField(DeviceCommand, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="timed_plan_finish")
    anchor_observed_at = models.DateTimeField(null=True, blank=True)
    failure_code = models.CharField(max_length=40, blank=True, default="")

    class Meta:
        indexes = [models.Index(fields=["trigger", "enabled", "due_at"], name="charm_automation_due")]
        constraints = [
            models.UniqueConstraint(fields=["user", "execution_key"],
                condition=~models.Q(execution_key=""), name="charm_automation_execution_key"),
            models.UniqueConstraint(fields=["timed_device"],
                condition=models.Q(trigger="after_command", enabled=True),
                name="charm_active_timed_endpoint"),
        ]


class AutomationExecution(models.Model):
    """Immutable server-request identity, including coalesced duplicate plans."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    execution_key = models.CharField(max_length=64)
    payload = models.JSONField(default=dict)
    automation = models.ForeignKey(Automation, null=True, on_delete=models.SET_NULL,
                                   related_name="executions")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "execution_key"],
                                               name="charm_execution_request_unique")]


class AutomationEvent(models.Model):
    """Account-owned event with separate offer, scheduling and acknowledgment receipts."""

    class Outcome(models.TextChoices):
        NOTIFICATION = "notification", "Notification"
        COMMAND_PENDING = "command_pending", "Command pending"
        COMMAND_SUCCEEDED = "command_succeeded", "Command succeeded"
        COMMAND_FAILED = "command_failed", "Command failed"
        COMMAND_EXPIRED = "command_expired", "Command expired"
        COMMAND_CANCELLED = "command_cancelled", "Command cancelled before dispatch"
        COMMAND_UNVERIFIED = "command_unverified", "Command result unverified"
        PLAN_FAILED = "plan_failed", "Plan failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    automation = models.ForeignKey(Automation, on_delete=models.CASCADE, related_name="events")
    title = models.CharField(max_length=160)
    command = models.OneToOneField(DeviceCommand, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="automation_event")
    home_assistant_command = models.OneToOneField(HomeAssistantCommand, null=True, blank=True,
                                                  on_delete=models.SET_NULL, related_name="automation_event")
    home_skill_use = models.ForeignKey("HomeSkillUse", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="automation_events")
    pending = models.BooleanField(default=False)
    outcome = models.CharField(max_length=24, choices=Outcome.choices, default=Outcome.NOTIFICATION)
    created_at = models.DateTimeField(auto_now_add=True)
    # Offered is when the server included the event in a poll response; it
    # does not prove that the client received or displayed it.
    offered_at = models.DateTimeField(null=True, blank=True)
    # The client reports this only after iOS accepted a local notification.
    # It does not prove the notification was displayed to the user.
    notification_scheduled_at = models.DateTimeField(null=True, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["automation", "created_at"], name="charm_automation_event")]


class VoiceTurn(models.Model):
    """Finalized, redacted account transcripts; never audio or provider secrets."""
    session = models.ForeignKey(VoiceSession, on_delete=models.CASCADE, related_name="turns")
    turn_key = models.CharField(max_length=64)
    role = models.CharField(max_length=12, choices=[("user", "User"), ("assistant", "Assistant")])
    text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["session", "role", "turn_key"],
                                               name="charm_voice_turn_unique")]


class AccountMemoryEvent(models.Model):
    """Durable immutable memory revisions. Sending never proves an action succeeded."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                             related_name="charm_memory_events")
    source_kind = models.CharField(max_length=32)
    source_id = models.CharField(max_length=160)
    revision = models.CharField(max_length=64)
    content = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    indexed_at = models.DateTimeField(null=True)
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    lease_token = models.UUIDField(null=True)
    lease_until = models.DateTimeField(null=True)
    last_error = models.CharField(max_length=64, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "source_kind", "source_id", "revision"],
                                               name="charm_memory_revision_unique")]
        indexes = [models.Index(fields=["indexed_at", "next_attempt_at", "lease_until"],
                                name="charm_memory_pending"),
                   models.Index(fields=["user", "created_at"], name="charm_memory_user_recent")]


class AccountMemoryContext(models.Model):
    """Small Hindsight snapshot shared across web and worker processes."""
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                                related_name="charm_memory_context")
    text = models.TextField(blank=True)
    refreshed_at = models.DateTimeField(auto_now=True)


class AccountMemoryCheckpoint(models.Model):
    """Bounded round-robin backfill catches receipts written with QuerySet.update."""
    source_kind = models.CharField(max_length=32, unique=True)
    last_pk = models.CharField(max_length=64, blank=True)


class AccountPreference(models.Model):
    """Human-evidenced account learning, independent of semantic recall caches."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                             related_name="charm_preferences")
    key = models.CharField(max_length=80)
    category = models.CharField(max_length=32, default="other")
    value = models.JSONField(default=dict)
    active = models.BooleanField(default=True)
    evidence = models.CharField(max_length=2000)
    source_kind = models.CharField(max_length=32)
    source_id = models.CharField(max_length=100)
    source_at = models.DateTimeField()
    source_revision_at = models.DateTimeField()
    source_position = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "key"], name="charm_preference_owner_key")]


class AccountPreferenceExtraction(models.Model):
    """Retryable finalized human text; never assistant claims or tool outputs."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    source_kind = models.CharField(max_length=32)
    source_id = models.CharField(max_length=100)
    revision = models.CharField(max_length=64)
    text = models.TextField()
    source_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    lease_token = models.UUIDField(null=True)
    lease_until = models.DateTimeField(null=True)
    last_error = models.CharField(max_length=64, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "source_kind", "source_id", "revision"],
                                               name="charm_learning_source_revision")]
        indexes = [models.Index(fields=["completed_at", "next_attempt_at", "lease_until"],
                                name="charm_learning_pending")]


class DeviceActionExecution(models.Model):
    """Owned mutation admission survives reconnects and command deletion."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                             related_name="charm_device_executions")
    key = models.CharField(max_length=256)
    tool = models.CharField(max_length=64)
    payload_hash = models.CharField(max_length=64)
    device_command = models.ForeignKey(DeviceCommand, null=True, on_delete=models.SET_NULL,
                                       related_name="execution_records")
    home_assistant_command = models.ForeignKey(HomeAssistantCommand, null=True, on_delete=models.SET_NULL,
                                               related_name="execution_records")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "key"], name="charm_device_execution_key")]


class DiagnosticSetting(models.Model):
    """Explicit, expiring debug capture for one authenticated account."""
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    enabled = models.BooleanField(default=False)
    expires_at = models.DateTimeField(null=True)
    updated_at = models.DateTimeField(auto_now=True)
    event_count = models.PositiveIntegerField(default=0)


class DiagnosticEvent(models.Model):
    """Bounded typed telemetry; no transcripts, credentials or reasoning."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)
    origin = models.CharField(max_length=8)
    component = models.CharField(max_length=24)
    stage = models.CharField(max_length=16)
    level = models.CharField(max_length=8, default="info")
    code = models.CharField(max_length=32, blank=True)
    duration_ms = models.PositiveIntegerField(null=True)
    request_id = models.CharField(max_length=64, blank=True)
    object_type = models.CharField(max_length=24, blank=True)
    object_id = models.CharField(max_length=36, blank=True)
    details = models.JSONField(default=dict)

    class Meta:
        indexes = [models.Index(fields=["user", "created_at"], name="charm_debug_owner_recent"),
                   models.Index(fields=["created_at"], name="charm_debug_expiry")]


class HomeSkill(models.Model):
    """Reusable account-owned procedures, not executable source code or permission."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    key = models.CharField(max_length=160)
    name = models.CharField(max_length=160)
    description = models.CharField(max_length=1500)
    definition = models.JSONField(default=dict)
    enabled = models.BooleanField(default=True)
    version = models.PositiveIntegerField(default=1)
    successes = models.PositiveIntegerField(default=0)
    failures = models.PositiveIntegerField(default=0)
    last_used_at = models.DateTimeField(null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "key"], name="charm_skill_owner_key")]


class HomeSkillUse(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    skill = models.ForeignKey(HomeSkill, on_delete=models.CASCADE, related_name="uses")
    skill_version = models.PositiveIntegerField()
    execution_key = models.CharField(max_length=256)
    state_entity = models.ForeignKey(HomeAssistantEntity, on_delete=models.CASCADE)
    state_key = models.CharField(max_length=80, default="state")
    value = models.CharField(max_length=255)
    command = models.OneToOneField(HomeAssistantCommand, null=True, on_delete=models.SET_NULL, related_name="skill_use")
    status = models.CharField(max_length=16, default="pending")
    already_satisfied = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    observed_at = models.DateTimeField(null=True)
    observation = models.JSONField(default=dict)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "execution_key"], name="charm_skill_use_key")]
        indexes = [models.Index(fields=["status", "state_entity"], name="charm_skill_pending_state")]
