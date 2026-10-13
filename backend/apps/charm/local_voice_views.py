"""Verified-account LiveKit trial and private local agent stream."""

import json
import logging
import re
import time
import uuid
from datetime import timedelta
from threading import Event
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.conf import settings
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST
from django.http import StreamingHttpResponse
from livekit.api import AccessToken, RoomAgentDispatch, RoomConfiguration, VideoGrants

from apps.core.rate_limits import bump, count

from . import deepseek, quota
from .local_voice_auth import verify_worker_bearer
from .views import has_charm_access, preview_only

logger = logging.getLogger(__name__)
WORKER_TOKEN_AGE = 4 * 3600
MAX_STREAM_REQUEST_BYTES = 64 * 1024
VOICE_INSTRUCTIONS = ("Answer for spoken playback in the customer's language. Use short, natural "
                      "sentences with no Markdown, emoji, raw URLs or decorative punctuation. "
                      "Do not claim a device changed until its observation receipt confirms it.")


def _room_allowlist_key(user_id, room):
    return "charm-local-voice-room:" + str(user_id) + ":" + room


def available(request):
    # @preview_only already requires an active Home Agent account. Keep the
    # local transport behind its separate development-only feature flag.
    if not settings.DEBUG or not settings.CHARM_LOCAL_VOICE_ENABLED:
        raise Http404
    if not all((settings.LIVEKIT_URL, settings.LIVEKIT_API_KEY, settings.LIVEKIT_API_SECRET)):
        raise Http404


@preview_only
@ensure_csrf_cookie
@require_GET
def page(request):
    available(request)
    return render(request, "charm/local_voice.html")


@preview_only
@require_POST
def token(request):
    available(request)
    try:
        payload = json.loads(request.body or b"{}")
    except (ValueError, TypeError):
        return JsonResponse({"error": "Invalid request"}, status=400)
    language = "ar" if payload.get("language") == "ar" else "en"
    room = "charm-local-" + uuid.uuid4().hex
    # Dispatch metadata is copied into the participant JWT by LiveKit. Keep
    # only non-secret identity there, and authorize the room server-side.
    bump(_room_allowlist_key(request.user.pk, room), WORKER_TOKEN_AGE)
    dispatch = RoomAgentDispatch(agent_name="charm-local", metadata=json.dumps({
        "user_id": str(request.user.pk), "language": language, "room": room,
    }))
    token_value = (AccessToken(settings.LIVEKIT_API_KEY, settings.LIVEKIT_API_SECRET)
                   .with_identity("charm-user-" + str(request.user.pk) + "-" + uuid.uuid4().hex[:8])
                   .with_grants(VideoGrants(room_join=True, room=room, can_publish_sources=["microphone"],
                                            can_publish_data=False, can_update_own_metadata=False))
                   .with_room_config(RoomConfiguration(agents=[dispatch]))
                   .with_ttl(timedelta(minutes=10)).to_jwt())
    response = JsonResponse({"url": settings.LIVEKIT_CLIENT_URL, "token": token_value, "room": room})
    response["Cache-Control"] = "private, no-store"
    return response


def _worker(request):
    """Authenticate the room and account on every local worker request."""
    available(request)
    if request.META.get("REMOTE_ADDR") not in {"127.0.0.1", "::1"}:
        return None
    header = request.META.get("HTTP_AUTHORIZATION", "")
    if not header.startswith("Bearer ") or not 1 <= len(header) <= 4096:
        return None
    identity = verify_worker_bearer(header[7:], settings.LIVEKIT_API_SECRET,
                                    WORKER_TOKEN_AGE)
    if identity is None:
        return None
    user_id, room = identity
    if count(_room_allowlist_key(user_id, room)) != 1:
        return None
    user = get_user_model().objects.filter(pk=user_id, is_active=True).first()
    if user is None or not has_charm_access(SimpleNamespace(user=user)):
        return None
    return user, room


