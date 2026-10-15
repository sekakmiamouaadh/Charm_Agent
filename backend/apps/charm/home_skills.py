"""Learned HA procedures with server-owned state guards and outcome learning."""
import json
import time
from datetime import timedelta
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from . import home_assistant as ha
from .models import HomeAssistantCommand, HomeSkill, HomeSkillUse


def _tool(name, description, properties, required=()):
    return {"type": "function", "function": {"name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": list(required)}}}


SKILL_TOOLS = [
    _tool("list_home_skills", "Retrieve this account's learned device procedures before rediscovering how to operate a device. Includes versions and verified success/failure counts. Skills are knowledge, not permission for unrequested actions.", {"query": {"type": "string"}, "offset": {"type": "integer"}}),
    _tool("learn_home_skill", "Save or update a reusable procedure after discovering a working method or receiving a user correction. Bind a state entity/key and a map of desired values to advertised HA actions. The server checks ownership, guards current state during use, and learns verified outcomes automatically. No scripts, credentials, or source code.", {
        "name": {"type": "string"}, "description": {"type": "string"},
        "state_entity_id": {"type": "string"}, "state_key": {"type": "string"},
        "actions": {"type": "object", "description": "Desired value -> {entity_id: owned HA UUID, service: advertised service, data: service fields}. For a power toggle, on/off can map to the same remote command; the server skips it when the desired state is already reported."},
    }, ("name", "description", "state_entity_id", "state_key", "actions")),
    _tool("use_home_skill", "Apply a learned procedure to the current user request. Reads its owned state guard, skips an already-satisfied goal, queues one matching advertised action otherwise, and learns from subsequent real HA state reports. Never blindly retry pending/uncertain results.", {
        "skill_id": {"type": "string"}, "value": {"type": "string"}}, ("skill_id", "value")),
    _tool("get_home_skill_result", "Read a learned procedure's command and matching state evidence. Can wait up to 10 seconds for asynchronous HA feedback without repeating the action.", {
        "use_id": {"type": "string"}, "wait_seconds": {"type": "number"}}, ("use_id",)),
    _tool("forget_home_skill", "Disable an owned learned procedure when the user retracts it. Does not replay or cancel an already-started action.", {"skill_id": {"type": "string"}}, ("skill_id",)),
]


def _uuid(value):
    try:
        return UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Invalid skill or entity ID.") from None


def state_value(entity, key):
    value = entity.state if key == "state" else entity.attributes.get(key)
    if isinstance(value, (str, int, float, bool)):
        return str(value).lower() if isinstance(value, bool) else str(value)
    return None


def _contains_credentials(value):
    if isinstance(value, dict):
        return any(any(part in key.lower() for part in ("password", "secret", "token", "credential")) or _contains_credentials(item) for key, item in value.items())
    if isinstance(value, list):
        return any(_contains_credentials(item) for item in value)
    if isinstance(value, str):
        from .agent_memory import redact
        return redact(value) != value
    return False


def validate_definition(user_id, data):
    target = ha.owned_entity(user_id, data.get("state_entity_id"))
    if target is None or not target.present or target.disabled:
        raise ValueError("Choose an enabled, owned Home Assistant state entity.")
    key = data.get("state_key")
    if key != "state" and key not in ha.ATTRIBUTES:
        raise ValueError("Choose an advertised safe state attribute.")
    proposed = data.get("actions")
    if not isinstance(proposed, dict) or not 1 <= len(proposed) <= 12:
        raise ValueError("A skill needs one to twelve desired values and actions.")
    actions = {}
    for value, action in proposed.items():
        if not isinstance(value, str) or not 1 <= len(value) <= 255 or not isinstance(action, dict):
            raise ValueError("Invalid desired skill value or action.")
        control, error = ha.validate_control(user_id, action, require_fresh=False)
        if error:
            raise ValueError(error)
        executor = ha.owned_entity(user_id, control["entity_id"])
        if executor.connection_id != target.connection_id:
            raise ValueError("The skill action and state guard must use the same home connection.")
        # Store only bounded advertised fields. Provider credentials are never
        # part of a reusable recipe, even if a service advertises such a field.
        if _contains_credentials(control["data"]):
            raise ValueError("Credentials cannot be stored in a learned skill.")
        actions[value] = control
    if len(json.dumps(actions)) > 16000:
        raise ValueError("Skill definition is too large.")
    return {"state_entity_id": str(target.pk), "state_key": key, "actions": actions}


