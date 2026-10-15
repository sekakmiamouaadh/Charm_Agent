"""Mobile setup and scoped outbound bridge API; never accept an HA access token."""
import hashlib
import hmac
import json
import secrets
from datetime import timedelta
from time import monotonic
from functools import wraps

from django.core.exceptions import RequestDataTooBig
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import agent_memory, diagnostics, home_assistant as ha
from .device_views import _authorized_controller, _installation
from .models import HomeAssistantCommand, HomeAssistantConnection
from .views import preview_only


def _body(request):
    try:
        if int(request.META.get("CONTENT_LENGTH") or 0) > 2000000:
            return None
        raw = request.body
        if len(raw) > 2000000:
            return None
        value = json.loads(raw)
        return value if isinstance(value, dict) else None
    except (ValueError, UnicodeError, RequestDataTooBig):
        return None


@preview_only
@require_POST
def setup(request):
    data = _body(request) or {}
    installation = _installation(data.get("installation_id"))
    if not _authorized_controller(request, installation):
        return JsonResponse({"error": "Mobile controller authentication required."}, status=403)
    try:
        instance = ha.identifier(data.get("instance_id"))
        name = ha.string(data.get("name", "Home Assistant"), 100, empty=False)
    except ha.InvalidReport as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    with transaction.atomic():
        # Serialize setup per account, including the absent-connection case.
        from django.contrib.auth import get_user_model
        get_user_model().objects.select_for_update().get(pk=request.user.pk)
        connection = HomeAssistantConnection.objects.filter(user=request.user, instance_id=instance).first()
        if connection and connection.enabled and connection.installation_id != installation:
            return JsonResponse({"error": "Disconnect the existing controller before pairing another phone."}, status=409)
        if connection is None:
            if HomeAssistantConnection.objects.filter(user=request.user).count() >= 10:
                return JsonResponse({"error": "Home Assistant connection limit reached."}, status=429)
            connection = HomeAssistantConnection(user=request.user, instance_id=instance)
        connection.installation_id = installation
        connection.name = name
        connection.enabled = True
        connection.save()
    return JsonResponse({"connection_id": str(connection.pk), "name": connection.name})


@preview_only
@require_POST
def settings_action(request, pk):
    data = _body(request) or {}
    with transaction.atomic():
        connection = HomeAssistantConnection.objects.select_for_update().filter(pk=pk, user=request.user).first()
        if connection is None or not _authorized_controller(request, connection.installation_id):
            return JsonResponse({"error": "Connection not found or controller authentication required."}, status=403)
        if data.get("action") == "disconnect":
            connection.enabled = False
            connection.bridge_token_hash = ""
            connection.last_seen_at = None
            connection.save(update_fields=["enabled", "bridge_token_hash", "last_seen_at"])
            HomeAssistantCommand.objects.filter(entity__connection=connection, status__in=["queued", "sent"]).update(
                status="cancelled", finished_at=timezone.now())
            return JsonResponse({"status": "disconnected"})
        if data.get("action") == "rotate_bridge_token" and connection.enabled:
            token = secrets.token_urlsafe(48)
            connection.bridge_token_hash = hashlib.sha256(token.encode()).hexdigest()
            connection.save(update_fields=["bridge_token_hash"])
            return JsonResponse({"bridge_token": token})
    return JsonResponse({"error": "Invalid action."}, status=400)


def bridge_access(view):
    @wraps(view)
    def wrapped(request, pk, *args, **kwargs):
        from .deepseek import account_access_allowed
        connection = HomeAssistantConnection.objects.filter(pk=pk, enabled=True).first()
        if connection is None or not account_access_allowed(connection.user_id):
            return JsonResponse({"error": "Bridge access denied."}, status=403)
        header = request.META.get("HTTP_AUTHORIZATION", "")
        secret = header[7:] if header.startswith("Bearer ") else ""
        token_ok = (40 <= len(secret) <= 128 and bool(connection.bridge_token_hash)
                    and hmac.compare_digest(hashlib.sha256(secret.encode()).hexdigest(), connection.bridge_token_hash))
        # CSRF exemption is safe only because both paths require a non-cookie
        # secret. The mobile secret is also bound to its authenticated session.
        phone_ok = (request.user.is_authenticated and request.user.pk == connection.user_id
                    and _authorized_controller(request, connection.installation_id))
        if not token_ok and not phone_ok:
            return JsonResponse({"error": "Bridge authentication required."}, status=403)
        started = monotonic()
        response = view(request, connection, *args, **kwargs)
        if response.status_code >= 400:
            diagnostics.emit(connection.user_id, "home_assistant", "failed", code="http_error",
                duration_ms=max(0, int((monotonic() - started) * 1000)),
                object_type="ha_connection", object_id=connection.pk,
                details={"status_code": response.status_code, "method": "POST", "route": "home_assistant"},
                level="warning")
        response["Cache-Control"] = "private, no-store"
        return response
    return csrf_exempt(require_POST(wrapped))


