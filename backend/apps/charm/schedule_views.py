"""Read-only notification schedules for advance iOS calendar registration.

These are planned reminders, not delivery receipts or device command results.
Clients must fetch every page successfully before removing absent registrations.
"""
from datetime import datetime
from uuid import UUID

from django.core import signing
from django.db.models import Q
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET

from .automations import _valid_title
from .models import Automation
from .views import preview_only


CURSOR_SALT = "charm.pending-notification-schedules.v1"
CURSOR_MAX_AGE = 120
MAX_PAGE_SIZE = 50


def _messages(rule):
    """Expose only valid notification-only plans, including legacy reminders."""
    if not _valid_title(rule.title) or not isinstance(rule.actions, list) or len(rule.actions) > 5:
        return None
    if not rule.actions:
        return [rule.title.strip()]
    messages = []
    for action in rule.actions:
        if (not isinstance(action, dict) or action.get("tool") != "notify_user"
                or not _valid_title(action.get("message"))):
            return None
        messages.append(action["message"].strip())
    return messages


def _cursor(rule, user_id, snapshot_at):
    return signing.dumps({
        "user": str(user_id), "snapshot_at": snapshot_at.isoformat(),
        "created_at": rule.created_at.isoformat(), "id": str(rule.pk),
    }, salt=CURSOR_SALT, compress=True)


def _position(value, user_id):
    if not isinstance(value, str) or len(value) > 1024:
        raise ValueError("Invalid cursor")
    data = signing.loads(value, salt=CURSOR_SALT, max_age=CURSOR_MAX_AGE)
    if not isinstance(data, dict) or data.get("user") != str(user_id):
        raise ValueError("Invalid cursor")
    snapshot_at = datetime.fromisoformat(data["snapshot_at"])
    created_at = datetime.fromisoformat(data["created_at"])
    if timezone.is_naive(snapshot_at) or timezone.is_naive(created_at) or created_at > snapshot_at:
        raise ValueError("Invalid cursor")
    return snapshot_at, created_at, UUID(data["id"])


@preview_only
@require_GET
def pending(request):
    """List future reminders without firing, offering, or acknowledging them."""
    try:
        limit = int(request.GET.get("limit", "20"))
        if not 1 <= limit <= MAX_PAGE_SIZE:
            raise ValueError("Invalid page size")
        cursor = request.GET.get("cursor")
        if cursor is None:
            snapshot_at, position = timezone.now(), None
        else:
            snapshot_at, created_at, identifier = _position(cursor, request.user.pk)
            position = (created_at, identifier)
    except (ValueError, TypeError, KeyError, signing.BadSignature):
        return JsonResponse({"error": "Invalid schedule page. Restart reconciliation."}, status=400)

    query = Automation.objects.filter(
        user=request.user, trigger=Automation.Trigger.AT_TIME, enabled=True,
        due_at__gt=snapshot_at, created_at__lte=snapshot_at,
    ).only("id", "title", "due_at", "actions", "created_at").order_by("created_at", "pk")
    if position:
        created_at, identifier = position
        query = query.filter(Q(created_at__gt=created_at) | Q(created_at=created_at, pk__gt=identifier))
    rows = list(query[:limit + 1])
    page = rows[:limit]
    schedules = []
    for rule in page:
        messages = _messages(rule)
        if messages is not None:
            schedules.append({"id": str(rule.pk), "title": rule.title.strip(),
                              "due_at": rule.due_at.isoformat(), "messages": messages})
    # Pagination advances through all candidate rows, even when this page contains
    # only device actions. An empty page does not mean reconciliation is complete.
    next_cursor = _cursor(page[-1], request.user.pk, snapshot_at) if len(rows) > limit else None
    return JsonResponse({"schedules": schedules, "server_now": snapshot_at.isoformat(),
                         "next_cursor": next_cursor, "complete": next_cursor is None})
