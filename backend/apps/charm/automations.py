"""Durable time and state triggers with bounded, registered action executors."""
import json
import logging
from datetime import datetime, timedelta, timezone as utc_timezone
from uuid import UUID

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import DatabaseError, transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from .home_tools import _find_light
from .models import (Automation, AutomationEvent, AutomationExecution, DeviceCommand,
                     EntityState, HomeAssistantCommand,
                     HomeDevice, IntegrationEntity)


ACTION_SCHEMA = {"type": "array", "maxItems": 5, "items": {"type": "object", "properties": {
    "tool": {"type": "string", "enum": ["notify_user", "control_home_device", "control_home_assistant_entity", "use_home_skill"]},
    "skill_id": {"type": "string", "description": "Owned learned home skill UUID"},
    "desired_value": {"type": "string", "description": "Desired value advertised by this skill"},
    "message": {"type": "string", "description": "For notify_user"},
    "device_id": {"type": "string", "description": "Exact account device ID or unique name"},
    "action": {"type": "string", "enum": ["power", "brightness"]},
    "value": {"type": "integer", "description": "0/1 for power; 1-100 for brightness"},
    "entity_id": {"type": "string", "description": "Home Assistant entity UUID from its entity tools or capability metadata"},
    "service": {"type": "string", "description": "Advertised targeted Home Assistant service name, without the domain"},
    "data": {"type": "object", "description": "Advertised Home Assistant service fields; no target overrides"},
}, "required": ["tool"]}}

MAX_LIST_RESULT = 3200
logger = logging.getLogger(__name__)


class HomeSkillBusy(Exception):
    """A valid procedure is waiting for another action; never disable its watch."""


class HomeBridgeUnavailable(Exception):
    """A valid stored plan cannot dispatch during a temporary bridge outage."""


AUTOMATION_TOOLS = [
    {"type": "function", "function": {"name": "list_available_states",
        "description": "Discover account-owned entities and reported state keys before creating a watch. Results are paginated; follow next_offset or filter by name/entity_id. For entities with many states, use entity_id and state_offset to inspect further keys. Do not invent a state key.",
        "parameters": {"type": "object", "properties": {
            "offset": {"type": "integer", "description": "Entity page offset, starting at 0"},
            "name": {"type": "string", "description": "Optional device name filter"},
            "entity_id": {"type": "string", "description": "Optional exact entity ID"},
            "state_offset": {"type": "integer", "description": "State page offset for one entity"}}}}},
    {"type": "function", "function": {"name": "get_entity_state",
        "description": "Read one exact account-owned entity state and its observation age. A cached Matter value is not current if a later command has no newer observation. Use list_available_states to discover the entity ID and state key first.",
        "parameters": {"type": "object", "properties": {
            "entity_id": {"type": "string"},
            "state_key": {"type": "string"}},
            "required": ["entity_id", "state_key"]}}},
    {"type": "function", "function": {"name": "list_entity_capabilities",
        "description": "Inspect one account-owned entity's reported state keys, freshness and executable actions. Matter needs its paired phone online; Home Assistant needs its home bridge online. Other providers may be observable without control support.",
        "parameters": {"type": "object", "properties": {
            "entity_id": {"type": "string"},
            "state_offset": {"type": "integer", "description": "State-key page offset, starting at 0"}},
            "required": ["entity_id"]}}},
    {"type": "function", "function": {"name": "create_automation",
        "description": "Create a reminder or a state-change rule with up to five actions chosen by the AI from registered tools. Inspect the complete server-prepared active_automations listing when supplied, otherwise list_automations first, and reason whether an equivalent rule already exists. For watches, call list_available_states first; use exact entity_id and state_key. No actions means notify the user using title. A watch fires only while its integration reports updates; do not invent action tools.",
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string", "description": "Short user-visible alert"},
            "trigger": {"type": "string", "enum": ["at_time", "state_change"]},
            "due_at": {"type": "string", "description": "ISO 8601 timestamp with offset, for at_time"},
            "entity_id": {"type": "string", "description": "Exact ID from list_available_states"},
            "state_key": {"type": "string", "description": "Exact key from list_available_states"},
            "match": {"type": "string", "enum": ["equals", "changes"]},
            "target_value": {"type": "string", "description": "Exact reported value to match, for equals"},
            "actions": ACTION_SCHEMA},
            "required": ["title", "trigger"]}}},
    {"type": "function", "function": {"name": "list_automations",
        "description": "List this account's active reminders, state watches, and scheduled device actions. Filter by entity_id when checking a state watch, and follow next_offset if present before deciding no equivalent rule exists.",
        "parameters": {"type": "object", "properties": {
            "offset": {"type": "integer", "description": "Page offset, starting at 0"},
            "entity_id": {"type": "string", "description": "Optional exact entity ID for a state watch"}}}}},
    {"type": "function", "function": {"name": "list_automation_history",
        "description": "Check fired schedules and watches, including action outcomes and alert delivery stages. Follow next_offset for older events.",
        "parameters": {"type": "object", "properties": {
            "offset": {"type": "integer", "description": "History page offset, starting at 0"}}}}},
    {"type": "function", "function": {"name": "get_alert_delivery",
        "description": "Inspect one account alert by ID from list_automation_history. Distinguish queued, offered in an HTTP response, scheduled by iOS, and explicitly acknowledged. Scheduling does not prove display or speech.",
        "parameters": {"type": "object", "properties": {
            "event_id": {"type": "string", "description": "Exact alert ID"}},
            "required": ["event_id"]}}},
    {"type": "function", "function": {"name": "preview_automation",
        "description": "Validate and explain a proposed reminder, schedule, or state watch before creating it. This does not activate anything. For a state watch, discover exact entity and key first.",
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string"},
            "trigger": {"type": "string", "enum": ["at_time", "state_change"]},
            "delay_seconds": {"type": "integer"},
            "due_at": {"type": "string"},
            "entity_id": {"type": "string"},
            "state_key": {"type": "string"},
            "match": {"type": "string", "enum": ["equals", "changes"]},
            "target_value": {"type": "string"},
            "actions": ACTION_SCHEMA},
            "required": ["title", "trigger"]}}},
    {"type": "function", "function": {"name": "schedule_action",
        "description": "Schedule up to five actions for a future time, including mixed Matter and Home Assistant controls. Inspect the complete server-prepared active_automations listing when supplied, otherwise list_automations first, to avoid duplicates. For 'in 5 minutes', set delay_seconds=300; for a clock time, use due_at with a UTC offset. notify_user creates an app alert. control_home_device needs its Matter controller online then; control_home_assistant_entity needs its home bridge and advertised service. Other integrations need a registered executor. Never invent an unsupported action.",
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string", "description": "Short title for this schedule"},
            "actions": ACTION_SCHEMA,
            "delay_seconds": {"type": "integer", "description": "Positive delay from now, such as 300 for five minutes"},
            "due_at": {"type": "string", "description": "ISO 8601 time with UTC offset, instead of delay_seconds"}},
            "required": ["title", "actions"]}}},
    {"type": "function", "function": {"name": "execute_timed_action",
        "description": "Start an account-owned device action now, then apply a final value after the initial value is observed for duration_seconds. Use this single durable operation for requests such as turning a device on for five seconds then off; do not split the initial control and its timer into separate calls. Inspect the complete server-prepared active_automations listing when supplied, otherwise list_automations first, to avoid duplicates and resolve the endpoint from account data. The countdown starts only after a matching Matter observation, not after model reasoning. Both actions require the paired controller online; queued or accepted does not prove a state change.",
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string", "description": "Short title for this timed operation"},
            "device_id": {"type": "string", "description": "Account-owned endpoint ID or unique name"},
            "action": {"type": "string", "enum": ["power", "brightness"]},
            "initial_value": {"type": "integer", "description": "0/1 for power; 1-100 for brightness"},
            "final_value": {"type": "integer", "description": "0/1 for power; 1-100 for brightness"},
            "duration_seconds": {"type": "integer", "minimum": 1,
                                 "description": "Whole seconds after the initial matching observation"}},
            "required": ["title", "device_id", "action", "initial_value", "final_value", "duration_seconds"]}}},
    {"type": "function", "function": {"name": "cancel_automation",
        "description": "Cancel an active reminder, schedule, or state watch by its ID.",
        "parameters": {"type": "object", "properties": {"automation_id": {"type": "string"}},
                       "required": ["automation_id"]}}},
]