@bridge_access
def sync(request, connection):
    data = _body(request)
    if data is None:
        return JsonResponse({"error": "Invalid or oversized snapshot (maximum 2 MB)."}, status=400)
    try:
        connection = ha.apply_snapshot(connection, data)
    except ha.InvalidReport as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except HomeAssistantConnection.DoesNotExist:
        return JsonResponse({"error": "Connection disconnected."}, status=409)
    # Hindsight failure must not discard the authoritative database inventory.
    memory_saved = connection.memory_hash == connection.inventory_hash
    if not memory_saved:
        transaction.on_commit(lambda: agent_memory.queue_home_assistant_inventory(connection.pk))
    device_count = connection.devices.filter(present=True).count()
    entity_count = connection.entities.filter(present=True).count()
    diagnostics.emit(connection.user_id, "home_assistant", "connected", object_type="ha_connection", object_id=connection.pk,
        details={"online": True, "count": device_count, "entity_count": entity_count})
    return JsonResponse({"status": "synced", "devices": device_count, "entities": entity_count, "memory_saved": memory_saved})


@bridge_access
def states(request, connection):
    data = _body(request)
    if data is None:
        return JsonResponse({"error": "Invalid state batch."}, status=400)
    try:
        result = ha.apply_states(connection, data)
    except ha.InvalidReport as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except HomeAssistantConnection.DoesNotExist:
        return JsonResponse({"error": "Connection disconnected."}, status=409)
    return JsonResponse({"status": "synced", **result})


@bridge_access
def poll(request, connection):
    now = timezone.now()
    with transaction.atomic():
        ha._lock_owner(connection.user_id)
        connection = HomeAssistantConnection.objects.select_for_update().get(pk=connection.pk)
        if not connection.enabled:
            return JsonResponse({"error": "Connection disconnected."}, status=409)
        # Polling proves the bridge is alive, not that HA states are current.
        HomeAssistantCommand.objects.filter(entity__connection=connection, status__in=["queued", "sent", "started"],
                                             expires_at__lte=now).update(status="expired", finished_at=now)
        commands = list(HomeAssistantCommand.objects.select_for_update().select_related("entity").filter(
            entity__connection=connection, entity__present=True, entity__disabled=False,
            status__in=["queued", "sent"], expires_at__gt=now).order_by("created_at")[:10])
        # A lost poll response must not strand an unstarted command. Sending
        # the same ID again grants no execution: the atomic started endpoint
        # still permits exactly one bridge to proceed, and started/terminal
        # commands are never returned here.
        HomeAssistantCommand.objects.filter(pk__in=[row.pk for row in commands]).update(status="sent")
    for row in commands:
        diagnostics.emit(connection.user_id, "home_assistant", "sent", object_type="ha_command", object_id=row.pk,
            duration_ms=max(0, int((now - row.created_at).total_seconds() * 1000)),
            details={"status": "sent", "retry_count": int(row.status == "sent")})
    return JsonResponse({"commands": [{"id": str(row.pk), "entity_id": row.entity.entity_id,
                         "domain": row.entity.domain, "service": row.service, "data": row.data,
                         "expires_at": row.expires_at.isoformat()} for row in commands]})


