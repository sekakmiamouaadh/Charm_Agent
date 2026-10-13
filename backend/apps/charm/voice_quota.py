"""Persistent daily voice allowance. Only server/provider observations charge usage.

A normal account reserves its remaining seconds before opening a provider call.
The provider's minimum session charge requires at least 15 seconds to start.
Active superusers have no application allowance or duration cap. Reservations
belong to their start day in CHARM_VOICE_TIME_ZONE, including across midnight.
"""
import math
import time as clock
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import OperationalError, connection, transaction
from django.db.models import F
from django.utils import timezone

from .models import VoiceSession

MIN_START_SECONDS = 15
PENDING_TIMEOUT_SECONDS = 120
# Input validation ceiling, not an OpenAI duration limit or application call cap.
MAX_REPORTED_SECONDS = 604800
LIVE_STATUSES = (VoiceSession.Status.PENDING, VoiceSession.Status.ACTIVE)


class VoiceQuotaError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def unlimited(user):
    return bool(user.is_authenticated and user.is_active and user.is_superuser)


def _calendar(now):
    zone = ZoneInfo(settings.CHARM_VOICE_TIME_ZONE)
    day = now.astimezone(zone).date()
    reset = datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone)
    return day, reset


def _month(now):
    local = now.astimezone(ZoneInfo(settings.CHARM_VOICE_TIME_ZONE))
    start = local.date().replace(day=1)
    next_start = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    return start, next_start


def _shared_remaining(now):
    start, end = _month(now)
    rows = VoiceSession.objects.filter(day__gte=start, day__lt=end,
                                       allocated_seconds__isnull=False)
    charged = sum(_reservation_charge(row) for row in rows)
    return max(0, settings.CHARM_VOICE_GLOBAL_MONTHLY_SECONDS - charged)


def _shared_lock(now):
    """Serialize reservations by different accounts against one monthly pool."""
    from apps.core.models import RateLimitCounter
    start, end = _month(now)
    key = f"charm-voice-pool:{start:%Y-%m}"
    expires = datetime.combine(end + timedelta(days=1), time.min,
                               tzinfo=ZoneInfo(settings.CHARM_VOICE_TIME_ZONE))
    RateLimitCounter.objects.get_or_create(key=key, defaults={"count": 0, "expires_at": expires})
    if connection.vendor == "sqlite":
        RateLimitCounter.objects.filter(pk=key).update(count=F("count"))
    return RateLimitCounter.objects.select_for_update().get(pk=key)


def _account_lock(user):
    if not user.is_authenticated or not user.is_active or user.pk is None:
        raise VoiceQuotaError("authentication_required")
    model = get_user_model()
    if connection.vendor == "sqlite":
        # SQLite lacks row locks. Acquire its write lock before reading a balance,
        # so two connections cannot both upgrade a stale read into a reservation.
        key = model._meta.pk.attname
        model.objects.filter(pk=user.pk).update(**{key: F(key)})
    account = model.objects.select_for_update().get(pk=user.pk)
    if not account.is_active:
        raise VoiceQuotaError("authentication_required")
    return account


def _session_lock(session_id):
    if connection.vendor == "sqlite":
        VoiceSession.objects.filter(pk=session_id).update(used_seconds=F("used_seconds"))
    return VoiceSession.objects.select_for_update().filter(pk=session_id).first()


def _expire_pending(user, now):
    cutoff = now - timedelta(seconds=PENDING_TIMEOUT_SECONDS)
    for item in VoiceSession.objects.select_for_update().filter(user=user, status=VoiceSession.Status.PENDING,
                                            created_at__lte=cutoff):
        item.status = (VoiceSession.Status.UNCONFIRMED if item.allocated_seconds is not None
                       else VoiceSession.Status.FAILED)
        item.ended_at = now
        item.close_requested = True
        item.save(update_fields=["status", "ended_at", "close_requested"])


def _reservation_charge(item):
    if item.status == VoiceSession.Status.FAILED:
        return 0
    if item.status in (*LIVE_STATUSES, VoiceSession.Status.UNCONFIRMED) and item.allocated_seconds is not None:
        return max(item.used_seconds, item.allocated_seconds)
    return item.used_seconds


def _display_charge(item, now):
    if item.status == VoiceSession.Status.FAILED:
        return 0
    if item.status in (VoiceSession.Status.PENDING, VoiceSession.Status.UNCONFIRMED):
        return max(item.used_seconds, item.allocated_seconds or 0)
    if item.status == VoiceSession.Status.ACTIVE:
        started = item.started_at or item.created_at
        estimate = max(MIN_START_SECONDS, item.used_seconds, max(0, (now - started).total_seconds()))
        return min(item.allocated_seconds, estimate) if item.allocated_seconds is not None else estimate
    return item.used_seconds