def _valid_title(value):
    return isinstance(value, str) and 1 <= len(value.strip()) <= 160 and not any(
        ord(char) < 32 for char in value
    )


def _due_time(data, *, allow_elapsed=False):
    """Resolve relative time against the trusted request clock, not tool latency."""
    now = timezone.now()
    delay = data.get("delay_seconds")
    raw = data.get("due_at")
    if delay is not None and raw is not None:
        return None, "Choose delay_seconds or due_at, not both."
    if delay is not None:
        if type(delay) is not int or not 1 <= delay <= 366 * 24 * 3600:
            return None, "The delay must be a whole number of seconds within one year."
        from .request_clock import current
        due = (current() or now) + timedelta(seconds=delay)
        # A short timer may expire during reasoning. Dispatch it immediately,
        # retaining its original deadline. Never silently restart its countdown.
        # Very late turns require a fresh request instead of a surprise action.
        if not allow_elapsed and due < now - timedelta(seconds=30):
            return None, "The requested deadline passed more than 30 seconds ago. Please give a new time."
        return due, None
    try:
        due = datetime.fromisoformat(raw.replace("Z", "+00:00")) if isinstance(raw, str) else None
    except ValueError:
        due = None
    if due is None or due.tzinfo is None or due.utcoffset() is None:
        return None, "Use an ISO 8601 date and time with a UTC offset."
    due = due.astimezone(utc_timezone.utc)
    if not allow_elapsed and not now < due <= now + timedelta(days=366):
        return None, "The scheduled time must be in the future and within one year."
    return due, None


def _validated_actions(user_id, proposed, *, require_fresh=False):
    """Bind a small action plan to this account before storing it."""
    if not isinstance(proposed, list) or len(proposed) > 5:
        return None, "Use at most five registered actions."
    actions = []
    for item in proposed:
        if not isinstance(item, dict):
            return None, "Invalid action."
        if item.get("tool") == "notify_user":
            message = item.get("message")
            if not _valid_title(message):
                return None, "Give each notification a short message (up to 160 characters)."
            actions.append({"tool": "notify_user", "message": message.strip()})
        elif item.get("tool") == "control_home_device":
            identifier = item.get("device_id")
            if not isinstance(identifier, str) or not 1 <= len(identifier) <= 100:
                return None, "Choose a device from list_home_devices first."
            device = _find_light(user_id, identifier)
            if device is None:
                return None, "Device not found or its name is ambiguous. List devices first."
            action, value = item.get("action"), item.get("value")
            if action not in ("power", "brightness") or type(value) is not int or (
                action == "power" and value not in (0, 1)
            ) or (action == "brightness" and not 1 <= value <= 100):
                return None, "Invalid device action or value."
            if action == "power" and not device.supports_on_off:
                return None, "This endpoint does not support on/off control."
            if action == "brightness" and not device.supports_level:
                return None, "This endpoint does not support brightness control."
            actions.append({"tool": "control_home_device", "device_id": str(device.pk),
                            "device_name": device.name, "action": action, "value": value})
        elif item.get("tool") == "use_home_skill":
            from .home_skills import validate_use
            try:
                skill, value, _ = validate_use(user_id, {"skill_id": item.get("skill_id"), "value": item.get("desired_value")}, require_fresh=require_fresh)
            except (ValueError, TypeError, KeyError) as exc:
                return None, str(exc)
            actions.append({"tool": "use_home_skill", "skill_id": str(skill.pk), "skill_name": skill.name, "desired_value": value})
        elif item.get("tool") == "control_home_assistant_entity":
            from .home_assistant import owned_entity, validate_control
            control, error = validate_control(user_id, item, require_fresh=require_fresh)
            if error:
                return None, error
            entity = owned_entity(user_id, control["entity_id"])
            actions.append({"tool": "control_home_assistant_entity", **control,
                            "entity_name": entity.name})
        else:
            return None, "That action is not connected to Charm yet."
    return actions, None


def publish_entity(user_id, provider, external_id, name, kind="", metadata=None, seen_at=None):
    """Upsert a provider-neutral account entity from an authenticated connector."""
    if not (isinstance(provider, str) and 1 <= len(provider) <= 40
            and isinstance(external_id, str) and 1 <= len(external_id) <= 120
            and isinstance(name, str) and 1 <= len(name) <= 100
            and isinstance(kind, str) and len(kind) <= 40):
        raise ValueError("Invalid integration entity")
    seen_at = seen_at or timezone.now()
    entity, _ = IntegrationEntity.objects.update_or_create(
        user_id=user_id, provider=provider, external_id=external_id,
        defaults={"name": name, "kind": kind, "metadata": metadata or {},
                  "last_seen_at": seen_at},
    )
    return entity


def publish_state(entity, key, value, observed_at):
    """Accept newer scalar reports and emit events on matching transitions only."""
    if not (isinstance(key, str) and 1 <= len(key) <= 80
            and isinstance(value, str) and len(value) <= 100
            and observed_at is not None and timezone.is_aware(observed_at)):
        raise ValueError("Invalid integration state")
    with transaction.atomic():
        # An integration can report changing attribute IDs. Bound persistent
        # keys per entity as well as the per-request attribute list.
        IntegrationEntity.objects.select_for_update().only("pk").get(pk=entity.pk)
        if (not EntityState.objects.filter(entity=entity, key=key).exists()
                and EntityState.objects.filter(entity=entity).count() >= 64):
            return 0
        state, created = EntityState.objects.select_for_update().get_or_create(
            entity=entity, key=key,
            defaults={"value": value, "observed_at": observed_at},
        )
        if created or observed_at <= state.observed_at:
            return 0
        previous = state.value
        state.value = value
        state.observed_at = observed_at
        state.save(update_fields=["value", "observed_at"])
        if previous == value:
            return 0
        rules = Automation.objects.select_for_update().filter(
            user_id=entity.user_id, entity=entity, state_key=key,
            trigger=Automation.Trigger.STATE_CHANGE, enabled=True,
        )
        fired = 0
        for rule in rules:
            if rule.match == "equals" and rule.target_value != value:
                continue
            if rule.last_fired_at and observed_at <= rule.last_fired_at:
                continue
            now = timezone.now()
            if observed_at < now - timedelta(seconds=30):
                # Replayed reports update state but must not create a new alert.
                continue
            if rule.actions and rule.last_fired_at and observed_at < rule.last_fired_at + timedelta(seconds=10):
                # Do not run device actions in a rapid feedback loop.
                continue
            _execute_actions(rule, now)
            rule.last_fired_at = observed_at
            rule.save(update_fields=["last_fired_at"])
            fired += 1
        return fired


