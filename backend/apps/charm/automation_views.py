"""Authenticated in-app delivery for automation events."""
import base64
import json
from binascii import Error as Base64Error
from datetime import datetime
from uuid import UUID

from django.db.models import Q
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from .models import AutomationEvent
from .views import preview_only


def _cursor_value(item):
    raw = json.dumps([item.created_at.isoformat(), str(item.pk)], separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(value):
    if not isinstance(value, str) or len(value) > 256:
        raise ValueError("Invalid cursor")
    raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    at, identifier = json.loads(raw)
    at = datetime.fromisoformat(at)
    if timezone.is_naive(at):
        raise ValueError("Invalid cursor")
    return at, UUID(identifier)


@preview_only
@require_GET
def events(request):
    cursor = request.GET.get("cursor")
    try:
        limit = int(request.GET.get("limit", "30"))
        if not 1 <= limit <= 100:
            raise ValueError
        position = _decode_cursor(cursor) if cursor is not None else None
    except (ValueError, TypeError, UnicodeError, Base64Error, json.JSONDecodeError):
        return JsonResponse({"error": "Invalid event page."}, status=400)
    query = AutomationEvent.objects.filter(
        automation__user=request.user, read_at__isnull=True, pending=False,
    ).select_related("automation").order_by("-created_at", "-pk")
    if position:
        at, identifier = position
        query = query.filter(Q(created_at__lt=at) | Q(created_at=at, pk__lt=identifier))
    rows = list(query[:limit + 1])
    items = rows[:limit]
    now = timezone.now()
    offered_ids = [item.pk for item in items if item.offered_at is None]
    if offered_ids:
        AutomationEvent.objects.filter(pk__in=offered_ids, offered_at__isnull=True).update(
            offered_at=now)
        for item in items:
            if item.pk in offered_ids:
                item.offered_at = now
    return JsonResponse({"events": [{
        "id": str(item.pk), "automation_id": str(item.automation_id), "title": item.title,
        "created_at": item.created_at.isoformat(),
        "trigger": item.automation.trigger,
        "outcome": item.outcome,
        "offered_at": item.offered_at.isoformat() if item.offered_at else None,
        "notification_scheduled_at": (
            item.notification_scheduled_at.isoformat() if item.notification_scheduled_at else None
        ),
    } for item in items],
        "next_cursor": _cursor_value(items[-1]) if len(rows) > limit and items else None})


def _event_ids(request):
    if len(request.body) > 2048:
        raise ValueError("Invalid event list")
    data = json.loads(request.body)
    ids = data["ids"]
    if not isinstance(ids, list) or not 1 <= len(ids) <= 30:
        raise ValueError("Invalid event list")
    parsed = [UUID(value) for value in ids if isinstance(value, str)]
    if len(parsed) != len(ids):
        raise ValueError("Invalid event list")
    return parsed, data


@preview_only
@require_POST
def receipt(request):
    """Client reports that it scheduled a notification or the user acknowledged it."""
    try:
        ids, data = _event_ids(request)
        stage = data["stage"]
        if stage not in ("notification_scheduled", "acknowledged"):
            raise ValueError("Invalid stage")
    except (ValueError, KeyError, TypeError, UnicodeError, json.JSONDecodeError):
        return JsonResponse({"error": "Invalid event receipt."}, status=400)
    query = AutomationEvent.objects.filter(
        pk__in=ids, automation__user=request.user, pending=False,
    )
    if stage == "notification_scheduled":
        count = query.filter(notification_scheduled_at__isnull=True).update(
            notification_scheduled_at=timezone.now())
        return JsonResponse({"notification_scheduled": count})
    count = query.filter(read_at__isnull=True).update(read_at=timezone.now())
    return JsonResponse({"acknowledged": count})


@preview_only
@require_POST
def acknowledge(request):
    try:
        parsed, _ = _event_ids(request)
    except (ValueError, KeyError, TypeError, UnicodeError, json.JSONDecodeError):
        return JsonResponse({"error": "Invalid event list."}, status=400)
    count = AutomationEvent.objects.filter(
        pk__in=parsed, automation__user=request.user, read_at__isnull=True, pending=False,
    ).update(read_at=timezone.now())
    return JsonResponse({"acknowledged": count})
