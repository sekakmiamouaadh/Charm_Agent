"""Rotating, revocable credentials for the native iOS app.

The long-lived secret is never a Django session cookie. It is accepted only in
the JSON body of these native endpoints, stored hashed, and replaced on every
successful refresh. Consumed hashes allow reuse to revoke the token family.
"""

import hashlib
import hmac
import json
import re
import secrets
import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import login as auth_login
from django.contrib.auth import logout as auth_logout
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.core.exceptions import RequestDataTooBig
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.views.decorators.http import require_POST

from apps.charm.views import has_charm_access

from .models import BetaEnrollment, MatterController, MobileSession, UsedMobileRefreshToken

ACCESS_SECONDS = 60 * 60
REFRESH_DAYS = 90
IDLE_DAYS = 30
MAX_ACTIVE_SESSIONS = 16
MAX_MATTER_CONTROLLERS = 16
MAX_REFRESH_ROTATIONS = 8192
TOKEN_PATTERN = re.compile(r"\A([0-9a-f]{32})\.([A-Za-z0-9_-]{64})\Z")


def _reply(data, status=200):
    response = JsonResponse(data, status=status)
    response["Cache-Control"] = "no-store"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


def _body(request):
    if request.content_type != "application/json":
        return None
    try:
        if int(request.META.get("CONTENT_LENGTH") or 0) > 512:
            return None
        raw = request.body
        if len(raw) > 512:
            return None
        value = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RequestDataTooBig):
        return None
    return value if isinstance(value, dict) else None