def _page(items, offset, total):
    """Keep tool output valid JSON under the agent's context bound."""
    page = []
    for item in items:
        candidate = page + [item]
        following = offset + len(candidate)
        result = {"items": candidate, "next_offset": following if following < total else None}
        if len(json.dumps(result, ensure_ascii=False)) > MAX_LIST_RESULT:
            if not page:
                return json.dumps({"error": "One item exceeds the page limit.",
                                   "next_offset": offset + 1 if offset + 1 < total else None})
            break
        page = candidate
    following = offset + len(page)
    return json.dumps({"items": page, "next_offset": following if following < total else None},
                      ensure_ascii=False)


def _offset(value):
    return value if type(value) is int and 0 <= value <= 10000 else None


def list_available_states(user_id, offset=0, name="", entity_id=None, state_offset=0):
    if _offset(offset) is None or _offset(state_offset) is None or not isinstance(name, str) or len(name) > 100:
        return '{"error":"Invalid page or name filter."}'
    if entity_id is not None:
        try:
            entity_id = UUID(entity_id)
        except (TypeError, ValueError, AttributeError):
            return '{"error":"Invalid entity ID."}'
    now = timezone.now()
    entities = IntegrationEntity.objects.filter(user_id=user_id).order_by("name", "pk")
    if name:
        entities = entities.filter(name__icontains=name)
    if entity_id:
        entities = entities.filter(pk=entity_id)
    total = entities.count()
    rows = list(entities.prefetch_related("states")[offset:offset + 6])
    items = [{
        "entity_id": str(entity.pk), "provider": entity.provider,
        "name": entity.name, "kind": entity.kind,
        "metadata": (entity.metadata if len(json.dumps(entity.metadata, ensure_ascii=False)) <= 500 else {}),
        "last_seen_at": entity.last_seen_at.isoformat() if entity.last_seen_at else None,
        "states": [{"key": state.key, "value": state.value,
                    "observed_at": state.observed_at.isoformat(),
                    "age_seconds": max(0, int((now - state.observed_at).total_seconds()))}
                   for state in list(entity.states.all())[state_offset:state_offset + 5]],
        "next_state_offset": (state_offset + 5 if len(entity.states.all()) > state_offset + 5 else None),
    } for entity in rows]
    return _page(items, offset, total)


def get_entity_state(user_id, entity_id, state_key):
    try:
        identifier = UUID(entity_id)
    except (TypeError, ValueError, AttributeError):
        return '{"error":"Invalid entity ID."}'
    if not isinstance(state_key, str) or not 1 <= len(state_key) <= 80:
        return '{"error":"Invalid state key."}'
    state = EntityState.objects.filter(
        entity__user_id=user_id, entity_id=identifier, key=state_key,
    ).select_related("entity").first()
    if state is None:
        return '{"error":"State not found for this account."}'
    ha_target = None
    ha_value_reported = True
    if state.entity.provider == "home_assistant":
        from .ha_state_adapter import _scalar
        from .home_assistant import owned_entity
        ha_target = owned_entity(user_id, state.entity.external_id)
        if ha_target and ha_target.observed_at:
            value = _scalar(ha_target.state if state_key == "state" else ha_target.attributes.get(state_key))
            ha_value_reported = value is not None
            if value is not None:
                # EntityState is the ordered automation cursor. Read current
                # values from the provider cache without moving that cursor.
                state.value, state.observed_at = value, ha_target.observed_at
    now = timezone.now()
    age = (now - state.observed_at).total_seconds()
    status = "future_timestamp" if age < 0 else "fresh" if age <= 30 else "stale"
    latest_command = None
    if state.entity.provider == "matter" and state_key in ("matter.6.0", "matter.8.0"):
        try:
            installation, node_id, endpoint = state.entity.external_id.split(":")
            device = HomeDevice.objects.filter(
                user_id=user_id, installation_id=UUID(installation),
                node_id=node_id, endpoint=int(endpoint),
            ).first()
        except (ValueError, TypeError):
            device = None
        if device:
            action = "power" if state_key == "matter.6.0" else "brightness"
            command = DeviceCommand.objects.filter(device=device, action=action).order_by(
                "-created_at", "-pk").first()
            if command and command.created_at > state.observed_at:
                status = "unverified_after_command"
                latest_command = {
                    "id": str(command.pk), "action": command.action,
                    "requested_value": command.value, "status": command.status,
                    "created_at": command.created_at.isoformat(),
                }
    elif state.entity.provider == "home_assistant":
        if ha_target is None or not ha_target.present or ha_target.disabled or not ha_value_reported:
            status = "unavailable"
        try:
            target_id = UUID(state.entity.external_id)
        except (TypeError, ValueError, AttributeError):
            target_id = None
        command = HomeAssistantCommand.objects.filter(
            entity__connection__user_id=user_id, entity_id=target_id,
        ).order_by("-created_at", "-pk").first()
        if status != "unavailable" and command and command.created_at > state.observed_at:
            status = "unverified_after_command"
            latest_command = {"id": str(command.pk), "service": command.service,
                              "status": command.status,
                              "created_at": command.created_at.isoformat()}
    return json.dumps({
        "entity_id": str(state.entity_id), "name": state.entity.name,
        "provider": state.entity.provider, "state_key": state.key,
        "current_value": state.value if status == "fresh" else None,
        "last_observed_value": state.value,
        "observed_at": state.observed_at.isoformat(),
        "age_seconds": max(0, int(age)), "status": status,
        "latest_unverified_command": latest_command,
    }, ensure_ascii=False)


