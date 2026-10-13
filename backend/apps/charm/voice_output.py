"""Account-owned, revision-fenced voice replies independent of Live speech."""
import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from . import agent_memory
from .models import VoiceReply, VoiceSession, VoiceTurn

logger = logging.getLogger(__name__)
CONTROLLED_MODE = "controlled_tts_v1"
LEGACY_MODE = "gpt_live"
MAX_REPLY_BYTES = 16000


class VoiceOutputError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _active(session):
    if (session.output_mode != CONTROLLED_MODE or session.status != "active"
            or session.close_requested or session.ended_at is not None):
        return False
    return (session.allocated_seconds is None or bool(session.started_at and
        timezone.now() < session.started_at + timedelta(seconds=session.allocated_seconds)))


def reply_segments(text):
    # The renderer owns text segmentation. Metadata and delivery validation use
    # the exact same function, and neither calls a provider.
    from .voice_speech import reply_segments as segments
    return segments(text)


def begin_turn(user_id, session_id, request_key, *, input_end_ms=None, input_event_id=""):
    """Create a pending revision immediately; replayed older input never wins."""
    if not isinstance(request_key, str) or len(request_key) != 64:
        raise VoiceOutputError("invalid_turn")
    with transaction.atomic():
        session = VoiceSession.objects.select_for_update().filter(pk=session_id, user_id=user_id).first()
        if session is None or not _active(session):
            raise VoiceOutputError("session_unavailable")
        existing = VoiceReply.objects.filter(session=session, request_key=request_key).first()
        if existing is not None:
            if existing.turn_revision != session.turn_revision:
                return None
        fields = []
        if type(input_end_ms) is int and 0 <= input_end_ms <= 10**12:
            if session.input_end_ms is None or input_end_ms >= session.input_end_ms:
                session.input_end_ms = input_end_ms
                fields.append("input_end_ms")
        if isinstance(input_event_id, str) and 1 <= len(input_event_id) <= 128:
            session.input_event_id = input_event_id
            fields.append("input_event_id")
        if existing is not None:
            if fields:
                session.save(update_fields=fields)
            return existing
        session.turn_revision += 1
        session.save(update_fields=["turn_revision", *fields])
        VoiceReply.objects.filter(session=session, delivered_at__isnull=True,
            status__in=[VoiceReply.Status.PENDING, VoiceReply.Status.READY]).update(status=VoiceReply.Status.CANCELLED)
        return VoiceReply.objects.create(session=session, turn_revision=session.turn_revision, request_key=request_key)


def finish_reply(user_id, session_id, reply_id, revision, text, *, needs_confirmation=False,
                 original_request="", error_code=""):
    """Publish finalized text only if its original owned turn is still current."""
    if not isinstance(text, str) or not text.strip():
        text, error_code = "I couldn't verify that right now. Please try again.", "reasoning_failed"
    text = agent_memory.redact(text)
    if len(text.encode("utf-8")) > MAX_REPLY_BYTES:
        text, error_code = "The answer is too long to play safely. Please ask for a shorter answer.", "reply_too_large"
    with transaction.atomic():
        session = VoiceSession.objects.select_for_update().filter(pk=session_id, user_id=user_id).first()
        if session is None or not _active(session) or session.turn_revision != revision:
            return None
        reply = VoiceReply.objects.select_for_update().filter(pk=reply_id, session=session,
            turn_revision=revision, status=VoiceReply.Status.PENDING).first()
        if reply is None:
            return None
        reply.text = text
        reply.status = VoiceReply.Status.ERROR if error_code else VoiceReply.Status.READY
        reply.error_code = error_code
        reply.needs_confirmation = bool(needs_confirmation and not error_code)
        reply.original_request = agent_memory.redact(original_request)[:32000]
        reply.ready_at = timezone.now()
        reply.save(update_fields=["text", "status", "error_code", "needs_confirmation", "original_request", "ready_at"])
        return reply


def invalidate_reply(user_id, session_id, reply_id):
    """A stale monitor may retire only its own undelivered reply."""
    VoiceReply.objects.filter(pk=reply_id, session_id=session_id, session__user_id=user_id,
        delivered_at__isnull=True, status__in=["pending", "ready"]).update(status="cancelled")


def invalidate_session(user_id, session_id):
    with transaction.atomic():
        session = VoiceSession.objects.select_for_update().filter(pk=session_id, user_id=user_id,
            output_mode=CONTROLLED_MODE).first()
        if session is None:
            return
        session.turn_revision += 1
        session.save(update_fields=["turn_revision"])
        VoiceReply.objects.filter(session=session, delivered_at__isnull=True,
            status__in=["pending", "ready"]).update(status="cancelled")


def acknowledge_played(user_id, session_id, reply_id, revision):
    """Delivery requires synthesized segments and a current complete-playback ACK."""
    with transaction.atomic():
        session = VoiceSession.objects.select_for_update().filter(pk=session_id, user_id=user_id).first()
        if session is None:
            raise VoiceOutputError("not_found")
        reply = VoiceReply.objects.select_for_update().filter(pk=reply_id, session=session).first()
        if reply is None:
            raise VoiceOutputError("not_found")
        if (not _active(session) or session.turn_revision != revision
                or reply.turn_revision != revision or reply.status != VoiceReply.Status.READY):
            raise VoiceOutputError("stale_reply")
        if reply.delivered_at is not None:
            return reply
        segments = reply_segments(reply.text)
        claims = reply.speech_claims if isinstance(reply.speech_claims, dict) else {}
        if not segments or any(not isinstance(claims.get(str(index)), dict)
                or claims[str(index)].get("status") != "ready" for index in range(len(segments))):
            raise VoiceOutputError("audio_not_ready")
        reply.delivered_at = timezone.now()
        reply.save(update_fields=["delivered_at"])
        # Only completed authoritative playback enters spoken history. The
        # durable source survives an outbox-only failure and is reconciled later.
        turn, _ = VoiceTurn.objects.update_or_create(session=session, role="assistant",
            turn_key=reply.pk.hex, defaults={"text": reply.text})
    try:
        agent_memory.enqueue_voice_turn(turn)
    except Exception as exc:
        logger.warning("Voice reply memory will reconcile (%s)", type(exc).__name__)
    return reply


def delivered_reply(user_id, session_id):
    """Bounded authoritative history for the monitor's clarification context."""
    return VoiceReply.objects.filter(session_id=session_id, session__user_id=user_id,
        delivered_at__gte=timezone.now() - timedelta(seconds=120), status="ready").order_by("-delivered_at").first()
