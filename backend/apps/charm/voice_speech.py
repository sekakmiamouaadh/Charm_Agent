"""Speak only an owned, current, finalized reasoning reply.

Audio exists in memory for this HTTP response only. A durable per-segment claim
prevents network retries from silently generating and charging for speech twice.
"""
import json
import logging
import re
import time
from datetime import timedelta
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

from django.conf import settings
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import live
from .models import VoiceReply, VoiceSession
from .views import preview_only

logger = logging.getLogger(__name__)
ENDPOINT = "https://api.openai.com/v1/audio/speech"
MAX_SEGMENT_BYTES = 1800
MAX_REPLY_BYTES = 16000
MAX_AUDIO_BYTES = 2 * 1024 * 1024


def reply_segments(text):
    """Preserve every character, splitting on sentence/word boundaries when possible."""
    if not isinstance(text, str) or not text.strip() or len(text.encode("utf-8")) > MAX_REPLY_BYTES:
        return []
    segments = []
    while text:
        encoded = text.encode("utf-8")
        if len(encoded) <= MAX_SEGMENT_BYTES:
            segments.append(text)
            break
        prefix = encoded[:MAX_SEGMENT_BYTES].decode("utf-8", errors="ignore")
        # Prefer a natural pause, but don't create dozens of tiny provider calls.
        boundaries = [match.end() for match in re.finditer(r"[.!?؟。！\n](?:\s+|$)", prefix)]
        usable = [end for end in boundaries if len(prefix[:end].encode("utf-8")) >= MAX_SEGMENT_BYTES // 3]
        cut = usable[-1] if usable else prefix.rfind(" ") + 1
        if len(prefix[:cut].encode("utf-8")) < MAX_SEGMENT_BYTES // 3:
            cut = len(prefix)
        segments.append(text[:cut])
        text = text[cut:]
    return segments


class SpeechError(Exception):
    pass


def synthesize(text):
    key = live.api_key()
    if not key:
        raise SpeechError("not_configured")
    payload = {
        "model": getattr(settings, "CHARM_SPEECH_MODEL", "gpt-4o-mini-tts-2025-12-15"),
        "voice": getattr(settings, "CHARM_SPEECH_VOICE", "marin"),
        "input": text,
        "response_format": "mp3",
        "instructions": "Read the supplied text exactly, in its language. Use a warm, natural, conversational voice. Do not add or omit words.",
    }
    request = Request(ENDPOINT, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                      headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"}, method="POST")
    started = time.monotonic()
    try:
        with build_opener(live.NoRedirect()).open(request, timeout=20) as response:
            if response.status != 200:
                raise SpeechError("speech_unavailable")
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
            if content_type not in {"audio/mpeg", "audio/mp3", "application/octet-stream"}:
                raise SpeechError("invalid_speech")
            data = bytearray()
            while True:
                part = response.read(min(65536, MAX_AUDIO_BYTES + 1 - len(data)))
                if not part:
                    break
                data.extend(part)
                if len(data) > MAX_AUDIO_BYTES or time.monotonic() - started > 25:
                    raise SpeechError("speech_too_large")
            if not data or not (data.startswith(b"ID3") or (len(data) > 1 and data[0] == 255 and data[1] & 224 == 224)):
                raise SpeechError("invalid_speech")
            return bytes(data)
    except (HTTPError, URLError, HTTPException, OSError, TimeoutError) as exc:
        # Provider errors can include private text or credentials; never expose them.
        raise SpeechError("speech_unavailable") from exc


def _current(session, reply):
    if (session.status != VoiceSession.Status.ACTIVE or session.close_requested
            or session.output_mode != "controlled_tts_v1" or session.ended_at is not None
            or reply.turn_revision != session.turn_revision
            or reply.status != VoiceReply.Status.READY or reply.delivered_at is not None):
        return False
    if session.allocated_seconds is not None:
        return bool(session.started_at and timezone.now() < session.started_at + timedelta(seconds=session.allocated_seconds))
    return True


def _error(code, status):
    return JsonResponse({"code": code, "error": "This spoken reply is unavailable. Its text remains in the conversation."}, status=status)


@preview_only
@require_POST
def render_voice_reply(request, usage_id, reply_id):
    raw_index = request.GET.get("segment", "0")
    if not re.fullmatch(r"[0-9]{1,2}", raw_index):
        return _error("invalid_segment", 400)
    index = int(raw_index)
    if not live.configured():
        return _error("not_configured", 503)
    with transaction.atomic():
        session = VoiceSession.objects.select_for_update().filter(pk=usage_id, user=request.user).first()
        if session is None:
            return _error("not_found", 404)
        reply = VoiceReply.objects.select_for_update().filter(pk=reply_id, session=session).first()
        if reply is None:
            return _error("not_found", 404)
        if not _current(session, reply):
            return _error("stale_reply", 409)
        segments = reply_segments(reply.text)
        if index >= len(segments):
            return _error("invalid_segment", 400)
        claims = dict(reply.speech_claims)
        if str(index) in claims:
            return _error("speech_already_requested", 409)
        claims[str(index)] = {"status": "rendering", "claimed_at": timezone.now().isoformat()}
        reply.speech_claims = claims
        reply.save(update_fields=["speech_claims"])
        text = segments[index]
    try:
        audio = synthesize(text)
    except SpeechError as exc:
        with transaction.atomic():
            failed = VoiceReply.objects.select_for_update().filter(pk=reply_id, session_id=usage_id).first()
            if failed:
                failed.speech_claims = {**failed.speech_claims, str(index): {"status": "error"}}
                failed.save(update_fields=["speech_claims"])
        logger.warning("Controlled voice speech failed (%s)", str(exc))
        return _error("speech_unavailable", 502)
    with transaction.atomic():
        session = VoiceSession.objects.select_for_update().filter(pk=usage_id, user=request.user).first()
        reply = VoiceReply.objects.select_for_update().filter(pk=reply_id, session_id=usage_id).first()
        if session is None or reply is None or not _current(session, reply):
            return _error("stale_reply", 409)
        reply.speech_claims = {**reply.speech_claims, str(index): {"status": "ready", "bytes": len(audio)}}
        reply.save(update_fields=["speech_claims"])
    result = HttpResponse(audio, content_type="audio/mpeg")
    result["Content-Length"] = str(len(audio))
    result["X-Content-Type-Options"] = "nosniff"
    result["X-Charm-Reply-ID"] = str(reply_id)
    result["X-Charm-Turn-Revision"] = str(reply.turn_revision)
    return result