def list_entity_capabilities(user_id, entity_id, state_offset=0):
    try:
        identifier = UUID(entity_id)
    except (TypeError, ValueError, AttributeError):
        return '{"error":"Invalid entity ID."}'
    if _offset(state_offset) is None:
        return '{"error":"Invalid state page offset."}'
    entity = IntegrationEntity.objects.filter(user_id=user_id, pk=identifier).first()
    if entity is None:
        return '{"error":"Entity not found for this account."}'
    now = timezone.now()
    states = entity.states.order_by("key", "pk")
    total_states = states.count()
    rows = list(states[state_offset:state_offset + 10])
    reported = []
    for state in rows:
        if ((entity.provider == "matter" and state.key in ("matter.6.0", "matter.8.0"))
                or entity.provider == "home_assistant"):
            snapshot = json.loads(get_entity_state(user_id, str(entity.pk), state.key))
            reported.append({"key": state.key, "status": snapshot["status"],
                             "age_seconds": snapshot["age_seconds"],
                             "current_value": snapshot["current_value"],
                             "last_observed_value": snapshot["last_observed_value"]})
        else:
            age = (now - state.observed_at).total_seconds()
            fresh = 0 <= age <= 30
            reported.append({"key": state.key,
                             "status": "future_timestamp" if age < 0 else "fresh" if fresh else "stale",
                             "age_seconds": max(0, int(age)),
                             "current_value": state.value if fresh else None,
                             "last_observed_value": state.value})
    actions = []
    if entity.provider == "matter":
        try:
            installation, node_id, endpoint = entity.external_id.split(":")
            device = HomeDevice.objects.filter(
                user_id=user_id, installation_id=UUID(installation),
                node_id=node_id, endpoint=int(endpoint),
            ).first()
        except (ValueError, TypeError):
            device = None
        if device:
            if device.supports_on_off:
                actions.append({"tool": "control_home_device", "device_id": str(device.pk),
                                "action": "power", "values": [0, 1],
                                "requires_paired_controller_online": True})
            if device.supports_level:
                actions.append({"tool": "control_home_device", "device_id": str(device.pk),
                                "action": "brightness", "minimum": 1, "maximum": 100,
                                "requires_paired_controller_online": True})
    elif entity.provider == "home_assistant":
        from .home_assistant import owned_entity
        target = owned_entity(user_id, entity.external_id)
        if target is not None and target.present and not target.disabled:
            services = target.connection.services.get(target.domain, {})
            targeted = sorted(name for name, spec in services.items()
                              if isinstance(spec, dict) and spec.get("target"))
            if targeted:
                actions.append({"tool": "control_home_assistant_entity",
                                "entity_id": str(target.pk), "domain": target.domain,
                                "service_names": targeted[:8],
                                "more_services": len(targeted) > 8,
                                "inspect_fields_with": "list_home_assistant_services",
                                "requires_home_bridge_online": True})
    return json.dumps({"entity_id": str(entity.pk), "provider": entity.provider,
                       "name": entity.name, "kind": entity.kind,
                       "reported_states": reported,
                       "next_state_offset": state_offset + len(rows) if total_states > state_offset + len(rows) else None,
                       "actions": actions}, ensure_ascii=False)


def _prepare_automation(user_id, data, *, allow_elapsed=False):
    """Validate a proposed plan without changing the database."""
    title = data.get("title")
    trigger = data.get("trigger")
    if not _valid_title(title):
        return None, "Give the automation a short title (up to 160 characters)."
    actions, error = _validated_actions(user_id, data.get("actions", []))
    if error:
        return None, error
    fields = {"user_id": user_id, "title": title.strip(), "trigger": trigger,
              "actions": actions}
    if trigger == Automation.Trigger.AT_TIME:
        due, error = _due_time(data, allow_elapsed=allow_elapsed)
        if error:
            return None, error
        fields["due_at"] = due
    elif trigger == Automation.Trigger.STATE_CHANGE:
        try:
            entity_id = UUID(data.get("entity_id"))
        except (TypeError, ValueError, AttributeError):
            return None, "Choose an exact entity from list_available_states first."
        entity = IntegrationEntity.objects.filter(user_id=user_id, pk=entity_id).first()
        if entity is None:
            return None, "Entity not found for this account. List available states first."
        if entity.provider == "home_assistant":
            from .home_assistant import owned_entity
            target = owned_entity(user_id, entity.external_id)
            if target is None or not target.present or target.disabled:
                return None, "The Home Assistant source entity is unavailable or disabled."
        key = data.get("state_key")
        state = EntityState.objects.filter(entity=entity, key=key).first() if isinstance(key, str) else None
        if state is None:
            return None, "State key not reported by this integration. List available states first."
        match = data.get("match")
        if match not in ("equals", "changes"):
            return None, "Choose equals or changes."
        value = data.get("target_value", "")
        if match == "equals" and (not isinstance(value, str) or not 1 <= len(value) <= 100):
            return None, "Use an exact target value for equals."
        fields.update(entity=entity, state_key=key, match=match,
                      target_value=value if match == "equals" else "")
    else:
        return None, "Unsupported trigger. Use at_time or state_change."
    return fields, None


def preview(user_id, data):
    fields, error = _prepare_automation(user_id, data)
    if error:
        return error
    entity = fields.get("entity")
    existing = None
    if fields["trigger"] == Automation.Trigger.STATE_CHANGE:
        existing = Automation.objects.filter(
            user_id=user_id, enabled=True, trigger=Automation.Trigger.STATE_CHANGE,
            entity=entity, state_key=fields["state_key"], match=fields["match"],
            target_value=fields["target_value"], actions=fields["actions"],
        ).first()
    return json.dumps({
        "status": "valid_preview", "active": False,
        "equivalent_active_id": str(existing.pk) if existing else None,
        "title": fields["title"], "trigger": fields["trigger"],
        "due_at": fields["due_at"].isoformat() if fields.get("due_at") else None,
        "entity_id": str(entity.pk) if entity else None,
        "entity": entity.name if entity else None,
        "state_key": fields.get("state_key"), "match": fields.get("match"),
        "target_value": fields.get("target_value"),
        "actions": fields["actions"],
        "delivery": "App inbox; phone alerts require the app to fetch and schedule them.",
        "requires": "Ongoing connector reports for state watches; an online paired controller for Matter or an online home bridge for Home Assistant actions.",
    }, ensure_ascii=False)


def _execution_payload(data, fields):
    """Store original timing and bound actions without mutable display labels."""
    payload = {"title": fields["title"], "trigger": fields["trigger"],
               "actions": [{key: value for key, value in action.items()
                            if key not in {"device_name", "entity_name"}} for action in fields["actions"]]}
    if fields["trigger"] == Automation.Trigger.AT_TIME:
        if data.get("delay_seconds") is not None:
            payload["delay_seconds"] = data["delay_seconds"]
        else:
            payload["due_at"] = fields["due_at"].isoformat()
    else:
        payload.update(entity_id=str(fields["entity"].pk), state_key=fields["state_key"],
                       match=fields["match"], target_value=fields["target_value"])
    return payload


def _creation_receipt(rule, status="created"):
    return json.dumps({"status": status, "id": str(rule.pk), "title": rule.title,
                       "trigger": rule.trigger, "due_at": rule.due_at.isoformat() if rule.due_at else None,
                       "entity": rule.entity.name if rule.entity_id else None,
                       "actions": rule.actions,
                       **_execution_facts(rule),
                       "limitation": "State watches require ongoing integration updates. Matter actions need the paired controller online; Home Assistant actions need its home bridge online. Accepted requests do not prove a state change."})


def current_creation_receipt(user_id, identifier, status="created"):
    """Fresh account-owned facts for a plan already created in this turn."""
    try:
        rule = Automation.objects.filter(user_id=user_id, pk=identifier).first()
    except (ValueError, TypeError, ValidationError):
        return None
    if rule is None:
        return None
    data = json.loads(_creation_receipt(rule, status))
    if rule.last_fired_at is not None:
        # One execution has at most five actions. Earlier watch firings cannot
        # masquerade as outcomes of this execution.
        events = rule.events.filter(created_at__gte=rule.last_fired_at).order_by("created_at", "pk")[:5]
        data["action_outcomes"] = [{"title": event.title, "outcome": event.outcome}
                                   for event in events]
    return json.dumps(data, ensure_ascii=False)


