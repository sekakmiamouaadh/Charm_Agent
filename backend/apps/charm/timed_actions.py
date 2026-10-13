"""Durable start → observed duration → finish plans; no model calls in workers.

The AI chooses the endpoint, values and duration. This module validates and
persists that complete authorized plan before the phone can claim its start.
Only matching command observations arm a countdown. Wall-clock deadlines are
durable; the controller must remain available for actual Matter execution.
"""
import json
import logging
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import transaction, DatabaseError
from django.db.models import Q, F
from django.utils import timezone

from .home_tools import PHONE_FRESH_FOR, command_observation_verified, _command_receipt
from .models import Automation, AutomationEvent, AutomationExecution, DeviceCommand, HomeDevice

logger = logging.getLogger(__name__)


PUBLIC_FIELDS = {"title", "device_id", "action", "initial_value", "final_value", "duration_seconds"}
LIVE_COMMANDS = [DeviceCommand.Status.PENDING, DeviceCommand.Status.CLAIMED,
                 DeviceCommand.Status.ACCEPTED]
TERMINAL_COMMANDS = [DeviceCommand.Status.SUCCEEDED, DeviceCommand.Status.FAILED,
                     DeviceCommand.Status.EXPIRED, DeviceCommand.Status.CANCELLED]


def validate(user_id, data):
    """Normalize both effects without changing state or granting permission."""
    from .automations import _valid_title, _validated_actions
    if not isinstance(data, dict) or set(data) != PUBLIC_FIELDS:
        return None, "Supply a title, device, action, initial value, final value and duration."
    if not _valid_title(data["title"]):
        return None, "Give the timed action a short title (up to 160 characters)."
    seconds = data["duration_seconds"]
    if type(seconds) is not int or not 1 <= seconds <= 366 * 24 * 3600:
        return None, "The duration must be a whole number of seconds within one year."
    actions, error = _validated_actions(user_id, [
        {"tool": "control_home_device", "device_id": data["device_id"],
         "action": data["action"], "value": data[key]}
        for key in ("initial_value", "final_value")
    ])
    if error:
        return None, error
    if actions[0]["value"] == actions[1]["value"]:
        return None, "The initial and final states must differ for a timed action."
    return {"title": data["title"].strip(), "device_id": actions[0]["device_id"],
            "action": actions[0]["action"], "initial_value": actions[0]["value"],
            "final_value": actions[1]["value"], "duration_seconds": seconds}, None


def receipt(rule, status="already_exists"):
    """Facts from persisted phases, not a model's promised future effect."""
    initial_command = DeviceCommand.objects.filter(pk=rule.anchor_command_id,
        device__user_id=rule.user_id).select_related("device").first()
    final_command = DeviceCommand.objects.filter(pk=rule.followup_command_id,
        device__user_id=rule.user_id).select_related("device").first()
    initial = json.loads(_command_receipt(initial_command)) if initial_command else None
    final = json.loads(_command_receipt(final_command)) if final_command else None
    messages = {
        Automation.Phase.WAITING: "The timed plan is saved. The initial command is pending; the countdown has not started. It starts only after the requested initial state is observed.",
        Automation.Phase.ARMED: "The initial state was observed and the countdown is armed. The final action is planned for the recorded deadline; its execution is not yet confirmed.",
        Automation.Phase.FINISHING: "The final command was queued after the recorded deadline. Its resulting device state is not yet confirmed.",
        Automation.Phase.COMPLETED: "The requested final device state was observed after the timed plan's final command.",
        Automation.Phase.FAILED: "The timed plan could not be completed or verified. A device change may already have happened; check its current state before retrying.",
        Automation.Phase.CANCELLED: "Future steps of the timed plan were cancelled. Any command already dispatched may still finish; cancellation does not undo a device change.",
    }
    verified_initial = bool(initial_command and command_observation_verified(initial_command))
    verified_final = bool(final_command and command_observation_verified(final_command))
    message = messages.get(rule.phase, "The timed plan's execution could not be verified.")
    if rule.phase == Automation.Phase.WAITING and verified_initial:
        message = "The initial state was observed. The plan is waiting for countdown reconciliation; its deadline has not been recorded yet."
    elif rule.phase == Automation.Phase.COMPLETED and not verified_final:
        message = "The plan was marked complete, but a matching final observation is unavailable. Check the device's current state."
    elif rule.phase == Automation.Phase.ARMED and not verified_initial:
        message = "The plan has a recorded deadline, but its initial observation could not be verified. Check the device's current state."
    return json.dumps({"status": status, "id": str(rule.pk), "title": rule.title,
        "trigger": rule.trigger, "phase": rule.phase, "duration_seconds": rule.duration_seconds,
        "due_at": rule.due_at.isoformat() if rule.due_at else None,
        "anchor_observed_at": rule.anchor_observed_at.isoformat() if rule.anchor_observed_at else None,
        "countdown_started": rule.anchor_observed_at is not None,
        "initial_status": initial["status"] if initial else "missing",
        "final_status": final["status"] if final else None,
        "initial_observed": verified_initial, "final_observed": verified_final,
        "anchor_command_id": str(initial_command.pk) if initial_command else None,
        "followup_command_id": str(final_command.pk) if final_command else None,
        "failure_code": rule.failure_code,
        "message": message,
        "limitation": "Actual execution requires the paired controller online. Worker and phone polling can make execution later than the deadline."}, ensure_ascii=False)


