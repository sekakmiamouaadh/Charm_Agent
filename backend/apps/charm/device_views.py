"""Authenticated phone-to-agent state bridge; Matter keys never leave the phone."""
import json
import hashlib
import hmac
import math
import uuid
from datetime import timedelta

from django.db import transaction
from django.contrib.auth import get_user_model
from django.core.exceptions import RequestDataTooBig
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import automations
from .home_tools import command_observation_not_before
from .models import DeviceCommand, HomeDevice
from apps.accounts.models import MatterController, MobileSession
from .views import preview_only


def _body(request):
    try:
        if int(request.META.get("CONTENT_LENGTH") or 0) > 262144:
            return None
        raw = request.body
    except (ValueError, RequestDataTooBig):
        return None
    if len(raw) > 262144:
        return None
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError):
        return None
    return value if isinstance(value, dict) else None


def _installation(value):
    try:
        return uuid.UUID(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _authorized_controller(request, install):
    """A web login alone cannot claim or confirm a phone's Matter reports."""
    token = request.META.get("HTTP_X_CHARM_MATTER_TOKEN", "")
    if (not install or not isinstance(token, str) or not 40 <= len(token) <= 128
            or not request.session.session_key):
        return False
    now = timezone.now()
    session = MobileSession.objects.filter(
        user=request.user, matter_installation_id=install,
        session_key=request.session.session_key, revoked_at__isnull=True,
        expires_at__gt=now, last_used_at__gt=now - timedelta(days=30),
    ).first()
    if not session:
        return False
    controller = MatterController.objects.filter(
        user=request.user, installation_id=install,
    ).only("token_hash").first()
    return bool(controller and hmac.compare_digest(
        controller.token_hash, hashlib.sha256(token.encode("utf-8")).hexdigest()))


def _light(value):
    if not isinstance(value, dict):
        return None
    node = value.get("node_id")
    name = value.get("name")
    endpoint = value.get("endpoint")
    power = value.get("is_on")
    brightness = value.get("brightness")
    report_age = value.get("report_age_seconds")
    brightness_age = value.get("brightness_report_age_seconds")
    observation_source = value.get("observation_source")
    kind = value.get("kind", "light")
    product_name = value.get("product_name", "")
    device_type = value.get("device_type")
    supports_on_off = value.get("supports_on_off", True)
    supports_level = value.get("supports_level", brightness is not None)
    attributes = value.get("attributes", [])
    if (not isinstance(node, str) or not node.isascii() or not node.isdecimal()
            or not 1 <= len(node) <= 20 or not 1 <= int(node) < 2**64
            or not isinstance(name, str) or not 1 <= len(name.strip()) <= 100
            or type(endpoint) is not int or not 1 <= endpoint <= 65535
            or power is not None and type(power) is not bool
            or brightness is not None and (type(brightness) is not int or not 1 <= brightness <= 100)
            or (power is None and report_age is not None)
            or (brightness is None and brightness_age is not None)
            or (power is not None and (type(report_age) not in (int, float)
                or report_age < 0 or report_age > 1_000_000_000 or not math.isfinite(report_age)))
            or (brightness_age is not None and (type(brightness_age) not in (int, float)
                or brightness_age < 0 or brightness_age > 1_000_000_000
                or not math.isfinite(brightness_age)))
            or (brightness is not None and observation_source == "matter" and
                brightness_age is None)
            or observation_source not in (None, "matter")
            or kind not in ("light", "switch", "device")
            or not isinstance(product_name, str) or len(product_name) > 100
            or device_type is not None and (type(device_type) is not int or not 0 <= device_type <= 2**32 - 1)
            or type(supports_on_off) is not bool or type(supports_level) is not bool
            or not isinstance(attributes, list) or len(attributes) > 32
            or any(not isinstance(item, dict)
                   or type(item.get("cluster_id")) is not int
                   or not 0 <= item["cluster_id"] <= 2**32 - 1
                   or type(item.get("attribute_id")) is not int
                   or not 0 <= item["attribute_id"] <= 2**32 - 1
                   or not isinstance(item.get("value"), str)
                   or len(item["value"]) > 100
                   or type(item.get("report_age_seconds")) not in (int, float)
                   or not 0 <= item["report_age_seconds"] <= 86400
                   or not math.isfinite(item["report_age_seconds"])
                   for item in attributes)
            or len({(item["cluster_id"], item["attribute_id"]) for item in attributes}) != len(attributes)):
        return None
    return {"node_id": node, "name": name.strip(), "endpoint": endpoint,
            "is_on": power, "brightness": brightness, "report_age_seconds": report_age,
            "brightness_report_age_seconds": brightness_age,
            "observation_source": observation_source,
            "kind": kind, "product_name": product_name, "device_type": device_type,
            "supports_on_off": supports_on_off, "supports_level": supports_level,
            "attributes": attributes}


@preview_only
@require_POST
def sync_devices(request):
    data = _body(request)
    install = _installation(data.get("installation_id")) if data else None
    if not _authorized_controller(request, install):
        return JsonResponse({"error": "Matter controller authentication required."}, status=403)
    lights = data.get("lights") if data else None
    if (not install or not isinstance(lights, list) or len(lights) > 50
            or any(_light(light) is None for light in lights)):
        return JsonResponse({"error": "Invalid device report."}, status=400)
    lights = [_light(light) for light in lights]
    if len({(light["node_id"], light["endpoint"]) for light in lights}) != len(lights):
        return JsonResponse({"error": "Duplicate device."}, status=400)
    now = timezone.now()
    with transaction.atomic():
        get_user_model().objects.select_for_update().only("pk").get(pk=request.user.pk)
        existing = set(HomeDevice.objects.filter(user=request.user).values_list(
            "installation_id", "node_id", "endpoint"))
        incoming = {(install, light["node_id"], light["endpoint"]) for light in lights}
        if len(existing | incoming) > 200:
            return JsonResponse({"error": "Device limit reached for this account."}, status=429)
        reported_device_ids = []
        for light in lights:
            verified = light["observation_source"] == "matter"
            observed_at = (now - timedelta(seconds=light["report_age_seconds"])
                           if verified and light["is_on"] is not None else None)
            brightness_at = (now - timedelta(seconds=light["brightness_report_age_seconds"])
                             if verified and light["brightness"] is not None else None)
            details = {"name": light["name"], "kind": light["kind"],
                       "product_name": light["product_name"],
                       "device_type": light["device_type"],
                       "supports_on_off": light["supports_on_off"],
                       "supports_level": light["supports_level"]}
            device, created = HomeDevice.objects.select_for_update().get_or_create(
                user=request.user, installation_id=install, node_id=light["node_id"],
                endpoint=light["endpoint"],
                defaults={**details, "is_on": light["is_on"] if observed_at else None,
                          "brightness": light["brightness"] if brightness_at else None,
                          "observed_at": observed_at,
                          "brightness_observed_at": brightness_at},
            )
            accepted_power = created and observed_at is not None
            accepted_brightness = created and brightness_at is not None
            if not created:
                for field, value in details.items():
                    setattr(device, field, value)
                if observed_at is not None and (device.observed_at is None or observed_at >= device.observed_at):
                    device.is_on = light["is_on"]
                    device.observed_at = observed_at
                    accepted_power = True
                if (brightness_at is not None and (device.brightness_observed_at is None
                                                   or brightness_at >= device.brightness_observed_at)):
                    device.brightness = light["brightness"]
                    device.brightness_observed_at = brightness_at
                    accepted_brightness = True
                device.save()  # Also refresh the controller heartbeat.
            entity = automations.publish_entity(
                request.user.pk, "matter", f"{install}:{light['node_id']}:{light['endpoint']}",
                light["name"], light["kind"],
                {"product_name": light["product_name"], "device_type": light["device_type"]}, now,
            )
            if accepted_power:
                automations.publish_state(entity, "matter.6.0",
                                          "true" if light["is_on"] else "false", observed_at)
            if accepted_brightness:
                automations.publish_state(entity, "matter.8.0", str(light["brightness"]), brightness_at)
            for attribute in light["attributes"] if verified else []:
                if (attribute["cluster_id"], attribute["attribute_id"]) in ((6, 0), (8, 0)):
                    # These control attributes are already normalized above.
                    continue
                attribute_at = now - timedelta(seconds=attribute["report_age_seconds"])
                automations.publish_state(
                    entity, f"matter.{attribute['cluster_id']}.{attribute['attribute_id']}",
                    attribute["value"], attribute_at,
                )
            reported_device_ids.append(device.pk)
            # Only a source-marked Matter report or read can complete a command.
            # Older app versions can keep the controller heartbeat alive, but
            # their optimistic state payloads are not confirmation evidence.
            if accepted_power or accepted_brightness:
                for command in DeviceCommand.objects.select_for_update().filter(
                    device=device, status=DeviceCommand.Status.ACCEPTED,
                    started_at__isnull=False,
                    expires_at__gt=now,
                ):
                    matches = (
                        command.action == "power" and accepted_power
                        and observed_at >= command_observation_not_before(command)
                        and command.value == int(light["is_on"])
                    ) or (
                        command.action == "brightness" and accepted_brightness
                        and brightness_at >= command_observation_not_before(command)
                        and abs(command.value - light["brightness"]) <= 1
                    )
                    if matches:
                        command.status = DeviceCommand.Status.SUCCEEDED
                        command.observed_at = (observed_at if command.action == "power"
                                               else brightness_at)
                        command.observed_value = (int(light["is_on"]) if command.action == "power"
                                                  else light["brightness"])
                        command.finished_at = now
                        command.save(update_fields=["status", "observed_at", "observed_value",
                                                    "finished_at"])
        DeviceCommand.objects.filter(
            device__user=request.user, device__installation_id=install,
            status__in=[DeviceCommand.Status.PENDING, DeviceCommand.Status.CLAIMED,
                        DeviceCommand.Status.ACCEPTED],
            expires_at__lte=now,
        ).update(status=DeviceCommand.Status.EXPIRED, finished_at=now)
        # Claiming is idempotent: if the acknowledgement was lost, absolute
        # power/level commands can be delivered again until they expire.
        commands = list(DeviceCommand.objects.select_for_update().filter(
            device__user=request.user, device__installation_id=install,
            device_id__in=reported_device_ids,
            status__in=[DeviceCommand.Status.PENDING, DeviceCommand.Status.CLAIMED],
            expires_at__gt=now,
        ).select_related("device").order_by("created_at")[:10])
        for command in commands:
            if command.status == DeviceCommand.Status.PENDING:
                command.status = DeviceCommand.Status.CLAIMED
                command.claimed_at = now
                command.save(update_fields=["status", "claimed_at"])
    return JsonResponse({"commands": [
        {"id": str(command.pk), "node_id": command.device.node_id,
         "endpoint": command.device.endpoint,
         "action": command.action, "value": command.value}
        for command in commands
    ]})


@preview_only
@require_POST
def command_result(request, pk):
    try:
        command_id = uuid.UUID(str(pk))
    except ValueError:
        return JsonResponse({"error": "Command not found."}, status=404)
    data = _body(request)
    install = _installation(data.get("installation_id")) if data else None
    if not _authorized_controller(request, install):
        return JsonResponse({"error": "Matter controller authentication required."}, status=403)
    confirmed = data.get("confirmed", False) if data else False
    if (not install or type(data.get("succeeded")) is not bool
            or type(confirmed) is not bool or confirmed and not data["succeeded"]
            or not isinstance(data.get("error", ""), str)
            or len(data.get("error", "")) > 160):
        return JsonResponse({"error": "Invalid command result."}, status=400)
    report_age = data.get("report_age_seconds")
    command_age = data.get("command_age_seconds")
    if confirmed and (type(report_age) not in (int, float) or not math.isfinite(report_age)
                      or not 0 <= report_age <= 1_000_000_000):
        return JsonResponse({"error": "A recent Matter observation is required."}, status=400)
    if command_age is not None and (type(command_age) not in (int, float)
                                    or not math.isfinite(command_age)
                                    or not 0 <= command_age <= 1_000_000_000):
        return JsonResponse({"error": "Invalid Matter command timing."}, status=400)
    with transaction.atomic():
        # Match sync/create/worker lock ordering: account, then command/device.
        # Receipt ingestion cannot deadlock a timed-plan transition for this owner.
        get_user_model().objects.select_for_update().only("pk").get(pk=request.user.pk)
        command = DeviceCommand.objects.select_for_update().filter(
            pk=command_id, device__user=request.user, device__installation_id=install,
        ).first()
        if command is None:
            return JsonResponse({"error": "Command not found."}, status=404)
        if command.status in [DeviceCommand.Status.SUCCEEDED, DeviceCommand.Status.FAILED,
                              DeviceCommand.Status.EXPIRED, DeviceCommand.Status.CANCELLED]:
            return JsonResponse({"status": command.status})
        now = timezone.now()
        if command.expires_at <= now:
            command.status = DeviceCommand.Status.EXPIRED
            command.finished_at = now
            command.save(update_fields=["status", "finished_at"])
            return JsonResponse({"status": command.status})
        if command.status not in (DeviceCommand.Status.CLAIMED, DeviceCommand.Status.ACCEPTED):
            return JsonResponse({"error": "Command has not been claimed."}, status=409)
        if not data["succeeded"]:
            command.status = DeviceCommand.Status.FAILED
            command.error = data.get("error", "")
            command.finished_at = now
            command.save(update_fields=["status", "error", "finished_at"])
            return JsonResponse({"status": command.status})
        if command_age is not None and command.started_at is None:
            started_at = now - timedelta(seconds=command_age)
            if command.claimed_at and started_at < command.claimed_at - timedelta(seconds=1):
                return JsonResponse({"error": "Command timing predates dispatch."}, status=400)
            command.started_at = started_at
        if not confirmed:
            if command.status != DeviceCommand.Status.ACCEPTED:
                command.status = DeviceCommand.Status.ACCEPTED
                command.accepted_at = now
                command.save(update_fields=["status", "accepted_at", "started_at"])
            elif command_age is not None and command.started_at is not None:
                command.save(update_fields=["started_at"])
            return JsonResponse({"status": command.status})
        if command.action == "power":
            matches = type(data.get("is_on")) is bool and data["is_on"] == bool(command.value)
        else:
            brightness = data.get("brightness")
            matches = (type(brightness) is int and 1 <= brightness <= 100
                       and abs(brightness - command.value) <= 1)
        if not matches:
            return JsonResponse({"error": "Reported state does not match the command."}, status=400)
        observed_at = now - timedelta(seconds=report_age)
        if observed_at < command_observation_not_before(command):
            return JsonResponse({"error": "Observation predates the command."}, status=400)
        device = HomeDevice.objects.select_for_update().get(pk=command.device_id)
        if command.action == "power":
            newer = device.observed_at is None or observed_at >= device.observed_at
            if newer:
                device.is_on = data["is_on"]
                device.observed_at = observed_at
                device.save(update_fields=["is_on", "observed_at"])
        else:
            newer = (device.brightness_observed_at is None
                     or observed_at >= device.brightness_observed_at)
            if newer:
                device.brightness = data["brightness"]
                device.brightness_observed_at = observed_at
                device.save(update_fields=["brightness", "brightness_observed_at"])
        if newer:
            entity = automations.publish_entity(
                request.user.pk, "matter",
                f"{install}:{device.node_id}:{device.endpoint}",
                device.name, device.kind,
                {"product_name": device.product_name, "device_type": device.device_type},
                now,
            )
            if command.action == "power":
                automations.publish_state(entity, "matter.6.0",
                                          "true" if data["is_on"] else "false", observed_at)
            else:
                automations.publish_state(entity, "matter.8.0",
                                          str(data["brightness"]), observed_at)
        command.status = DeviceCommand.Status.SUCCEEDED
        command.error = ""
        command.observed_at = observed_at
        command.observed_value = int(data["is_on"]) if command.action == "power" else data["brightness"]
        command.finished_at = now
        command.save(update_fields=["status", "error", "started_at", "observed_at",
                                    "observed_value", "finished_at"])
    return JsonResponse({"status": command.status})
