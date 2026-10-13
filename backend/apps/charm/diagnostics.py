"""Opt-in typed account diagnostics. Never perform network I/O or block actions."""
import hashlib
import re
from collections import OrderedDict
from datetime import timedelta
from threading import Lock
from time import monotonic
from uuid import UUID

from django.db import connection, transaction
from django.utils import timezone

from . import models

RETENTION_DAYS = 7
MAX_EVENTS = 5000
MAX_BATCH = 50
COMPONENTS = {"agent", "tool", "voice", "home_assistant", "matter", "automation", "memory",
              "learning", "network", "audio", "app", "diagnostics"}
CLIENT_COMPONENTS = {"voice", "home_assistant", "matter", "network", "audio", "app"}
STAGES = {"started", "completed", "failed", "queued", "sent", "accepted", "observed", "expired",
          "cancelled", "connected", "disconnected", "ready", "interrupted", "retry", "state_changed",
          "enabled", "disabled"}
CODES = {"", "stale_turn", "reasoning_failed", "output_limit", "access_revoked", "allowance",
         "unavailable", "invalid_response", "reply_too_large", "audio_interruption", "transport_failed",
         "http_error", "timeout", "quota", "not_connected", "credentials", "credits", "rate_limit",
         "context_limit", "plan_limit", "unknown_error", "matched", "ambiguous", "unsupported", "offline",
         "created", "cancelled", "ingestion_unconfirmed", "source_superseded", "not_configured",
         "invalid_preference_response", "rejected", "observed", "accepted", "expired", "uncertain"}
CODES.update({"ambiguous_target", "missing_action", "missing_state", "not_requested", "different_action",
              "different_timing", "incomplete"})
NUMBERS = {"steps", "model_ms", "tool_ms", "total_ms", "review_ms", "context_ms", "context_chars",
           "review_count", "review_model_calls", "review_cache_hits", "prompt_tokens", "completion_tokens",
           "cached_prompt_tokens", "status_code", "retry_count", "count", "attempt", "pending_count",
           "pending_memory", "pending_learning", "indexed_count", "sequence", "bytes", "tools",
           "interpretation_checks", "entity_count", "command_count"}
NUMBERS.update({"first_delta_ms", "first_answer_ms", "reasoning_chars", "answer_chars", "max_tokens"})
BOOLEANS = {"muted", "online", "verified", "retryable", "enabled", "cache_hit"}
ENUMS = {
    "operation": {"reasoning", "answer", "review", "turn", "tool", "context"},
    "route": {"voice", "chat", "home_assistant", "matter", "automation", "account", "debug", "other"},
    "method": {"GET", "POST", "DELETE"},
    "phase": {"ready", "connecting", "listening", "thinking", "speaking", "error"},
    "output": {"speaker", "receiver", "bluetooth", "headphones", "other"},
    "input": {"microphone", "bluetooth", "other"},
    "finish_mode": {"paid", "attested", "stop", "length", "clarification"},
    "status": {"queued", "sent", "started", "accepted", "observed", "failed", "expired", "uncertain",
               "cancelled", "succeeded", "pending", "claimed", "connected", "disconnected", "ready"},
    "tool": {"control_home_device", "control_home_light", "control_home_assistant_entity",
             "get_home_command_status", "get_home_assistant_command", "get_home_overview", "list_home_devices",
             "list_home_assistant_entities", "list_home_assistant_devices", "list_home_assistant_services",
             "get_home_assistant_entity", "schedule_action", "create_automation", "execute_timed_action",
             "cancel_automation", "list_automations", "list_automation_history", "preview_automation",
             "list_available_states", "get_entity_state", "list_entity_capabilities", "get_alert_delivery",
             "search_account_memory", "get_recent_conversations", "search_conversations", "get_conversation",
             "get_recent_actions", "list_uploaded_plans", "read_uploaded_plan", "get_current_time",
             "calculate_expression", "search_encyclopedia", "search_live_web", "read_web_source"},
}
OBJECTS = {
    "conversation": (models.Conversation, "user_id"),
    "voice_session": (models.VoiceSession, "user_id"),
    "ha_connection": (models.HomeAssistantConnection, "user_id"),
    "ha_entity": (models.HomeAssistantEntity, "connection__user_id"),
    "ha_command": (models.HomeAssistantCommand, "entity__connection__user_id"),
    "matter_device": (models.HomeDevice, "user_id"),
    "matter_command": (models.DeviceCommand, "device__user_id"),
    "automation": (models.Automation, "user_id"),
    "memory_event": (models.AccountMemoryEvent, "user_id"),
    "preference_job": (models.AccountPreferenceExtraction, "user_id"),
}
FIELDS = {"component", "stage", "code", "duration_ms", "request_id", "object_type", "object_id", "details", "level"}
_disabled = OrderedDict()
_cache_lock = Lock()
_maintenance_lock = Lock()
_last_maintenance = 0.0