def create(user_id, data, execution_key=None):
    """Commit the plan and its initial command together, before dispatch."""
    from .deepseek import account_access_allowed
    from .automations import _validated_actions
    normalized, error = validate(user_id, data)
    if error:
        return json.dumps({"status": "error", "message": error})
    if execution_key is not None and (not isinstance(execution_key, str)
            or len(execution_key) != 64 or any(ch not in "0123456789abcdef" for ch in execution_key)):
        return json.dumps({"status": "error", "message": "Invalid server execution identity."})
    with transaction.atomic():
        get_user_model().objects.select_for_update().only("pk").get(pk=user_id)
        if not account_access_allowed(user_id):
            return json.dumps({"status": "error", "message": "Home action access is no longer available."})
        if execution_key:
            remembered = AutomationExecution.objects.filter(user_id=user_id, execution_key=execution_key).first()
            if remembered:
                if (remembered.payload != normalized or remembered.automation is None
                        or remembered.automation.user_id != user_id):
                    return json.dumps({"status": "error", "message": "This execution identity cannot create another plan."})
                return receipt(remembered.automation)
            previous = Automation.objects.filter(user_id=user_id, execution_key=execution_key).first()
            if previous:
                if previous.trigger != Automation.Trigger.AFTER_COMMAND or previous.execution_payload != normalized:
                    return json.dumps({"status": "error", "message": "This execution identity belongs to a different plan."})
                return receipt(previous)
        device = HomeDevice.objects.select_for_update().filter(
            user_id=user_id, pk=normalized["device_id"]).first()
        if device is None:
            return json.dumps({"status": "error", "message": "Device not found for this account."})
        # Capabilities can change while the account/device lock is acquired.
        normalized, error = validate(user_id, normalized)
        if error:
            return json.dumps({"status": "error", "message": error})
        now = timezone.now()
        in_flight = Q(anchor_command__status__in=LIVE_COMMANDS,
                      anchor_command__expires_at__gt=now) | Q(
                      followup_command__status__in=LIVE_COMMANDS,
                      followup_command__expires_at__gt=now)
        previous = Automation.objects.filter(user_id=user_id,
            trigger=Automation.Trigger.AFTER_COMMAND, timed_device=device
            ).filter(Q(enabled=True) | in_flight).first()
        if previous:
            same_effect = all(previous.execution_payload.get(key) == normalized[key]
                              for key in PUBLIC_FIELDS - {"title"})
            if previous.enabled and same_effect:
                if execution_key:
                    AutomationExecution.objects.create(user_id=user_id, execution_key=execution_key,
                        payload=normalized, automation=previous)
                return receipt(previous)
            return json.dumps({"status": "error", "id": str(previous.pk),
                "message": "A timed plan or dispatched command for this endpoint is still active. Inspect or cancel that plan before starting another."})
        if Automation.objects.filter(user_id=user_id, enabled=True).count() >= 50:
            return json.dumps({"status": "error", "message": "The account already has 50 active automations."})
        if device.last_seen_at < now - PHONE_FRESH_FOR:
            return json.dumps({"status": "error", "message": "The paired controller is offline. No timed plan or command was created."})
        final_actions, _ = _validated_actions(user_id, [{"tool": "control_home_device",
            "device_id": str(device.pk), "action": normalized["action"], "value": normalized["final_value"]}])
        initial = DeviceCommand.objects.create(device=device, action=normalized["action"],
            value=normalized["initial_value"], expires_at=now + timedelta(seconds=60))
        rule = Automation.objects.create(user_id=user_id, title=normalized["title"],
            trigger=Automation.Trigger.AFTER_COMMAND, phase=Automation.Phase.WAITING,
            timed_device=device, timed_action=normalized["action"],
            duration_seconds=normalized["duration_seconds"], anchor_command=initial,
            actions=final_actions, execution_key=execution_key or "", execution_payload=normalized)
        AutomationEvent.objects.create(automation=rule, title=rule.title,
            command=initial, pending=True, outcome=AutomationEvent.Outcome.COMMAND_PENDING)
        if execution_key:
            AutomationExecution.objects.create(user_id=user_id, execution_key=execution_key,
                payload=normalized, automation=rule)
        return receipt(rule, "created")


