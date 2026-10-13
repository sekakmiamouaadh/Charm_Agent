"""Account-scoped Matter endpoint tools backed by server device records."""
import json
import time
import uuid
from datetime import timedelta

from django.db import close_old_connections, connection
from django.db.models import Count
from django.utils import timezone

from .models import DeviceCommand, HomeDevice, HomeAssistantEntity, HomeAssistantConnection
from .device_execution import admit_command, ExecutionRejected


PHONE_FRESH_FOR = timedelta(seconds=30)
STATE_FRESH_FOR = timedelta(seconds=30)
COMMAND_RECEIPT_WAIT_SECONDS = 3.5


def home_overview(user_id, *, max_chars=3200):
    """Owned household structure and tool routes, never inferred occupancy/state."""
    if not user_id:
        return ""
    now = timezone.now()
    matter = list(HomeDevice.objects.filter(user_id=user_id).values("kind").annotate(count=Count("pk")).order_by("kind"))
    connections = list(HomeAssistantConnection.objects.filter(user_id=user_id, enabled=True).order_by("pk")
                       .values("id", "name", "last_seen_at")[:10])
    rooms = list(HomeAssistantEntity.objects.filter(connection__user_id=user_id,
        connection__enabled=True, present=True, disabled=False).values("area", "domain")
        .annotate(count=Count("pk")).order_by("area", "domain"))
    payload = {"systems": [], "rooms": [], "rooms_partial": False,
               "state_source": "Use entity tools for fresh state. Rooms describe device placement, not human presence.",
               "capabilities": {"read": ["list_home_devices", "list_home_assistant_entities", "list_available_states"],
                   "act": ["control_home_device", "control_home_assistant_entity"],
                   "plan": ["schedule_action", "create_automation"]}}
    if matter:
        payload["systems"].append({"provider": "matter", "endpoints": sum(row["count"] for row in matter),
                                   "kinds": matter[:12]})
    if connections:
        payload["systems"].append({"provider": "home_assistant", "entities": sum(row["count"] for row in rooms),
            "servers": [{"id": str(row["id"]), "name": row["name"][:80],
                "bridge_online": bool(row["last_seen_at"] and row["last_seen_at"] >= now - PHONE_FRESH_FOR)}
                for row in connections]})
    grouped = {}
    for row in rooms:
        area = row["area"] or "Unassigned"
        grouped.setdefault(area, {})[row["domain"]] = row["count"]
    for area, domains in grouped.items():
        payload["rooms"].append({"name": area, "entities_by_domain": domains})
        if len(json.dumps(payload, ensure_ascii=False)) > max_chars:
            payload["rooms"].pop()
            payload["rooms_partial"] = True
            break
    # Server names are account data; even unusually many servers stay bounded.
    while len(json.dumps(payload, ensure_ascii=False)) > max_chars and payload["systems"]:
        payload["systems"].pop()
        payload["rooms_partial"] = True
    return json.dumps(payload, ensure_ascii=False)


def device_context_for_turn(user_id, *, max_chars=3000):
    """Small owned identity snapshot: saves discovery hops without inventing state.

    A partial list never establishes uniqueness. Service schemas, current state,
    access and command evidence remain the responsibility of the ordinary tools.
    """
    if not user_id:
        return ""
    max_chars = max(300, min(max_chars, 6000))
    matter = list(HomeDevice.objects.filter(user_id=user_id).order_by("name", "pk").values(
        "id", "name", "supports_on_off", "supports_level")[:17])
    ha = list(HomeAssistantEntity.objects.filter(
        connection__user_id=user_id, connection__enabled=True, present=True, disabled=False,
    ).order_by("name", "pk").values("id", "entity_id", "name", "domain", "area")[:17])
    payload = {"matter": [], "home_assistant": [], "partial": len(matter) > 16 or len(ha) > 16}
    for key, rows in (("matter", matter[:16]), ("home_assistant", ha[:16])):
        for row in rows:
            row["id"] = str(row["id"])
            payload[key].append(row)
            if len(json.dumps(payload, ensure_ascii=False)) > max_chars:
                payload[key].pop()
                payload["partial"] = True
                break
    return json.dumps(payload, ensure_ascii=False) if matter or ha else ""