def _owner(value):
    return value if type(value) is int and value > 0 else None


def _details(data, *, strict):
    if not isinstance(data, dict) or len(data) > 40:
        raise ValueError("Invalid diagnostic details.")
    clean = {}
    for key, value in data.items():
        valid = (key in NUMBERS and type(value) is int and 0 <= value <= 10**9
                 or key == "error_code" and type(value) is int and -(2**31) <= value < 2**31
                 or key in BOOLEANS and type(value) is bool
                 or key in ENUMS and isinstance(value, str) and value in ENUMS[key])
        if valid:
            clean[key] = value
        elif strict:
            raise ValueError("Unsupported diagnostic detail.")
    return clean


def normalize(user_id, value, *, origin="server", strict=False):
    if _owner(user_id) is None or not isinstance(value, dict) or set(value) - FIELDS:
        raise ValueError("Invalid diagnostic event.")
    component, stage = value.get("component"), value.get("stage")
    if (not isinstance(component, str) or component not in (CLIENT_COMPONENTS if origin == "client" else COMPONENTS)
            or not isinstance(stage, str) or stage not in STAGES):
        raise ValueError("Unsupported diagnostic component or stage.")
    level, code = value.get("level", "info"), value.get("code", "")
    if not isinstance(level, str) or level not in {"info", "warning", "error"}:
        raise ValueError("Invalid diagnostic level.")
    if not isinstance(code, str) or code not in CODES:
        if strict:
            raise ValueError("Unsupported diagnostic code.")
        code = "unknown_error"
    duration = value.get("duration_ms")
    if duration is not None and (type(duration) is not int or not 0 <= duration <= 86400000):
        raise ValueError("Invalid diagnostic duration.")
    request_id = value.get("request_id", "")
    if request_id:
        if origin == "client":
            try:
                request_id = hashlib.sha256(f"native:{user_id}:{UUID(request_id)}".encode()).hexdigest()
            except (ValueError, TypeError, AttributeError):
                raise ValueError("Invalid diagnostic correlation.") from None
        elif not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f]{64}", request_id):
            raise ValueError("Invalid diagnostic correlation.")
    elif not isinstance(request_id, str):
        raise ValueError("Invalid diagnostic correlation.")
    object_type, object_id = value.get("object_type", ""), value.get("object_id", "")
    if object_type or object_id:
        if not isinstance(object_type, str) or object_type not in OBJECTS:
            raise ValueError("Invalid diagnostic object.")
        try:
            identifier = UUID(str(object_id))
        except (ValueError, TypeError, AttributeError):
            raise ValueError("Invalid diagnostic object.") from None
        model, owner_field = OBJECTS[object_type]
        if not model.objects.filter(pk=identifier, **{owner_field: user_id}).exists():
            raise ValueError("Diagnostic object is not owned by this account.")
        object_id = str(identifier)
    elif not isinstance(object_type, str) or not isinstance(object_id, str):
        raise ValueError("Invalid diagnostic object.")
    return {"origin": origin, "component": component, "stage": stage, "level": level, "code": code,
        "duration_ms": duration, "request_id": request_id, "object_type": object_type, "object_id": object_id,
        "details": _details(value.get("details", {}), strict=strict)}


def status(user_id):
    row = models.DiagnosticSetting.objects.filter(user_id=user_id).first()
    now = timezone.now()
    return {"enabled": bool(row and row.enabled and row.expires_at and row.expires_at > now),
        "expires_at": row.expires_at.isoformat() if row and row.expires_at else None,
        "retention_days": RETENTION_DAYS, "max_events": MAX_EVENTS,
        "event_count": models.DiagnosticEvent.objects.filter(user_id=user_id,
            created_at__gte=now - timedelta(days=RETENTION_DAYS)).count()}


def set_enabled(user_id, enabled):
    if _owner(user_id) is None or type(enabled) is not bool:
        raise ValueError("Invalid debug setting.")
    now = timezone.now()
    with transaction.atomic():
        row, _ = models.DiagnosticSetting.objects.select_for_update().get_or_create(user_id=user_id)
        row.enabled = enabled
        row.expires_at = now + timedelta(days=RETENTION_DAYS) if enabled else None
        row.save(update_fields=["enabled", "expires_at", "updated_at"])
        models.DiagnosticEvent.objects.create(user_id=user_id, origin="server", component="diagnostics",
            stage="enabled" if enabled else "disabled", details={"enabled": enabled})
        _prune_owner(user_id)
        row.event_count = models.DiagnosticEvent.objects.filter(user_id=user_id).count()
        row.save(update_fields=["event_count"])
    with _cache_lock:
        _disabled.pop(user_id, None)
    return status(user_id)