def _execution_facts(rule):
    """A fired plan is a recorded attempt, never proof of a device effect."""
    if rule.phase == Automation.Phase.CANCELLED:
        state = "cancelled"
    elif rule.enabled:
        state = "watching" if rule.trigger == Automation.Trigger.STATE_CHANGE else "scheduled"
    elif rule.last_fired_at is not None:
        state = "fired"
    else:
        state = "inactive"
    return {"enabled": rule.enabled, "execution_state": state,
            "last_fired_at": rule.last_fired_at.isoformat() if rule.last_fired_at else None}


def _timed_facts(rule):
    if rule.trigger != Automation.Trigger.AFTER_COMMAND:
        return {}
    from .home_tools import _command_receipt
    def status(command):
        if command is None:
            return "missing"
        if command.device.user_id != rule.user_id:
            return "unavailable"
        return json.loads(_command_receipt(command))["status"]
    return {"phase": rule.phase, "duration_seconds": rule.duration_seconds,
            "anchor_observed_at": rule.anchor_observed_at.isoformat() if rule.anchor_observed_at else None,
            "countdown_started": rule.anchor_observed_at is not None,
            "initial_status": status(rule.anchor_command),
            "final_status": status(rule.followup_command) if rule.followup_command_id else None,
            "failure_code": rule.failure_code}


def create(user_id, data, execution_key=None):
    if execution_key is not None and (not isinstance(execution_key, str)
                                      or not 1 <= len(execution_key) <= 64):
        return "Invalid execution key."
    with transaction.atomic():
        # Serialize same-account creation and server-owned request retries.
        get_user_model().objects.select_for_update().only("pk").get(pk=user_id)
        remembered = (AutomationExecution.objects.filter(user_id=user_id, execution_key=execution_key).first()
                      if execution_key else None)
        if remembered is not None and (remembered.automation_id is None
                                      or remembered.automation.user_id != user_id):
            return json.dumps({"status": "error", "message": "This execution identity cannot create another action."})
        existing = None
        if remembered is not None:
            existing = remembered.automation
        elif execution_key:
            existing = Automation.objects.filter(user_id=user_id, execution_key=execution_key).first()
        fields, error = _prepare_automation(user_id, data, allow_elapsed=existing is not None)
        if error:
            return error
        payload = _execution_payload(data, fields)
        if existing is not None:
            expected = remembered.payload if remembered is not None else existing.execution_payload
            if expected != payload or existing.trigger != fields["trigger"]:
                return json.dumps({"status": "error", "message": "This execution key belongs to a different action."})
            if remembered is None:
                AutomationExecution.objects.create(user_id=user_id, execution_key=execution_key,
                                                   payload=payload, automation=existing)
            return _creation_receipt(existing, "already_exists")
        trigger = fields["trigger"]
        actions = fields["actions"]
        if trigger == Automation.Trigger.STATE_CHANGE:
            duplicate = Automation.objects.filter(
                user_id=user_id, enabled=True, trigger=trigger, entity=fields["entity"],
                state_key=fields["state_key"], match=fields["match"],
                target_value=fields["target_value"], actions=actions,
            ).first()
            if duplicate:
                if execution_key:
                    AutomationExecution.objects.create(user_id=user_id, execution_key=execution_key,
                                                       payload=payload, automation=duplicate)
                return _creation_receipt(duplicate, "already_exists")
        if Automation.objects.filter(user_id=user_id, enabled=True).count() >= 50:
            return "The account already has 50 active automations. Cancel one first."
        if execution_key:
            fields.update(execution_key=execution_key, execution_payload=payload)
        rule = Automation.objects.create(**fields)
        if execution_key:
            AutomationExecution.objects.create(user_id=user_id, execution_key=execution_key,
                                               payload=payload, automation=rule)
    return _creation_receipt(rule)


def schedule_action(user_id, data, execution_key=None):
    if not isinstance(data.get("actions"), list) or not data["actions"]:
        return "Choose at least one registered action for this schedule."
    return create(user_id, {**data, "trigger": Automation.Trigger.AT_TIME}, execution_key)


def inspectable_rules(user_id, now=None):
    """Include fired/cancelled plans while their owned commands are still live."""
    now = now or timezone.now()
    live_commands = DeviceCommand.objects.filter(
        device__user_id=user_id,
        status__in=[DeviceCommand.Status.PENDING, DeviceCommand.Status.CLAIMED,
                    DeviceCommand.Status.ACCEPTED], expires_at__gt=now,
    ).filter(Q(automation_event__automation_id=OuterRef("pk")) |
             Q(timed_plan_start__pk=OuterRef("pk"),
               timed_plan_start__trigger=Automation.Trigger.AFTER_COMMAND) |
             Q(timed_plan_finish__pk=OuterRef("pk"),
               timed_plan_finish__trigger=Automation.Trigger.AFTER_COMMAND))
    live_ha_commands = HomeAssistantCommand.objects.filter(
        entity__connection__user_id=user_id,
        status__in=["queued", "sent", "started", "accepted"], expires_at__gt=now,
    )
    live_ha_commands = live_ha_commands.filter(Q(automation_event__automation_id=OuterRef("pk")) |
        Q(skill_use__automation_events__automation_id=OuterRef("pk")))
    return Automation.objects.filter(user_id=user_id).annotate(
        has_live_commands=Exists(live_commands) | Exists(live_ha_commands),
    ).filter(Q(enabled=True) | Q(has_live_commands=True))


def list_active(user_id, offset=0, entity_id=None):
    if _offset(offset) is None:
        return '{"error":"Invalid page offset."}'
    if entity_id is not None:
        try:
            entity_id = UUID(entity_id)
        except (TypeError, ValueError, AttributeError):
            return '{"error":"Invalid entity ID."}'
    rules = inspectable_rules(user_id).select_related(
        "entity", "anchor_command__device", "followup_command__device").order_by("created_at", "pk")
    if entity_id:
        rules = rules.filter(entity_id=entity_id)
    total = rules.count()
    rows = list(rules[offset:offset + 6])
    items = [{"id": str(rule.pk), "title": rule.title, "trigger": rule.trigger,
                        "due_at": rule.due_at.isoformat() if rule.due_at else None,
                        "entity": rule.entity.name if rule.entity_id else None,
                        "entity_id": str(rule.entity_id) if rule.entity_id else None,
                        "state_key": rule.state_key, "match": rule.match,
                        "target_value": rule.target_value,
                        "actions": rule.actions,
                        "has_live_commands": rule.has_live_commands,
                        **_execution_facts(rule), **_timed_facts(rule)} for rule in rows]
    return _page(items, offset, total)


def _event_command_status(event, user_id):
    if event.home_skill_use_id and event.home_skill_use.user_id == user_id:
        return event.home_skill_use.status
    if event.command_id and event.command.device.user_id == user_id:
        return event.command.status
    if (event.home_assistant_command_id
            and event.home_assistant_command.entity.connection.user_id == user_id):
        return event.home_assistant_command.status
    return None