def list_lights(user_id, *, limit=50):
    now = timezone.now()
    rows = list(HomeDevice.objects.filter(user_id=user_id).order_by("name", "endpoint")[:limit])
    # A command may have changed the device after its last report. Suppress a
    # recently observed value until a later report resolves that uncertainty.
    unresolved = {}
    for command in DeviceCommand.objects.filter(
        device_id__in=[row.pk for row in rows],
        status__in=[DeviceCommand.Status.CLAIMED, DeviceCommand.Status.ACCEPTED,
                    DeviceCommand.Status.FAILED, DeviceCommand.Status.EXPIRED],
        claimed_at__gte=now - STATE_FRESH_FOR,
    ).values("device_id", "action", "claimed_at", "accepted_at"):
        key = (command["device_id"], command["action"])
        at = command["accepted_at"] or command["claimed_at"]
        if key not in unresolved or unresolved[key] < at:
            unresolved[key] = at
    lights = []
    for row in rows:
        phone_online = row.last_seen_at >= now - PHONE_FRESH_FOR
        power_unresolved_at = unresolved.get((row.pk, "power"))
        brightness_unresolved_at = unresolved.get((row.pk, "brightness"))
        power_change_pending = (power_unresolved_at is not None
                                and (row.observed_at is None or row.observed_at <= power_unresolved_at))
        brightness_change_pending = (brightness_unresolved_at is not None
                                     and (row.brightness_observed_at is None
                                          or row.brightness_observed_at <= brightness_unresolved_at))
        state_fresh = (row.is_on is not None and row.observed_at is not None
                       and row.observed_at >= now - STATE_FRESH_FOR
                       and not power_change_pending)
        brightness_fresh = (row.brightness is not None
                            and row.brightness_observed_at is not None
                            and row.brightness_observed_at >= now - STATE_FRESH_FOR
                            and not brightness_change_pending)
        lights.append({
            "id": str(row.pk), "name": row.name,
            "kind": row.kind, "product_name": row.product_name,
            "endpoint": row.endpoint, "device_type": row.device_type,
            "supports_on_off": row.supports_on_off,
            "supports_level": row.supports_level,
            "phone_online": phone_online,
            "state_fresh": state_fresh,
            "brightness_fresh": brightness_fresh,
            "power_change_pending": power_change_pending,
            "brightness_change_pending": brightness_change_pending,
            "power": ("on" if row.is_on else "off") if state_fresh else "unknown",
            "last_known_power": ("on" if row.is_on else "off") if row.is_on is not None else "unknown",
            "brightness_percent": row.brightness if brightness_fresh else None,
            "last_known_brightness_percent": row.brightness,
            "last_reported": row.observed_at.isoformat() if row.observed_at else None,
            "brightness_last_reported": (row.brightness_observed_at.isoformat()
                                         if row.brightness_observed_at else None),
        })
    return json.dumps(lights)


def _find_light(user_id, identifier):
    try:
        device_id = uuid.UUID(identifier)
    except (TypeError, ValueError):
        device_id = None
    if device_id:
        return HomeDevice.objects.filter(user_id=user_id, pk=device_id).first()
    matches = list(HomeDevice.objects.filter(user_id=user_id, name__iexact=identifier)[:2])
    return matches[0] if len(matches) == 1 else None


def _error(message):
    return json.dumps({"status": "error", "message": message})


def command_observation_not_before(command):
    """An observation must follow creation, dispatch and recorded execution."""
    return max(at for at in (command.created_at, command.claimed_at, command.started_at)
               if at is not None)


def command_observation_verified(command):
    """One shared evidence predicate for receipts, alerts and timed anchors."""
    return bool(
        command.status == DeviceCommand.Status.SUCCEEDED
        and command.observed_at is not None and command.observed_value is not None
        and command.observed_at >= command_observation_not_before(command)
        and ((command.action == "power" and command.observed_value in (0, 1)
              and command.observed_value == command.value)
             or (command.action == "brightness" and abs(command.observed_value - command.value) <= 1))
    )