def skill_info(skill):
    return {"id": str(skill.pk), "name": skill.name, "description": skill.description,
        "definition": skill.definition, "version": skill.version, "enabled": skill.enabled,
        "verified_successes": skill.successes, "unconfirmed_or_failed_uses": skill.failures}


def validate_use(user_id, data, *, require_fresh=True):
    skill = HomeSkill.objects.filter(pk=_uuid(data.get("skill_id")), user_id=user_id, enabled=True).first()
    if skill is None:
        raise ValueError("Learned skill not found.")
    value = data.get("value")
    if not isinstance(value, str) or value not in skill.definition["actions"]:
        raise ValueError("Choose a desired value from the learned skill.")
    definition = validate_definition(user_id, skill.definition)
    if require_fresh:
        _, error = ha.validate_control(user_id, definition["actions"][value])
        if error:
            raise ValueError(error)
        target = ha.owned_entity(user_id, definition["state_entity_id"])
        if not ha.entity_info(target)["state_fresh"] or target.state in {"unknown", "unavailable"} or state_value(target, definition["state_key"]) is None:
            raise ValueError("The skill needs a fresh, available state report before acting.")
    return skill, value, definition


def queue_use(user_id, data, *, execution_key=None):
    """Database-only admission: safe inside an automation transaction."""
    with transaction.atomic():
        ha._lock_owner(user_id)
        skill, value, definition = validate_use(user_id, data, require_fresh=False)
        key = execution_key or str(uuid4())
        previous = HomeSkillUse.objects.filter(user_id=user_id, execution_key=key).first()
        if previous:
            if previous.skill_id != skill.pk or previous.value != value:
                raise ValueError("Skill execution identity changed.")
            return previous
        skill, value, definition = validate_use(user_id, data)
        target = ha.owned_entity(user_id, definition["state_entity_id"])
        now = timezone.now()
        pending = HomeSkillUse.objects.filter(user_id=user_id, state_entity=target, state_key=definition["state_key"], status="pending").first()
        if pending:
            raise ValueError("Another state change is pending for this skill target. Inspect its result first.")
        already = state_value(target, definition["state_key"]) == value
        command = None
        if not already:
            action = definition["actions"][value]
            if HomeAssistantCommand.objects.filter(entity_id=action["entity_id"], status__in=["queued", "sent", "started"]).exists():
                raise ValueError("A command is already pending for this action target. Inspect it first.")
            command = HomeAssistantCommand.objects.create(entity_id=action["entity_id"], service=action["service"], data=action["data"], expires_at=now + timedelta(seconds=60))
        use = HomeSkillUse.objects.create(user_id=user_id, skill=skill, skill_version=skill.version,
            execution_key=key, state_entity=target, state_key=definition["state_key"], value=value,
            command=command, expires_at=now + timedelta(seconds=60),
            status="observed" if already else "pending", already_satisfied=already,
            observed_at=target.observed_at if already else None,
            observation={"value": value} if already else {})
        skill.last_used_at = now
        skill.save(update_fields=["last_used_at"])
        return use


def reconcile(user_id, *, limit=100, skip_locked=False):
    """Each actual state report teaches a pending use once; never replays it."""
    now = timezone.now()
    with transaction.atomic():
        if skip_locked:
            if not get_user_model().objects.select_for_update(skip_locked=True).filter(pk=user_id).exists():
                return
        else:
            ha._lock_owner(user_id)
        uses = list(HomeSkillUse.objects.select_for_update(of=("self",)).select_related("skill", "command", "state_entity__connection").filter(user_id=user_id, status="pending").order_by("created_at")[:limit])
        for use in uses:
            command, target = use.command, use.state_entity
            matched = (command and command.status in {"accepted", "observed"} and command.started_at and command.accepted_at
                and use.expires_at > now and command.expires_at > now
                and target.present and not target.disabled and target.connection.enabled
                and not HomeAssistantCommand.objects.filter(entity_id=command.entity_id, created_at__gt=command.created_at).exists()
                and not HomeAssistantCommand.objects.filter(entity_id=target.pk, created_at__gt=command.created_at).exclude(pk=command.pk).exists()
                and target.observed_at and command.started_at <= target.observed_at <= now
                and now - target.observed_at <= timedelta(seconds=5)
                and state_value(target, use.state_key) == use.value)
            if matched:
                use.status, use.observed_at = "observed", target.observed_at
                use.observation = {"value": use.value, "entity_id": target.entity_id, "state_key": use.state_key}
            elif command is None or command.status in {"failed", "cancelled", "uncertain", "expired"}:
                use.status = command.status if command else "failed"
            elif use.expires_at <= now:
                use.status = "unconfirmed"
            else:
                continue
            use.save(update_fields=["status", "observed_at", "observation"])
            skill = HomeSkill.objects.select_for_update().get(pk=use.skill_id)
            if skill.version == use.skill_version:
                if matched:
                    skill.successes += 1
                else:
                    skill.failures += 1
                skill.save(update_fields=["successes", "failures"])