def list_history(user_id, offset=0):
    if _offset(offset) is None:
        return '{"error":"Invalid history page offset."}'
    events = AutomationEvent.objects.filter(automation__user_id=user_id).select_related(
        "automation", "command__device", "home_assistant_command__entity__connection", "home_skill_use"
    ).order_by("-created_at", "-pk")
    total = events.count()
    rows = list(events[offset:offset + 6])
    return _page([{
        "id": str(event.pk), "automation_id": str(event.automation_id),
        "title": event.title, "trigger": event.automation.trigger,
        "at": event.created_at.isoformat(),
        "outcome": event.outcome,
        "command_status": _event_command_status(event, user_id),
        "plan_phase": event.automation.phase or None,
        "failure_code": event.automation.failure_code,
        **_execution_facts(event.automation),
        "delivery": (
            "acknowledged" if event.read_at else
            "notification_scheduled" if event.notification_scheduled_at else
            "offered" if event.offered_at else "queued"
        ) if not event.pending else "waiting_for_command",
    } for event in rows], offset, total)


def get_alert_delivery(user_id, identifier):
    try:
        event_id = UUID(identifier)
    except (TypeError, ValueError, AttributeError):
        return '{"error":"Invalid alert ID."}'
    event = AutomationEvent.objects.filter(
        pk=event_id, automation__user_id=user_id,
    ).select_related("automation", "command__device", "home_assistant_command__entity__connection", "home_skill_use").first()
    if event is None:
        return '{"error":"Alert not found for this account."}'
    return json.dumps({
        "event_id": str(event.pk), "title": event.title,
        "outcome": event.outcome,
        "command_status": _event_command_status(event, user_id),
        "plan_phase": event.automation.phase or None,
        "failure_code": event.automation.failure_code,
        **_execution_facts(event.automation),
        "created_at": event.created_at.isoformat(),
        "offered_at": event.offered_at.isoformat() if event.offered_at else None,
        "notification_scheduled_at": (event.notification_scheduled_at.isoformat()
                                      if event.notification_scheduled_at else None),
        "acknowledged_at": event.read_at.isoformat() if event.read_at else None,
        "shown_or_spoken_confirmed": None,
    }, ensure_ascii=False)


def cancel(user_id, identifier):
    try:
        rule_id = UUID(identifier)
    except (TypeError, ValueError, AttributeError):
        return "Invalid automation ID."
    now = timezone.now()
    with transaction.atomic():
        if get_user_model().objects.select_for_update().only("pk").filter(pk=user_id).first() is None:
            return "Active automation not found."
        rule = Automation.objects.select_for_update().filter(user_id=user_id, pk=rule_id).first()
        if rule is None:
            return "Active automation not found."
        if rule.trigger == Automation.Trigger.AFTER_COMMAND:
            if not rule.enabled and rule.phase == Automation.Phase.COMPLETED:
                return "Active automation not found."
            from . import timed_actions
            result = timed_actions.cancel_locked(rule, now)
            in_flight = result["in_flight_count"]
        else:
            commands = list(DeviceCommand.objects.select_for_update(of=("self",)).filter(
                automation_event__automation=rule, device__user_id=user_id,
                status__in=[DeviceCommand.Status.PENDING,
                    DeviceCommand.Status.CLAIMED, DeviceCommand.Status.ACCEPTED],
            ).order_by("pk"))
            in_flight = sum(command.status != DeviceCommand.Status.PENDING for command in commands)
            for command in commands:
                if command.status == DeviceCommand.Status.PENDING:
                    command.status = DeviceCommand.Status.CANCELLED
                    command.finished_at = now
                    command.save(update_fields=["status", "finished_at"])
            ha_commands = list(HomeAssistantCommand.objects.select_for_update(of=("self",)).filter(
                Q(automation_event__automation=rule) | Q(skill_use__automation_events__automation=rule),
                entity__connection__user_id=user_id,
                status__in=["queued", "sent", "started", "accepted"],
            ).order_by("pk"))
            if not rule.enabled and not commands and not ha_commands:
                return "Active automation not found."
            in_flight += sum(command.status != "queued" for command in ha_commands)
            for command in ha_commands:
                if command.status == "queued":
                    command.status = "cancelled"
                    command.finished_at = now
                    command.save(update_fields=["status", "finished_at"])
            rule.enabled = False
            rule.phase = Automation.Phase.CANCELLED
            rule.save(update_fields=["enabled", "phase"])
    from .home_skills import reconcile
    reconcile(user_id)
    if in_flight:
        return json.dumps({"status": "cancelled", "id": str(rule.pk),
                           "in_flight_count": in_flight,
                           "message": "Future actions were cancelled. A dispatched command may still finish; its device state is not confirmed by cancellation."})
    return "Automation cancelled."


def run_tool(user_id, name, arguments, execution_key=None):
    try:
        data = json.loads(arguments)
    except (TypeError, ValueError):
        return "Invalid tool arguments."
    if not isinstance(data, dict):
        return "Invalid tool arguments."
    if name == "list_available_states":
        return list_available_states(user_id, data.get("offset", 0), data.get("name", ""),
                                     data.get("entity_id"), data.get("state_offset", 0))
    if name == "get_entity_state":
        return get_entity_state(user_id, data.get("entity_id"), data.get("state_key"))
    if name == "list_entity_capabilities":
        return list_entity_capabilities(user_id, data.get("entity_id"),
                                        data.get("state_offset", 0))
    if name == "create_automation":
        return create(user_id, data, execution_key)
    if name == "schedule_action":
        return schedule_action(user_id, data, execution_key)
    if name == "execute_timed_action":
        from . import timed_actions
        return timed_actions.create(user_id, data, execution_key)
    if name == "preview_automation":
        return preview(user_id, data)
    if name == "list_automations":
        return list_active(user_id, data.get("offset", 0), data.get("entity_id"))
    if name == "list_automation_history":
        return list_history(user_id, data.get("offset", 0))
    if name == "get_alert_delivery":
        return get_alert_delivery(user_id, data.get("event_id"))
    if name == "cancel_automation":
        return cancel(user_id, data.get("automation_id"))
    return "Unknown automation tool."


def _execute_notification(rule, action, now):
    message = action.get("message")
    if not _valid_title(message):
        message = f"Couldn't run {rule.title}: invalid notification"
        AutomationEvent.objects.create(automation=rule, title=message[:160], outcome="plan_failed")
        return
    AutomationEvent.objects.create(automation=rule, title=message[:160], outcome="notification")


def _execute_matter_control(rule, action, now):
    """Queue an account-owned Matter command; its event stays hidden until settled."""
    if not isinstance(action, dict):
        AutomationEvent.objects.create(automation=rule, title="Scheduled device action was invalid",
                                       outcome="plan_failed")
        return
    try:
        device_id = UUID(action.get("device_id"))
    except (TypeError, ValueError, AttributeError):
        device_id = None
    device = HomeDevice.objects.filter(user_id=rule.user_id, pk=device_id).first()
    control, value = action.get("action"), action.get("value")
    supported = device is not None and type(value) is int and (
        (control == "power" and value in (0, 1) and device.supports_on_off)
        or (control == "brightness" and 1 <= value <= 100 and device.supports_level)
    )
    if not supported:
        AutomationEvent.objects.create(
            automation=rule, title=f"Couldn't control {action.get('device_name', 'device')}: unavailable"[:160],
            outcome="plan_failed")
        return
    command = DeviceCommand.objects.create(
        device=device, action=control, value=value,
        expires_at=now + timedelta(seconds=90),
    )
    AutomationEvent.objects.create(automation=rule, title=rule.title,
                                   command=command, pending=True, outcome="command_pending")