def _command_receipt(command):
    row = command.device
    if command.status == DeviceCommand.Status.ACCEPTED:
        status = "accepted"
    elif command.status == DeviceCommand.Status.CLAIMED:
        status = "sent"
    elif command.status == DeviceCommand.Status.PENDING:
        status = "queued"
    else:
        status = command.status
    observed_at = None
    observed_value = None
    if command.status == DeviceCommand.Status.SUCCEEDED:
        if command_observation_verified(command):
            observed_at = command.observed_at.isoformat()
            observed_value = (("on" if command.observed_value else "off")
                              if command.action == "power" else command.observed_value)
        status = "observed" if observed_at is not None else "unverified"
    messages = {
        "observed": "The requested device state was observed after the command.",
        "unverified": "The command was marked complete, but a matching observation is no longer available. Check current state.",
        "accepted": "The Matter device accepted the command; its state has not been observed yet.",
        "sent": "The phone received the command; the device response has not arrived yet.",
        "queued": "The command is queued for the paired phone.",
        "failed": f"The command failed: {command.error or 'device error'}.",
        "expired": "The command expired without a confirmed device state.",
        "cancelled": "The command was cancelled before dispatch.",
    }
    return json.dumps({
        "command_id": str(command.pk), "device_id": str(row.pk), "device": row.name,
        "action": command.action, "requested_value": command.value,
        "status": status, "message": messages.get(status, "Command status is unknown."),
        "observed_value": observed_value, "observed_at": observed_at,
        "receipt_at": command.finished_at.isoformat() if command.finished_at else None,
    })


def get_command_status(user_id, command_id):
    try:
        parsed_id = uuid.UUID(command_id)
    except (TypeError, ValueError):
        return _error("Invalid command ID.")
    command = DeviceCommand.objects.filter(pk=parsed_id, device__user_id=user_id).select_related(
        "device").first()
    if command is None:
        return _error("Command not found.")
    if command.status in (DeviceCommand.Status.PENDING, DeviceCommand.Status.CLAIMED,
                          DeviceCommand.Status.ACCEPTED) and command.expires_at <= timezone.now():
        DeviceCommand.objects.filter(pk=command.pk, status__in=[
            DeviceCommand.Status.PENDING, DeviceCommand.Status.CLAIMED,
            DeviceCommand.Status.ACCEPTED,
        ]).update(status=DeviceCommand.Status.EXPIRED, finished_at=timezone.now())
        command.refresh_from_db()
    return _command_receipt(command)


def control_light(user_id, identifier, action, value, *, execution_key=None):
    if action not in {"power", "brightness"}:
        return _error("Unsupported device action.")
    if type(value) is not int or (action == "power" and value not in (0, 1)) or (
        action == "brightness" and not 1 <= value <= 100
    ):
        return _error("Invalid device value.")
    if not isinstance(identifier, str) or not 1 <= len(identifier) <= 100:
        return _error("Invalid device ID.")
    try:
        target = str(uuid.UUID(identifier))
    except ValueError:
        target = identifier.casefold()
    def create_command():
        row = _find_light(user_id, identifier)
        if row is None:
            raise ExecutionRejected("Device not found or its name is ambiguous. List devices first.")
        if action == "power" and not row.supports_on_off:
            raise ExecutionRejected("This Matter endpoint does not expose an on/off control.")
        if action == "brightness" and not row.supports_level:
            raise ExecutionRejected("This Matter endpoint does not expose brightness control.")
        if row.last_seen_at < timezone.now() - PHONE_FRESH_FOR:
            raise ExecutionRejected("The home controller for this device is offline. Open Charm on the paired phone and try again.")
        return DeviceCommand.objects.create(device=row, action=action, value=value,
                                           expires_at=timezone.now() + timedelta(seconds=60))
    try:
        command = admit_command(user_id, execution_key, "control_home_device",
                                {"device_id": target, "action": action, "value": value}, create_command)
    except ExecutionRejected as exc:
        return _error(str(exc))
    if command.status not in {DeviceCommand.Status.PENDING, DeviceCommand.Status.CLAIMED,
                              DeviceCommand.Status.ACCEPTED}:
        return _command_receipt(command)
    # Return a truthful queued receipt promptly if the phone is slow. The
    # command remains durable and get_home_command_status can check it later.
    deadline = time.monotonic() + COMMAND_RECEIPT_WAIT_SECONDS
    while time.monotonic() < deadline:
        time.sleep(0.25)
        # Connection recycling inside a caller's transaction can discard its
        # uncommitted command and invalidate the rest of the request.
        if not connection.in_atomic_block:
            close_old_connections()
        command.refresh_from_db(fields=["status", "error", "finished_at",
                                        "observed_at", "observed_value"])
        if command.status in (DeviceCommand.Status.SUCCEEDED, DeviceCommand.Status.ACCEPTED,
                              DeviceCommand.Status.FAILED, DeviceCommand.Status.EXPIRED):
            return _command_receipt(command)
    return get_command_status(user_id, str(command.pk))