def _digest(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _new_token(session_id):
    return f"{session_id.hex}.{secrets.token_urlsafe(48)}"


def _parsed_token(request):
    body = _body(request)
    token = body.get("refresh_token") if body else None
    if not isinstance(token, str):
        return None
    match = TOKEN_PATTERN.fullmatch(token)
    if not match:
        return None
    return uuid.UUID(hex=match.group(1)), token, _digest(token)


def _still_allowed(user):
    if not user.is_active:
        return False
    if user.is_superuser and user.get_username() == settings.CHARM_OWNER_USERNAME:
        return True
    if user.is_staff or user.is_superuser or not user.email:
        return False
    return BetaEnrollment.objects.filter(
        user=user, email=user.email, verified_at__isnull=False,
    ).exists()


def _revoke(device, now):
    device.revoked_at = now
    device.save(update_fields=["revoked_at"])
    if device.session_key:
        Session.objects.filter(session_key=device.session_key).delete()


@never_cache
@require_POST
@csrf_protect
def register(request):
    """Exchange a verified, CSRF-protected web login for one device credential."""
    if not has_charm_access(request):
        return _reply({"error": "Account access is required."}, status=403)
    data = _body(request)
    if data is None:
        return _reply({"error": "Send a small JSON request."}, status=400)
    raw_installation = data.get("matter_installation_id")
    try:
        installation = uuid.UUID(raw_installation) if raw_installation is not None else None
    except (TypeError, ValueError, AttributeError):
        return _reply({"error": "Invalid Matter installation ID."}, status=400)
    previous_matter_token = data.get("matter_controller_token")
    if previous_matter_token is not None and (
            not isinstance(previous_matter_token, str) or
            not re.fullmatch(r"[A-Za-z0-9_-]{40,128}", previous_matter_token)):
        return _reply({"error": "Invalid Matter controller credential."}, status=400)
    now = timezone.now()
    matter_token = None
    with transaction.atomic():
        # Serialize registration so parallel requests cannot exceed the cap.
        get_user_model().objects.select_for_update().only("pk").get(pk=request.user.pk)
        create_controller = False
        if installation:
            controller = MatterController.objects.select_for_update().filter(
                user=request.user, installation_id=installation).first()
            if controller:
                if (not previous_matter_token or not hmac.compare_digest(
                        controller.token_hash, _digest(previous_matter_token))):
                    return _reply({"error": "This Matter installation needs its saved controller credential."},
                                  status=409)
            else:
                if MatterController.objects.filter(user=request.user).count() >= MAX_MATTER_CONTROLLERS:
                    return _reply({"error": "Matter controller limit reached."}, status=429)
                create_controller = True
        active = MobileSession.objects.filter(
            user=request.user, revoked_at__isnull=True, expires_at__gt=now,
            last_used_at__gt=now - timedelta(days=IDLE_DAYS),
        )
        # A fresh login on the same phone replaces its old credential family.
        # No other installation is displaced by this replacement.
        if installation:
            for old in active.filter(matter_installation_id=installation):
                if old.session_key == request.session.session_key:
                    old.revoked_at = now
                    old.save(update_fields=["revoked_at"])
                else:
                    _revoke(old, now)
        if active.count() >= MAX_ACTIVE_SESSIONS:
            return _reply({"error": "Too many signed-in devices. Sign out on another device first."}, status=429)
        if create_controller:
            # New clients save their proposed secret before the request, so a
            # lost response can be retried safely. Keep server issuance for
            # older clients that send only an installation ID.
            matter_token = previous_matter_token or secrets.token_urlsafe(48)
            MatterController.objects.create(
                user=request.user, installation_id=installation,
                token_hash=_digest(matter_token),
            )
        device = MobileSession(
            user=request.user,
            token_hash="",
            auth_hash=request.user.get_session_auth_hash(),
            last_used_at=now,
            expires_at=now + timedelta(days=REFRESH_DAYS),
            matter_installation_id=installation,
        )
        token = _new_token(device.id)
        device.token_hash = _digest(token)
        request.session.set_expiry(ACCESS_SECONDS)
        request.session.save()
        device.session_key = request.session.session_key or ""
        device.save()
    response = {"refresh_token": token, "expires_at": device.expires_at.isoformat()}
    if matter_token and not previous_matter_token:
        response["matter_controller_token"] = matter_token
    return _reply(response, status=201)


@csrf_exempt  # No ambient cookie auth: the one-time secret in JSON authenticates this request.
@never_cache
@require_POST
def refresh(request):
    parsed = _parsed_token(request)
    if not parsed:
        return _reply({"error": "Invalid device session."}, status=401)
    device_id, _, digest = parsed
    now = timezone.now()
    with transaction.atomic():
        try:
            device = MobileSession.objects.select_for_update().select_related("user").get(pk=device_id)
        except MobileSession.DoesNotExist:
            return _reply({"error": "Invalid device session."}, status=401)

        if device.revoked_at:
            return _reply({"error": "Invalid device session."}, status=401)
        if not hmac.compare_digest(device.token_hash, digest):
            if UsedMobileRefreshToken.objects.filter(session=device, token_hash=digest).exists():
                _revoke(device, now)
            return _reply({"error": "Invalid device session."}, status=401)
        if (device.expires_at <= now or
                device.last_used_at + timedelta(days=IDLE_DAYS) <= now or
                device.refresh_count >= MAX_REFRESH_ROTATIONS or
                device.auth_hash != device.user.get_session_auth_hash() or
                not _still_allowed(device.user)):
            _revoke(device, now)
            return _reply({"error": "Invalid device session."}, status=401)

        # Invalidate the previous access cookie before issuing a fresh one.
        if device.session_key:
            Session.objects.filter(session_key=device.session_key).delete()
        request.session.flush()
        auth_login(request, device.user)
        request.session.set_expiry(ACCESS_SECONDS)
        request.session.save()

        UsedMobileRefreshToken.objects.create(session=device, token_hash=device.token_hash)
        token = _new_token(device.id)
        device.token_hash = _digest(token)
        device.last_used_at = now
        device.refresh_count += 1
        device.session_key = request.session.session_key or ""
        device.save(update_fields=["token_hash", "last_used_at", "session_key", "refresh_count"])
    return _reply({"refresh_token": token, "expires_at": device.expires_at.isoformat()})


@csrf_exempt  # Explicit bearer credential; no cookie or CSRF token is used.
@never_cache
@require_POST
def revoke(request):
    parsed = _parsed_token(request)
    if not parsed:
        return _reply({"error": "Invalid device session."}, status=401)
    device_id, _, digest = parsed
    with transaction.atomic():
        try:
            device = MobileSession.objects.select_for_update().get(pk=device_id)
        except MobileSession.DoesNotExist:
            return _reply({"error": "Invalid device session."}, status=401)
        if device.revoked_at or not hmac.compare_digest(device.token_hash, digest):
            return _reply({"error": "Invalid device session."}, status=401)
        _revoke(device, timezone.now())
    # SessionMiddleware must not save the just-deleted cookie session again.
    if request.session.session_key == device.session_key:
        auth_logout(request)
    return _reply({"revoked": True})