def _history(raw):
    """The worker's system/tool messages never enter the server agent prompt."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= 40:
        return None
    history = []
    total = 0
    for item in raw:
        if not isinstance(item, dict):
            return None
        role = item.get("role")
        if role not in {"user", "assistant"}:
            continue
        content = item.get("content")
        if isinstance(content, list):
            if not all(isinstance(part, dict) and part.get("type") == "text"
                       and isinstance(part.get("text"), str) for part in content):
                return None
            content = " ".join(part["text"] for part in content)
        if not isinstance(content, str) or not content.strip() or len(content) > 4000:
            return None
        total += len(content)
        if total > 40000:
            return None
        history.append({"role": role, "content": content})
    return history if history and history[-1]["role"] == "user" else None


def _sse_chunk(identifier, created, delta=None, finish_reason=None, usage=None):
    payload = {"id": identifier, "object": "chat.completion.chunk", "created": created,
               "model": "charm-agent", "choices": [] if usage else [{
                   "index": 0, "delta": delta or {}, "finish_reason": finish_reason,
               }]}
    if usage is not None:
        payload["usage"] = usage
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


def _sse_error(code, message):
    # OpenAI's streaming client raises APIError for a top-level SSE error.
    # A normal finish_reason would falsely mark a partial spoken reply as done.
    return "data: " + json.dumps({"error": {"type": "server_error",
                                           "code": code, "message": message}}) + "\n\n"


def _generation_key(room):
    return "charm-local-voice-turn:" + room


@csrf_exempt  # No cookie auth: a signed, account- and room-scoped bearer is required.
@require_POST
def proxy_cancel(request):
    account = _worker(request)
    if account is None:
        return JsonResponse({"error": "unauthorized"}, status=401)
    _user, room = account
    bump(_generation_key(room), WORKER_TOKEN_AGE)
    return JsonResponse({"cancelled": True})


@csrf_exempt  # The worker holds a signed bearer; session cookies are ignored.
@require_POST
def proxy_chat(request):
    account = _worker(request)
    if account is None:
        return JsonResponse({"error": "unauthorized"}, status=401)
    user, room = account
    try:
        declared_length = int(request.META.get("CONTENT_LENGTH") or 0)
    except (TypeError, ValueError):
        return JsonResponse({"error": "invalid_request"}, status=400)
    if declared_length > MAX_STREAM_REQUEST_BYTES:
        return JsonResponse({"error": "request_too_large"}, status=413)
    body = request.body
    if len(body) > MAX_STREAM_REQUEST_BYTES:
        return JsonResponse({"error": "request_too_large"}, status=413)
    try:
        payload = json.loads(body)
    except (TypeError, ValueError, UnicodeError):
        return JsonResponse({"error": "invalid_request"}, status=400)
    history = _history(payload.get("messages")) if isinstance(payload, dict) else None
    if history is None or payload.get("stream") is not True:
        return JsonResponse({"error": "invalid_request"}, status=400)
    turn_id = payload.get("user")
    if not isinstance(turn_id, str) or not re.fullmatch(r"item_[A-Za-z0-9_-]{4,80}", turn_id):
        return JsonResponse({"error": "invalid_turn"}, status=400)
    if bump(f"charm-local-voice-account:{user.pk}", 3600) > 120:
        return JsonResponse({"error": "rate_limit"}, status=429)
    # A retry of an interrupted LiveKit utterance must not acquire a new room
    # generation and later write to a device. The unique message ID is sent by
    # CharmServerLLM as the OpenAI-compatible `user` request field.
    if bump("charm-local-voice-used:" + room + ":" + turn_id, WORKER_TOKEN_AGE) != 1:
        return JsonResponse({"error": "turn_already_started"}, status=409)
    # A database-backed generation works across Django threads and processes.
    # The worker increments it as soon as new speech begins, invalidating any
    # pending tool calls from the interrupted older turn.
    # A newer model request also supersedes an older one if its speech-start
    # cancellation signal was lost in transit.
    generation = bump(_generation_key(room), WORKER_TOKEN_AGE)
    active = Event()
    active.set()
    identifier = "chatcmpl-" + uuid.uuid4().hex
    created = int(time.time())
    prompt = [{"role": "system", "content": deepseek.SYSTEM_PROMPT + "\n" + VOICE_INSTRUCTIONS},
              *history]
    from .account_preferences import preference_context
    from . import agent_memory, live
    preferences = preference_context(user.pk, max_chars=1800)
    memory = agent_memory.context_for_turn(user.pk, deepseek.current_user_request(history))
    additions = []
    if preferences:
        additions.append({"role": "system", "content": live.account_context_instructions(preferences)})
    if memory:
        additions.append({"role": "system", "content": live.account_context_instructions(memory, max_chars=4000)})
    prompt[1:1] = additions
    # StepBudget settles each DeepSeek call independently. A tool turn can
    # involve several calls with growing prompts, so one outer reservation
    # would not represent the true token cost.
    step_budget = quota.StepBudget(SimpleNamespace(user=user, session={}))

    def still_current():
        return active.is_set() and count(_generation_key(room)) == generation

    def generate():
        sent = False
        completion = None
        try:
            yield _sse_chunk(identifier, created, {"role": "assistant"})
            for event in deepseek.stream_agent_completion(prompt, 2400, user_id=user.pk,
                                                          should_continue=still_current,
                                                          step_budget=step_budget,
                                                          request_id=f"local-voice:{room}:{turn_id}"):
                if event["type"] == "text" and event.get("delta"):
                    sent = True
                    yield _sse_chunk(identifier, created, {"content": event["delta"]})
                elif event["type"] == "complete":
                    completion = event["completion"]
            if completion is None:
                raise deepseek.DeepSeekError("invalid_response")
            if not sent and completion.text:
                yield _sse_chunk(identifier, created, {"content": completion.text})
            yield _sse_chunk(identifier, created, finish_reason="stop")
            yield _sse_chunk(identifier, created, usage={
                "prompt_tokens": completion.prompt_tokens,
                "completion_tokens": completion.completion_tokens,
                "total_tokens": completion.prompt_tokens + completion.completion_tokens,
                "prompt_tokens_details": {"cached_tokens": completion.cached_prompt_tokens},
            })
            yield "data: [DONE]\n\n"
        except deepseek.DeepSeekError as exc:
            if exc.code != "stale_turn":
                logger.warning("Local voice agent turn failed (%s)", exc.code)
                yield _sse_error("voice_turn_failed", "Charm could not finish this voice turn.")
        except quota.QuotaExceeded:
            yield _sse_error("quota_exceeded", "The monthly Charm allowance has been reached.")
        except GeneratorExit:
            raise
        except Exception:
            # An unknown provider exception may contain request details.
            logger.warning("Local voice agent turn failed unexpectedly")
            yield _sse_error("voice_turn_failed", "Charm could not finish this voice turn.")
        finally:
            active.clear()

    response = StreamingHttpResponse(generate(), content_type="text/event-stream; charset=utf-8")
    response["Cache-Control"] = "private, no-store"
    response["X-Accel-Buffering"] = "no"
    return response


@require_GET
def proxy_models(request):
    if _worker(request) is None:
        return JsonResponse({"error": "unauthorized"}, status=401)
    return JsonResponse({"object": "list", "data": [{"id": "charm-agent", "object": "model"}]})