HOME_TOOLS = [
    {"type": "function", "function": {"name": "get_home_overview",
        "description": "Read this account's connected systems, rooms, entity kinds, bridge availability and available tool routes. Useful for context-aware suggestions such as bedtime or leaving home. Does not reveal current entity state or prove human presence; use focused entity tools for fresh state and capabilities. A suggestion is not permission to act.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "list_home_devices",
        "description": "List this account's paired Matter endpoints, including each switch on a multi-gang device. Power and brightness have independent freshness fields; change_pending means a command may have changed that value since the last report. Describe stale values as last known, not current. phone_online means the home controller is polling. Use the endpoint id to disambiguate devices.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "control_home_device",
        "description": "Turn a paired Matter endpoint on/off or set brightness where supported. Give a unique endpoint name directly to save a listing step, or an id from list_home_devices. The tool waits briefly for a receipt and returns the latest available status. Only observed proves a matching Matter report or read after the command. Report observed, failed or expired receipts without an immediate status recheck. queued, sent and accepted are unconfirmed results; use get_home_command_status only when further confirmation is useful, rather than automatically after every control.",
        "parameters": {"type": "object", "properties": {
            "device_id": {"type": "string"},
            "action": {"type": "string", "enum": ["power", "brightness"]},
            "value": {"type": "integer", "description": "0/1 for power, 1-100 for brightness"}},
            "required": ["device_id", "action", "value"]}}},
    {"type": "function", "function": {"name": "get_home_command_status",
        "description": "Read the latest receipt for an account-owned Matter command ID returned by control_home_device when further confirmation of a queued, sent or accepted result is useful. An observed, failed or expired receipt does not need an immediate recheck. Only status observed proves the requested state was seen after the command.",
        "parameters": {"type": "object", "properties": {
            "command_id": {"type": "string"}}, "required": ["command_id"]}}},
]


def run_home_tool(user_id, name, arguments, *, execution_key=None):
    try:
        data = json.loads(arguments)
    except (TypeError, ValueError):
        return "Invalid tool arguments."
    if not isinstance(data, dict):
        return "Invalid tool arguments."
    if name == "get_home_overview":
        return home_overview(user_id)
    if name in {"list_home_lights", "list_home_devices"}:
        return list_lights(user_id)
    if name in {"control_home_light", "control_home_device"}:
        identifier = data.get("device_id")
        if not isinstance(identifier, str) or len(identifier) > 100:
            return _error("Invalid device ID.")
        return control_light(user_id, identifier, data.get("action"), data.get("value"), execution_key=execution_key)
    if name == "get_home_command_status":
        identifier = data.get("command_id")
        if not isinstance(identifier, str) or len(identifier) > 100:
            return _error("Invalid command ID.")
        return get_command_status(user_id, identifier)
    return "Unknown tool."