def _execute_home_assistant_control(rule, action, now):
    """Queue a local one-shot HA command inside the claimed plan transaction."""
    from .home_assistant import owned_entity, validate_control
    control, error = validate_control(rule.user_id, action)
    if error:
        _, structural_error = validate_control(rule.user_id, action, require_fresh=False)
        if structural_error is None:
            raise HomeBridgeUnavailable
        raise ValueError("Unavailable Home Assistant action")
    entity = owned_entity(rule.user_id, control["entity_id"])
    command = HomeAssistantCommand.objects.create(
        entity=entity, service=control["service"], data=control["data"],
        expires_at=now + timedelta(seconds=60),
    )
    AutomationEvent.objects.create(automation=rule, title=rule.title,
        home_assistant_command=command, pending=True, outcome="command_pending")


def _execute_home_skill(rule, action, now):
    from .home_skills import queue_use
    try:
        use = queue_use(rule.user_id, {"skill_id": action["skill_id"], "value": action["desired_value"]})
    except ValueError:
        from .home_skills import validate_use
        validate_use(rule.user_id, {"skill_id": action["skill_id"], "value": action["desired_value"]}, require_fresh=False)
        raise HomeSkillBusy from None
    AutomationEvent.objects.create(automation=rule, home_skill_use=use,
        title=(f"Home Assistant already reports {use.value}; no command needed" if use.already_satisfied else rule.title)[:160],
        pending=use.status == "pending", outcome="command_succeeded" if use.status == "observed" else "command_pending")


ACTION_EXECUTORS = {"use_home_skill": _execute_home_skill, "notify_user": _execute_notification,
                    "control_home_device": _execute_matter_control,
                    "control_home_assistant_entity": _execute_home_assistant_control}


def _validated_execution_actions(user_id, proposed):
    actions, error = _validated_actions(user_id, proposed, require_fresh=True)
    if not error:
        return actions
    # Freshness is a dispatch prerequisite, not a permanent defect in a saved
    # watch. Validate the complete plan without it before treating the failure
    # as transient, so missing capabilities, foreign targets and corrupt data
    # still disable invalid rules. No action from this attempt is replayed.
    _, structural_error = _validated_actions(user_id, proposed, require_fresh=False)
    if structural_error is None:
        raise HomeBridgeUnavailable
    raise ValueError("Unavailable registered action")


def _execute_registered_actions(rule, now):
    if rule.actions == []:
        AutomationEvent.objects.create(automation=rule, title=rule.title, outcome="notification")
        return
    if not isinstance(rule.actions, list) or len(rule.actions) > 5:
        raise ValueError("Invalid registered action plan")
    # Validate the entire stored plan before queuing any of its actions. A
    # corrupted tool key must not crash the worker or the Matter report path.
    if any(not isinstance(action, dict) or not isinstance(action.get("tool"), str)
           for action in rule.actions):
        raise ValueError("Invalid registered action tool")
    actions = _validated_execution_actions(rule.user_id, rule.actions)
    for action in actions:
        executor = ACTION_EXECUTORS.get(action["tool"])
        if executor:
            executor(rule, action, now)
        else:
            AutomationEvent.objects.create(
                automation=rule, title=f"Couldn't run {rule.title}: action unavailable"[:160],
                outcome="plan_failed")


def _execute_actions(rule, now):
    """Contain a plan failure without losing another plan or a device report."""
    from .deepseek import account_access_allowed
    from . import diagnostics
    diagnostics.emit(rule.user_id, "automation", "started", object_type="automation", object_id=rule.pk)
    if not account_access_allowed(rule.user_id):
        rule.enabled = False
        rule.save(update_fields=["enabled"])
        AutomationEvent.objects.create(
            automation=rule, title=f"Couldn't run {rule.title}: account access is unavailable"[:160],
            outcome="plan_failed")
        diagnostics.emit(rule.user_id, "automation", "failed", code="access_revoked",
            object_type="automation", object_id=rule.pk, level="error")
        return
    try:
        with transaction.atomic():
            _execute_registered_actions(rule, now)
        diagnostics.emit(rule.user_id, "automation", "completed", object_type="automation", object_id=rule.pk,
            details={"count": len(rule.actions) if isinstance(rule.actions, list) else 0})
    except DatabaseError:
        # No committed dispatch exists for this plan; retry after DB recovery.
        raise
    except (HomeBridgeUnavailable, HomeSkillBusy) as exc:
        # Roll back the entire mixed plan, record this missed attempt, and let
        # a recurring watch handle the next genuine transition when online.
        # A one-shot schedule remains one-shot even if its bridge is offline.
        logger.warning("Charm automation execution skipped id=%s reason=HomeBridgeUnavailable", rule.pk)
        recurring = rule.trigger == Automation.Trigger.STATE_CHANGE
        if not recurring:
            rule.enabled = False
            rule.save(update_fields=["enabled"])
        reason = "The home bridge is offline" if isinstance(exc, HomeBridgeUnavailable) else "A home action is pending or its state is not fresh"
        message = (f"{reason}; skipped {rule.title}. "
                   + ("Watch remains active for new changes." if recurring else "No actions were dispatched."))
        AutomationEvent.objects.create(automation=rule, title=message[:160], outcome="plan_failed")
        diagnostics.emit(rule.user_id, "automation", "failed", code="offline", object_type="automation",
            object_id=rule.pk, details={"enabled": recurring, "retryable": False}, level="warning")
    except Exception as exc:
        # Registered executors here only write local rows. Keep invalid plans
        # and programming failures auditable without logging account data.
        logger.warning("Charm automation execution failed id=%s reason=%s",
                       rule.pk, type(exc).__name__)
        rule.enabled = False
        rule.save(update_fields=["enabled"])
        AutomationEvent.objects.create(
            automation=rule, title=f"Couldn't run {rule.title}: action plan failed"[:160],
            outcome="plan_failed")
        diagnostics.emit(rule.user_id, "automation", "failed", code="invalid_response", object_type="automation",
            object_id=rule.pk, level="error")


def _dispatch_candidates(queryset, limit, skipped_owners):
    """Refill once around busy homes, with bounded reads and attempts."""
    remaining = max(0, limit)
    seen = set()
    for _ in range(2):
        if not remaining:
            return
        candidates = list(queryset.exclude(user_id__in=skipped_owners).exclude(pk__in=seen)
                          .values_list("pk", "user_id")[:remaining])
        for identifier, user_id in candidates:
            seen.add(identifier)
            if user_id in skipped_owners:
                continue
            yield identifier, user_id
            if user_id not in skipped_owners:
                remaining -= 1
        if not skipped_owners:
            return