def cancel_locked(rule, now):
    """Called with the plan row locked; never pretend to recall dispatch."""
    commands = list(DeviceCommand.objects.select_for_update().filter(
        pk__in=[rule.anchor_command_id, rule.followup_command_id], device__user_id=rule.user_id))
    in_flight = 0
    for command in commands:
        if command.status == DeviceCommand.Status.PENDING:
            command.status = DeviceCommand.Status.CANCELLED
            command.finished_at = now
            command.save(update_fields=["status", "finished_at"])
        elif command.status in (DeviceCommand.Status.CLAIMED, DeviceCommand.Status.ACCEPTED):
            if command.expires_at <= now:
                command.status = DeviceCommand.Status.EXPIRED
                command.finished_at = now
                command.save(update_fields=["status", "finished_at"])
            else:
                in_flight += 1
    rule.enabled = False
    rule.phase = Automation.Phase.CANCELLED
    rule.failure_code = "cancelled_in_flight" if in_flight else ""
    rule.save(update_fields=["enabled", "phase", "failure_code"])
    return {"in_flight_count": in_flight}


def _fail(rule, code, now):
    # Unclaimed commands can be withdrawn. Already dispatched commands may
    # still have physical effects, which the failure receipt states explicitly.
    DeviceCommand.objects.filter(pk__in=[rule.anchor_command_id, rule.followup_command_id],
        device__user_id=rule.user_id, status=DeviceCommand.Status.PENDING).update(
        status=DeviceCommand.Status.CANCELLED, finished_at=now)
    rule.phase = Automation.Phase.FAILED
    rule.failure_code = code
    rule.enabled = False
    rule.save(update_fields=["phase", "failure_code", "enabled"])
    AutomationEvent.objects.create(automation=rule, outcome=AutomationEvent.Outcome.PLAN_FAILED,
        title="Timed plan not completed or verified; check the device's current state")


def _expire(command, now):
    if command and command.status in LIVE_COMMANDS and command.expires_at <= now:
        command.status = DeviceCommand.Status.EXPIRED
        command.finished_at = now
        command.save(update_fields=["status", "finished_at"])