def _prune_owner(user_id):
    models.DiagnosticEvent.objects.filter(user_id=user_id,
        created_at__lt=timezone.now() - timedelta(days=RETENTION_DAYS)).delete()
    excess = list(models.DiagnosticEvent.objects.filter(user_id=user_id).order_by("-created_at", "-pk")
        .values_list("pk", flat=True)[MAX_EVENTS:MAX_EVENTS + MAX_BATCH + 1])
    if excess:
        models.DiagnosticEvent.objects.filter(user_id=user_id, pk__in=excess).delete()


def _store(user_id, events):
    with transaction.atomic():
        setting = models.DiagnosticSetting.objects.select_for_update(skip_locked=True).filter(user_id=user_id,
            enabled=True, expires_at__gt=timezone.now()).first()
        if setting is None:
            return 0
        models.DiagnosticEvent.objects.bulk_create([models.DiagnosticEvent(user_id=user_id, **event) for event in events])
        # The locked counter avoids scanning five thousand rows on each event.
        # Prune only the exact overflow, at most one native batch of fifty rows.
        setting.event_count += len(events)
        if setting.event_count > MAX_EVENTS:
            excess = list(models.DiagnosticEvent.objects.filter(user_id=user_id).order_by("created_at", "pk")
                .values_list("pk", flat=True)[:setting.event_count - MAX_EVENTS])
            models.DiagnosticEvent.objects.filter(user_id=user_id, pk__in=excess).delete()
            setting.event_count -= len(excess)
        setting.save(update_fields=["event_count"])
    return len(events)


def ingest(user_id, events):
    if not isinstance(events, list) or not 1 <= len(events) <= MAX_BATCH:
        raise ValueError("Use one to fifty diagnostic events.")
    normalized = [normalize(user_id, event, origin="client", strict=True) for event in events]
    return _store(user_id, normalized)


def emit(user_id, component, stage, *, code="", duration_ms=None, request_id="", object_type="",
         object_id="", details=None, level="info"):
    """Best effort and nonthrowing, including failed or locked DB transactions."""
    if _owner(user_id) is None or connection.needs_rollback:
        return False
    with _cache_lock:
        if _disabled.get(user_id, 0) > monotonic():
            return False
    try:
        with transaction.atomic():
            if not models.DiagnosticSetting.objects.filter(user_id=user_id, enabled=True,
                    expires_at__gt=timezone.now()).exists():
                with _cache_lock:
                    _disabled[user_id] = monotonic() + 5
                    while len(_disabled) > 2048:
                        _disabled.popitem(last=False)
                return False
            event = normalize(user_id, {"component": component, "stage": stage, "code": code,
                "duration_ms": duration_ms, "request_id": request_id, "object_type": object_type,
                "object_id": str(object_id), "details": details or {}, "level": level})
            return bool(_store(user_id, [event]))
    except Exception:
        return False


def maintenance_tick():
    """Bounded autonomous TTL cleanup, at most once per worker minute."""
    global _last_maintenance
    if not _maintenance_lock.acquire(blocking=False):
        return 0
    try:
        if monotonic() - _last_maintenance < 60 or connection.needs_rollback:
            return 0
        _last_maintenance = monotonic()
        with transaction.atomic():
            cutoff = timezone.now() - timedelta(days=RETENTION_DAYS)
            owners = list(models.DiagnosticEvent.objects.filter(created_at__lt=cutoff)
                .order_by("user_id").values_list("user_id", flat=True).distinct()[:50])
            settings = list(models.DiagnosticSetting.objects.select_for_update(skip_locked=True)
                .filter(user_id__in=owners).order_by("user_id"))
            deleted = 0
            for setting in settings:
                expired = list(models.DiagnosticEvent.objects.filter(user_id=setting.user_id,
                    created_at__lt=cutoff).order_by("created_at").values_list("pk", flat=True)[:5000 - deleted])
                models.DiagnosticEvent.objects.filter(pk__in=expired).delete()
                deleted += len(expired)
                setting.event_count = models.DiagnosticEvent.objects.filter(user_id=setting.user_id).count()
                setting.save(update_fields=["event_count"])
                if deleted >= 5000:
                    break
        return deleted
    except Exception:
        return 0
    finally:
        _maintenance_lock.release()