def fire_due(now=None, limit=100):
    """Claim due plans once, even across worker restarts."""
    now = now or timezone.now()
    from . import timed_actions, diagnostics
    diagnostics.maintenance_tick()
    from .home_skills import reconcile
    from .models import HomeSkillUse
    owners = HomeSkillUse.objects.filter(status="pending").values_list("user_id", flat=True).distinct()[:limit]
    for user_id in owners:
        reconcile(user_id, limit=limit, skip_locked=True)
    timed_actions.progress(now=now, limit=limit)
    fired = 0
    candidates = Automation.objects.filter(
        trigger=Automation.Trigger.AT_TIME, enabled=True, due_at__lte=now,
    ).order_by("due_at", "pk")
    skipped_owners = set()
    for identifier, user_id in _dispatch_candidates(candidates, limit, skipped_owners):
        with transaction.atomic():
            # Keep controller report / cancellation account-first ordering,
            # but let another owner's due work proceed during a busy sync.
            account = get_user_model().objects.select_for_update(skip_locked=True).only("pk").filter(
                pk=user_id).first()
            if account is None:
                skipped_owners.add(user_id)
                continue
            rule = Automation.objects.select_for_update(skip_locked=True).filter(
                pk=identifier, trigger=Automation.Trigger.AT_TIME, enabled=True, due_at__lte=now,
            ).first()
            if rule is None:
                continue
            _execute_actions(rule, now)
            rule.enabled = False
            rule.last_fired_at = now
            rule.save(update_fields=["enabled", "last_fired_at"])
            fired += 1
    settle_pending_events(now=now, limit=limit)
    return fired


def _settle_home_assistant_event(event, now):
    from .home_assistant import command_observation_verified, receipt
    command = event.home_assistant_command
    if (event.command_id or command.entity.connection.user_id != event.automation.user_id):
        event.title = "Couldn't verify the scheduled Home Assistant action: entity unavailable"
        event.outcome = AutomationEvent.Outcome.PLAN_FAILED
    else:
        status = receipt(command)["status"]
        name = command.entity.name
        if status == "observed" and command_observation_verified(command):
            event.title = f"Home Assistant reports the requested state for {name}"
            event.outcome = AutomationEvent.Outcome.COMMAND_SUCCEEDED
        elif status == "cancelled":
            event.title = f"Cancelled the pending Home Assistant command for {name} before dispatch"
            event.outcome = AutomationEvent.Outcome.COMMAND_CANCELLED
        elif status == "failed":
            event.title = f"Home Assistant rejected the request for {name}"
            event.outcome = AutomationEvent.Outcome.COMMAND_FAILED
        elif status == "expired":
            event.title = f"Couldn't verify {name}: the home bridge receipt deadline expired"
            event.outcome = AutomationEvent.Outcome.COMMAND_EXPIRED
        elif status in {"uncertain", "observed"} or command.expires_at <= now:
            event.title = (f"Home Assistant accepted the request for {name}; its state is unverified"
                           if status == "accepted" else
                           f"Couldn't verify the requested Home Assistant state for {name}; do not retry automatically")
            event.outcome = AutomationEvent.Outcome.COMMAND_UNVERIFIED
        else:
            return
    event.title = event.title[:160]
    event.pending = False
    event.save(update_fields=["title", "pending", "outcome"])


def settle_pending_events(now=None, limit=100):
    """Show a device action only after confirmation, failure, or expiry."""
    from .home_tools import command_observation_verified
    now = now or timezone.now()
    with transaction.atomic():
        pending = list(AutomationEvent.objects.select_for_update(
            skip_locked=True, of=("self",)
        ).select_related("automation", "command__device",
                         "home_assistant_command__entity__connection", "home_skill_use").filter(
            pending=True,
        ).filter(
            Q(home_skill_use__isnull=False) |
            Q(command__isnull=True, home_assistant_command__isnull=True) |
            Q(command__status__in=[DeviceCommand.Status.SUCCEEDED, DeviceCommand.Status.FAILED,
                                   DeviceCommand.Status.EXPIRED, DeviceCommand.Status.CANCELLED]) |
            Q(command__expires_at__lte=now) |
            Q(home_assistant_command__status__in=["observed", "failed", "uncertain", "expired", "cancelled"]) |
            Q(home_assistant_command__expires_at__lte=now)
        ).order_by("created_at")[:limit])
        for event in pending:
            if event.home_skill_use_id:
                use = event.home_skill_use
                if use.user_id != event.automation.user_id:
                    event.title, event.outcome = "Learned action unavailable", "plan_failed"
                elif use.status == "pending":
                    continue
                elif use.status == "observed":
                    event.title, event.outcome = f"Home Assistant reports {use.value}"[:160], "command_succeeded"
                else:
                    event.title, event.outcome = "Home Assistant did not confirm the learned action", "command_unverified"
                event.pending = False
                event.save(update_fields=["title", "outcome", "pending"])
                continue
            if event.home_assistant_command_id:
                _settle_home_assistant_event(event, now)
                continue
            command = event.command
            if command is not None and command.device.user_id != event.automation.user_id:
                # A malformed event link cannot expire or reveal another
                # account's device command.
                event.title = "Couldn't verify the scheduled device action: device unavailable"
                event.pending = False
                event.outcome = AutomationEvent.Outcome.PLAN_FAILED
                event.save(update_fields=["title", "pending", "outcome"])
                continue
            if command is None:
                status = DeviceCommand.Status.FAILED
                device_name = "device"
            else:
                DeviceCommand.objects.filter(
                    pk=command.pk, status__in=[DeviceCommand.Status.PENDING,
                                               DeviceCommand.Status.CLAIMED,
                                               DeviceCommand.Status.ACCEPTED],
                    expires_at__lte=now,
                ).update(status=DeviceCommand.Status.EXPIRED, finished_at=now)
                command.refresh_from_db(fields=["status", "observed_at", "observed_value",
                                               "started_at", "claimed_at", "finished_at"])
                status = command.status
                device_name = command.device.name
            if command and command.action == "power":
                operation = "turned on" if command.value else "turned off"
            elif command and command.action == "brightness":
                operation = f"set to {command.value}%"
            else:
                operation = "updated"
            if status == DeviceCommand.Status.SUCCEEDED:
                if command_observation_verified(command):
                    title = f"{device_name} {operation}"
                    outcome = "command_succeeded"
                else:
                    title = f"Couldn't verify {device_name}: the requested state was not observed"
                    outcome = AutomationEvent.Outcome.COMMAND_UNVERIFIED
            elif status == DeviceCommand.Status.CANCELLED:
                title = f"Cancelled the pending command for {device_name} before dispatch"
                outcome = AutomationEvent.Outcome.COMMAND_CANCELLED
            elif status == DeviceCommand.Status.FAILED:
                title = f"Couldn't update {device_name}: device reported a failure"
                outcome = "command_failed"
            elif status == DeviceCommand.Status.EXPIRED:
                title = f"Couldn't update {device_name}: controller did not respond"
                outcome = "command_expired"
            else:
                continue
            event.title = title[:160]
            event.pending = False
            event.outcome = outcome
            event.save(update_fields=["title", "pending", "outcome"])