def _progress_locked(rule, now):
    from .deepseek import account_access_allowed
    from .automations import _validated_actions
    if not account_access_allowed(rule.user_id):
        _fail(rule, "access_revoked", now)
        return
    device = HomeDevice.objects.select_for_update().filter(
        user_id=rule.user_id, pk=rule.timed_device_id).first()
    if device is None:
        _fail(rule, "device_unavailable", now)
        return
    if not isinstance(rule.execution_payload, dict):
        _fail(rule, "invalid_timed_plan", now)
        return
    if rule.phase == Automation.Phase.WAITING:
        initial = DeviceCommand.objects.select_for_update().filter(pk=rule.anchor_command_id).first()
        if initial is None or initial.device_id != device.pk or initial.action != rule.timed_action:
            _fail(rule, "initial_command_missing", now)
            return
        _expire(initial, now)
        if initial.status == DeviceCommand.Status.SUCCEEDED:
            if (not command_observation_verified(initial) or initial.observed_at > now
                    or initial.value != rule.execution_payload.get("initial_value")
                    or type(rule.duration_seconds) is not int or not 1 <= rule.duration_seconds <= 366 * 24 * 3600):
                _fail(rule, "initial_observation_unverified", now)
                return
            rule.anchor_observed_at = initial.observed_at
            rule.due_at = initial.observed_at + timedelta(seconds=rule.duration_seconds)
            rule.phase = Automation.Phase.ARMED
            rule.save(update_fields=["anchor_observed_at", "due_at", "phase"])
        elif initial.status in TERMINAL_COMMANDS:
            _fail(rule, "initial_" + initial.status, now)
            return
        else:
            return
    if rule.phase == Automation.Phase.ARMED and rule.due_at is None:
        _fail(rule, "deadline_missing", now)
        return
    if rule.phase == Automation.Phase.ARMED and rule.due_at <= now:
        actions, error = _validated_actions(rule.user_id, rule.actions)
        if (error or len(actions) != 1 or actions[0].get("tool") != "control_home_device"
                or actions[0].get("device_id") != str(device.pk)
                or actions[0].get("action") != rule.timed_action
                or actions[0].get("value") != rule.execution_payload.get("final_value")):
            _fail(rule, "final_action_unavailable", now)
            return
        command = DeviceCommand.objects.create(device=device, action=rule.timed_action,
            value=actions[0]["value"], expires_at=now + timedelta(seconds=90))
        AutomationEvent.objects.create(automation=rule, title=rule.title,
            command=command, pending=True, outcome=AutomationEvent.Outcome.COMMAND_PENDING)
        rule.followup_command = command
        rule.phase = Automation.Phase.FINISHING
        rule.last_fired_at = now
        rule.save(update_fields=["followup_command", "phase", "last_fired_at"])
    elif rule.phase == Automation.Phase.FINISHING:
        command = DeviceCommand.objects.select_for_update().filter(pk=rule.followup_command_id).first()
        if command is None or command.device_id != device.pk or command.action != rule.timed_action:
            _fail(rule, "final_command_missing", now)
            return
        _expire(command, now)
        if command.status == DeviceCommand.Status.SUCCEEDED:
            if (not command_observation_verified(command) or command.observed_at > now
                    or command.value != rule.execution_payload.get("final_value")):
                _fail(rule, "final_observation_unverified", now)
                return
            rule.phase = Automation.Phase.COMPLETED
            rule.enabled = False
            rule.save(update_fields=["phase", "enabled"])
        elif command.status in TERMINAL_COMMANDS:
            _fail(rule, "final_" + command.status, now)


def progress(now=None, limit=100):
    """Reconcile ready plans with per-plan atomic, restart-safe transitions."""
    from .automations import _dispatch_candidates
    now = now or timezone.now()
    terminal = Q(anchor_command__status__in=TERMINAL_COMMANDS) | Q(
        anchor_command__expires_at__lte=now) | Q(anchor_command__isnull=True)
    final_terminal = Q(followup_command__status__in=TERMINAL_COMMANDS) | Q(
        followup_command__expires_at__lte=now) | Q(followup_command__isnull=True)
    eligible = (Q(phase=Automation.Phase.WAITING) & terminal) | Q(
        phase=Automation.Phase.ARMED, due_at__lte=now) | Q(
        phase=Automation.Phase.ARMED, due_at__isnull=True) | (
        Q(phase=Automation.Phase.FINISHING) & final_terminal)
    eligible |= ~Q(phase__in=[Automation.Phase.WAITING, Automation.Phase.ARMED,
                             Automation.Phase.FINISHING])
    candidates = Automation.objects.filter(trigger=Automation.Trigger.AFTER_COMMAND,
        enabled=True).filter(eligible).order_by(F("due_at").asc(nulls_last=True), "created_at", "pk")
    transitions = 0
    skipped_owners = set()
    for identifier, user_id in _dispatch_candidates(candidates, limit, skipped_owners):
        with transaction.atomic():
            # Account-first ordering matches controller sync/result ingestion
            # and serializes same-owner admission/cancellation. A busy owner
            # remains eligible for the next tick without delaying other homes.
            account = get_user_model().objects.select_for_update(skip_locked=True).only("pk").filter(
                pk=user_id).first()
            if account is None:
                skipped_owners.add(user_id)
                continue
            rule = Automation.objects.select_for_update(skip_locked=True).filter(
                pk=identifier, enabled=True, trigger=Automation.Trigger.AFTER_COMMAND).first()
            if rule is None:
                continue
            before = rule.phase
            if before not in (Automation.Phase.WAITING, Automation.Phase.ARMED,
                              Automation.Phase.FINISHING):
                _fail(rule, "invalid_timed_phase", now)
                transitions += 1
                continue
            try:
                with transaction.atomic():
                    _progress_locked(rule, now)
            except DatabaseError:
                # Roll back and retry later; a DB outage is not a device failure.
                raise
            except Exception as exc:
                rule.refresh_from_db()
                logger.warning("Timed plan could not progress error_type=%s", type(exc).__name__)
                _fail(rule, "invalid_timed_plan", now)
            transitions += int(before != rule.phase)
    return transitions