def _snapshot(user, now):
    day, reset = _calendar(now)
    no_limit = unlimited(user)
    limit = settings.CHARM_VOICE_DAILY_SECONDS
    rows = list(VoiceSession.objects.filter(user=user, day=day)) if user.is_authenticated else []
    used = sum(_display_charge(item, now) for item in rows)
    active = user.is_authenticated and VoiceSession.objects.filter(user=user, status__in=LIVE_STATUSES).exists()
    delay = max((max(0, _display_charge(item, now) - max(0, (now - (item.started_at or item.created_at)).total_seconds()))
                 for item in rows if item.status == VoiceSession.Status.ACTIVE), default=0)
    shared_remaining = None if no_limit else _shared_remaining(now)
    return {
        "unlimited": no_limit,
        "daily_limit_seconds": None if no_limit else limit,
        "used_seconds": round(used, 3),
        "remaining_seconds": None if no_limit else round(min(max(0, limit - used), shared_remaining), 3) if user.is_authenticated else 0,
        "reset_at": reset.isoformat(),
        "timezone": settings.CHARM_VOICE_TIME_ZONE,
        "active": bool(active),
        "countdown_delay_seconds": round(delay, 3),
        "countdown_active": not no_limit and any(row.status == VoiceSession.Status.ACTIVE for row in rows),
    }


def snapshot(user):
    now = timezone.now()
    if not user.is_authenticated:
        return _snapshot(user, now)
    with transaction.atomic():
        user = _account_lock(user)
        _expire_pending(user, now)
        return _snapshot(user, now)


def reserve(user):
    # Shared-cache SQLite can return SQLITE_LOCKED immediately rather than honor
    # busy_timeout. Retry only the short, entirely local reservation transaction.
    for attempt in range(6):
        try:
            return _reserve_once(user)
        except OperationalError as exc:
            if connection.vendor != "sqlite" or not any(word in str(exc).lower() for word in ("locked", "busy")) or attempt == 5:
                raise
            clock.sleep(.02 * (attempt + 1))


def _reserve_once(user):
    denied = None
    item = None
    with transaction.atomic():
        user = _account_lock(user)
        now = timezone.now()
        _expire_pending(user, now)
        day, _ = _calendar(now)
        allocation = None
        if not unlimited(user):
            _shared_lock(now)
            if VoiceSession.objects.filter(user=user, status__in=LIVE_STATUSES).exists():
                denied = "active_session"
            else:
                charged = sum(_reservation_charge(row) for row in VoiceSession.objects.filter(user=user, day=day))
                remaining = min(max(0, settings.CHARM_VOICE_DAILY_SECONDS - charged),
                                _shared_remaining(now))
                if remaining < MIN_START_SECONDS:
                    denied = "quota"
                else:
                    allocation = math.floor(remaining)
        if not denied and allocation is not None:
            # Lock the shared monitor capacity before counting reservations. A
            # readiness check alone lets many accounts race into the same slot.
            from apps.core.models import RateLimitCounter
            from .live_monitor import HEARTBEAT_KEY
            heartbeat = RateLimitCounter.objects.select_for_update().filter(
                pk=HEARTBEAT_KEY, expires_at__gt=now, count__gt=0).first()
            if heartbeat is None or VoiceSession.objects.filter(status__in=LIVE_STATUSES).count() >= heartbeat.count:
                denied = "monitor_unavailable"
        if not denied:
            item = VoiceSession.objects.create(user=user, day=day, allocated_seconds=allocation)
    # Keep conservative stale-reservation recovery even when this start is denied.
    if denied:
        raise VoiceQuotaError(denied)
    return item


def activate(session, provider_id):
    if not isinstance(provider_id, str) or not 1 <= len(provider_id) <= 256:
        raise VoiceQuotaError("invalid_provider_id")
    with transaction.atomic():
        item = _session_lock(session.pk)
        if item is None or item.status != VoiceSession.Status.PENDING:
            raise VoiceQuotaError("session_unavailable")
        item.provider_id = provider_id
        item.started_at = timezone.now()
        item.status = VoiceSession.Status.ACTIVE
        item.save(update_fields=["provider_id", "started_at", "status"])
        return item


def fail(session):
    with transaction.atomic():
        item = _session_lock(session.pk)
        if item is not None and item.status == VoiceSession.Status.PENDING:
            item.status = VoiceSession.Status.FAILED
            item.ended_at = timezone.now()
            item.save(update_fields=["status", "ended_at"])
        return item


def record_usage(session_id, seconds, final=False):
    if (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
            or not math.isfinite(seconds) or not 0 <= seconds <= MAX_REPORTED_SECONDS):
        raise VoiceQuotaError("invalid_usage")
    with transaction.atomic():
        item = _session_lock(session_id)
        if item is None or item.status == VoiceSession.Status.FAILED:
            return item
        item.used_seconds = max(item.used_seconds, float(seconds))
        fields = ["used_seconds"]
        if final:
            item.status = VoiceSession.Status.CLOSED
            item.ended_at = item.ended_at or timezone.now()
            item.monitor_lease_until = None
            fields += ["status", "ended_at", "monitor_lease_until"]
        item.save(update_fields=fields)
        return item


def mark_unconfirmed(session_id):
    with transaction.atomic():
        item = _session_lock(session_id)
        if item is None or item.status in (VoiceSession.Status.CLOSED, VoiceSession.Status.FAILED):
            return item
        item.status = VoiceSession.Status.UNCONFIRMED
        item.ended_at = item.ended_at or timezone.now()
        item.monitor_lease_until = None
        item.close_requested = True
        item.save(update_fields=["status", "used_seconds", "ended_at", "monitor_lease_until", "close_requested"])
        return item


def request_close(user, session_id):
    with transaction.atomic():
        _account_lock(user)
        item = VoiceSession.objects.select_for_update().filter(pk=session_id, user=user).first()
        if item is None:
            raise VoiceQuotaError("not_found")
        if item.status in LIVE_STATUSES:
            item.close_requested = True
            item.save(update_fields=["close_requested"])
        return item
