"""Authenticated debug settings, recent typed events and phone batch ingestion."""
import json

from django.core.exceptions import RequestDataTooBig
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from . import diagnostics
from .device_views import _authorized_controller, _installation
from .models import DiagnosticEvent
from .views import preview_only
from datetime import timedelta


def _body(request):
    try:
        if int(request.META.get("CONTENT_LENGTH") or 0) > 32768 or len(request.body) > 32768:
            return None
        result = json.loads(request.body)
        return result if isinstance(result, dict) else None
    except (ValueError, UnicodeError, RequestDataTooBig):
        return None


@preview_only
@require_GET
def status(request):
    return JsonResponse(diagnostics.status(request.user.pk))


@preview_only
@require_POST
def settings(request):
    data = _body(request)
    if data is None or set(data) != {"enabled"} or type(data["enabled"]) is not bool:
        return JsonResponse({"error": "Use an enabled boolean."}, status=400)
    return JsonResponse(diagnostics.set_enabled(request.user.pk, data["enabled"]))


@preview_only
@require_http_methods(["GET", "POST"])
def events(request):
    if request.method == "POST":
        data = _body(request)
        if data is None or set(data) != {"installation_id", "events"}:
            return JsonResponse({"error": "Invalid diagnostic batch."}, status=400)
        if not _authorized_controller(request, _installation(data.get("installation_id"))):
            return JsonResponse({"error": "Mobile controller authentication required."}, status=403)
        try:
            accepted = diagnostics.ingest(request.user.pk, data["events"])
        except ValueError as exc:
            return JsonResponse({"error": str(exc)}, status=400)
        return JsonResponse({"accepted": accepted, "enabled": diagnostics.status(request.user.pk)["enabled"]})
    try:
        limit, offset = int(request.GET.get("limit", "100")), int(request.GET.get("offset", "0"))
        if not 1 <= limit <= 100 or not 0 <= offset < diagnostics.MAX_EVENTS:
            raise ValueError
    except ValueError:
        return JsonResponse({"error": "Invalid diagnostic page."}, status=400)
    now = timezone.now()
    rows = list(DiagnosticEvent.objects.filter(user=request.user,
        created_at__gte=now - timedelta(days=diagnostics.RETENTION_DAYS)).order_by("-created_at", "-pk")
        .values("id", "created_at", "origin", "component", "stage", "level", "code", "duration_ms",
                "request_id", "object_type", "object_id", "details")[offset:offset + limit + 1])
    return JsonResponse({"events": rows[:limit], "next_offset": offset + limit if len(rows) > limit else None,
        **diagnostics.status(request.user.pk)})