def use_info(use):
    return {"use_id": str(use.pk), "skill_id": str(use.skill_id), "skill": use.skill.name,
        "status": use.status, "desired_value": use.value, "already_in_requested_state": use.already_satisfied,
        "reported_state_verified": use.status == "observed", "physical_completion_verified": False,
        "observation": use.observation or None, "observed_at": use.observed_at.isoformat() if use.observed_at else None,
        "command": ha.receipt(use.command) if use.command else None}


def run_tool(user_id, name, arguments, *, execution_key=None):
    try:
        data = json.loads(arguments) if isinstance(arguments, str) else arguments
        if not isinstance(data, dict):
            raise ValueError("Skill arguments must be an object.")
        reconcile(user_id)
        if name == "list_home_skills":
            query = str(data.get("query", ""))[:160]
            skills = HomeSkill.objects.filter(user_id=user_id, enabled=True)
            if query:
                from django.db.models import Q
                skills = skills.filter(Q(name__icontains=query) | Q(description__icontains=query))
            offset = data.get("offset", 0)
            if type(offset) is not int or not 0 <= offset <= 100:
                raise ValueError("Invalid skill page offset.")
            rows = list(skills.order_by("name", "pk")[offset:offset+9])
            items = []
            for row in rows[:8]:
                item = skill_info(row)
                item.pop("definition")
                item["description"] = row.description[:500]
                item.update(state_entity_id=row.definition["state_entity_id"], state_key=row.definition["state_key"], desired_values=list(row.definition["actions"]))
                items.append(item)
            return json.dumps({"items": items, "next_offset": offset+8 if len(rows)>8 else None})
        if name == "learn_home_skill":
            label, description = data.get("name"), data.get("description")
            if not isinstance(label, str) or not 1 <= len(label.strip()) <= 160 or not isinstance(description, str) or not 1 <= len(description) <= 1500:
                raise ValueError("Give the skill a short name and description.")
            from .agent_memory import redact
            label, description = redact(label.strip()), redact(description)
            if len(label.casefold()) > 160:
                raise ValueError("Skill name is too long.")
            with transaction.atomic():
                ha._lock_owner(user_id)
                definition = validate_definition(user_id, data)
                skill = HomeSkill.objects.filter(user_id=user_id, key=label.strip().casefold()).first()
                if skill is None:
                    if HomeSkill.objects.filter(user_id=user_id).count() >= 100:
                        raise ValueError("Skill limit reached; update or forget an existing procedure.")
                    skill = HomeSkill(user_id=user_id, key=label.strip().casefold(), name=label.strip())
                elif skill.definition != definition:
                    skill.version += 1
                    skill.successes = skill.failures = 0
                skill.definition, skill.description, skill.enabled = definition, description, True
                skill.save()
            return json.dumps({"status": "learned", **skill_info(skill)})
        if name == "use_home_skill":
            use = queue_use(user_id, data, execution_key=execution_key)
            return json.dumps(use_info(use))
        if name == "get_home_skill_result":
            use = HomeSkillUse.objects.select_related("skill", "command__entity", "state_entity").filter(pk=_uuid(data.get("use_id")), user_id=user_id).first()
            if use is None:
                raise ValueError("Skill result not found.")
            wait = data.get("wait_seconds", 0)
            if type(wait) not in (int, float) or not 0 <= wait <= 10:
                raise ValueError("Wait between zero and ten seconds.")
            deadline = time.monotonic() + wait
            while use.status == "pending" and time.monotonic() < deadline:
                time.sleep(min(.1, max(0, deadline - time.monotonic())))
                reconcile(user_id)
                use.refresh_from_db()
            return json.dumps(use_info(use))
        if name == "forget_home_skill":
            count = HomeSkill.objects.filter(pk=_uuid(data.get("skill_id")), user_id=user_id).update(enabled=False)
            if not count:
                raise ValueError("Skill not found.")
            return json.dumps({"status": "disabled"})
        raise ValueError("Unknown skill tool.")
    except (ValueError, TypeError, KeyError, ha.InvalidReport) as exc:
        return json.dumps({"status": "error", "message": str(exc)})