@bridge_access
def command(request, connection, command_id):
    data = _body(request) or {}
    with transaction.atomic():
        # Same lock order as snapshot/disconnect/poll.
        ha._lock_owner(connection.user_id)
        current = HomeAssistantConnection.objects.select_for_update().get(pk=connection.pk)
        row = HomeAssistantCommand.objects.select_for_update().select_related("entity").filter(
            pk=command_id, entity__connection=current).first()
        if row is None:
            return JsonResponse({"error": "Command not found."}, status=404)
        if not current.enabled:
            return JsonResponse({"error": "Connection disconnected."}, status=409)
        action = data.get("status")
        previous_status = row.status
        # Never downgrade an established receipt, including a late duplicate
        # accepted POST whose response was lost. This cannot replay the action.
        if row.status == "observed" and action == "accepted":
            return JsonResponse(ha.receipt(row))
        if row.status == action and action in {"failed", "uncertain"}:
            return JsonResponse(ha.receipt(row))
        if row.expires_at <= timezone.now():
            return JsonResponse({"error": "Command expired or disconnected."}, status=409)
        now = timezone.now()
        if action == "started":
            if row.status != "sent":
                return JsonResponse({"error": "Command already started or closed; do not replay."}, status=409)
            _, issue = ha.validate_control(current.user_id, {
                "entity_id": str(row.entity_id), "service": row.service, "data": row.data})
            if issue:
                row.status = "cancelled"
                row.finished_at = timezone.now()
                row.save(update_fields=["status", "finished_at"])
                return JsonResponse({"error": issue}, status=409)
            from . import home_skills
            skill_use = row.skill_use if hasattr(row, "skill_use") else None
            if skill_use:
                try:
                    _, desired, definition = home_skills.validate_use(current.user_id, {
                        "skill_id": str(skill_use.skill_id), "value": skill_use.value})
                    guard = ha.owned_entity(current.user_id, definition["state_entity_id"])
                    if skill_use.skill_version != skill_use.skill.version:
                        raise ValueError("The skill changed before dispatch.")
                    already = home_skills.state_value(guard, definition["state_key"]) == desired
                except ValueError as exc:
                    already = False
                    issue = str(exc)
                if already or issue:
                    row.status, row.finished_at = "cancelled", now
                    row.save(update_fields=["status", "finished_at"])
                    if already:
                        skill_use.status, skill_use.already_satisfied = "observed", True
                        skill_use.observed_at, skill_use.observation = guard.observed_at, {"value": desired}
                        skill_use.save(update_fields=["status", "already_satisfied", "observed_at", "observation"])
                    return JsonResponse({"error": "Desired state already reported; no toggle sent." if already else issue}, status=409)
            row.started_at = now
        elif action in {"accepted", "failed", "uncertain"}:
            if row.status != "started" and not (action == "accepted" and row.status == "accepted"):
                return JsonResponse({"error": "Command was not started."}, status=409)
            row.finished_at = row.finished_at or now
            if action == "accepted":
                row.accepted_at = row.accepted_at or now
        else:
            return JsonResponse({"error": "Invalid receipt."}, status=400)
        row.status = action
        if action == "failed" and data.get("failure_code") == "preflight_unavailable":
            row.observation = {"failure_code": "preflight_unavailable"}
            row.observed_at = None
        # The HA event socket can beat the REST acceptance receipt. Such an
        # observation is retained while started, but is never confirmation until
        # HA's service response has also been acknowledged. Fence newer commands
        # and stale evidence just as for the normal post-service read.
        if (action == "accepted" and row.observed_at and row.started_at
                and row.observed_at >= row.started_at and row.observed_at <= now
                and now - row.observed_at <= timedelta(seconds=5)
                and row.entity.present and not row.entity.disabled
                and row.observation.get("after_dispatch") is True
                and ha.observation_matches(row.entity.domain, row.service, row.data, row.observation)
                and HomeAssistantCommand.objects.filter(entity_id=row.entity_id).order_by(
                    "-created_at", "-pk").values_list("pk", flat=True).first() == row.pk):
            row.status = "observed"
        if action == "accepted" and "observation" in data:
            try:
                if row.status != "observed" or (isinstance(data["observation"], dict)
                        and data["observation"].get("before_service") is True):
                    ha.record_observation(row, data["observation"], now)
            except ha.InvalidReport as exc:
                return JsonResponse({"error": str(exc)}, status=400)
        row.save(update_fields=["status", "finished_at", "started_at", "accepted_at", "observed_at", "observation"])
    from .home_skills import reconcile
    reconcile(current.user_id)
    if row.status != previous_status:
        diagnostics.emit(current.user_id, "home_assistant", "failed" if row.status == "uncertain" else row.status,
            code=row.status if row.status in {"observed", "accepted", "uncertain"} else "",
            object_type="ha_command", object_id=row.pk,
            duration_ms=max(0, int((now - row.created_at).total_seconds() * 1000)),
            details={"status": row.status, "verified": ha.command_observation_verified(row)},
            level="warning" if row.status in {"failed", "uncertain"} else "info")
    return JsonResponse(ha.receipt(row))
