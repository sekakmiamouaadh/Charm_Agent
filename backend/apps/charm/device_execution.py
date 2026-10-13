"""Atomic, account-owned admission for direct device tools, without action replay."""
from hashlib import sha256
import json

from django.contrib.auth import get_user_model
from django.db import transaction

from .models import DeviceActionExecution, DeviceCommand, HomeAssistantCommand


class ExecutionRejected(ValueError):
    pass


def admit_command(user_id, execution_key, tool, payload, create_command):
    """Return the existing command or atomically create one and its tombstone.

    The callback rechecks live ownership/capabilities under the account lock.
    External I/O and receipt waiting belong after this transaction commits.
    An absent referenced command never permits a new mutation with the old key.
    """
    if execution_key is not None and (not isinstance(execution_key, str)
            or not 1 <= len(execution_key) <= 256 or "\x00" in execution_key):
        raise ExecutionRejected("Invalid device execution key.")
    try:
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        raise ExecutionRejected("Invalid device action arguments.") from None
    if len(canonical) > 16000:
        raise ExecutionRejected("Device action arguments are too large.")
    fingerprint = sha256(canonical.encode("utf-8")).hexdigest()
    with transaction.atomic():
        account = get_user_model().objects.select_for_update().only("pk").filter(pk=user_id, is_active=True).first()
        if account is None:
            raise ExecutionRejected("Account is unavailable.")
        if execution_key is not None:
            previous = DeviceActionExecution.objects.select_related(
                "device_command__device", "home_assistant_command__entity__connection").filter(
                user_id=user_id, key=execution_key).first()
            if previous is not None:
                if previous.tool != tool or previous.payload_hash != fingerprint:
                    raise ExecutionRejected("This request already admitted a different device action. Do not retry it.")
                command = previous.device_command or previous.home_assistant_command
                if command is None:
                    raise ExecutionRejected("This action was already admitted; its receipt is unavailable. Do not retry it.")
                # A malformed reference cannot cross the account boundary.
                owner = (command.device.user_id if isinstance(command, DeviceCommand)
                         else command.entity.connection.user_id)
                if owner != user_id:
                    raise ExecutionRejected("The original action receipt is unavailable. Do not retry it.")
                return command
        command = create_command()
        if execution_key is not None:
            if not isinstance(command, (DeviceCommand, HomeAssistantCommand)):
                raise ExecutionRejected("Invalid device action admission.")
            DeviceActionExecution.objects.create(user_id=user_id, key=execution_key,
                tool=tool, payload_hash=fingerprint,
                device_command=command if isinstance(command, DeviceCommand) else None,
                home_assistant_command=command if isinstance(command, HomeAssistantCommand) else None)
        return command
