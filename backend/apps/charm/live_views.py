"""Owner-only, CSRF-protected handshake for live voice in the design preview."""
import json
import logging
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import RequestDataTooBig
from django.http import JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.utils import translation
from django.views.decorators.http import require_GET, require_POST

from . import agent_memory, live, voice_output, voice_quota
from .models import VoiceReply, VoiceSession
from .views import localized, preview_only

logger = logging.getLogger(__name__)


def voice_error(message, status, code, allowance=None):
    """Stable public codes let the browser localize without exposing provider text."""
    data = {"error": message, "code": code}
    if allowance is not None:
        data["allowance"] = allowance
    return JsonResponse(data, status=status)


@preview_only
@require_POST
def sessions(request):
    if request.content_type != "application/json":
        return voice_error(localized("Send a JSON voice offer.", "أرسل طلب الصوت بتنسيق JSON."), 415, "unsupported_media_type")
    try:
        declared = int(request.META.get("CONTENT_LENGTH") or 0)
        if declared > live.MAX_REQUEST_BYTES:
            raise RequestDataTooBig
        raw = request.body
        if len(raw) > live.MAX_REQUEST_BYTES:
            raise RequestDataTooBig
        body = json.loads(raw)
        sdp = body.get("sdp") if isinstance(body, dict) else None
        output_mode = body.get("output_mode", voice_output.LEGACY_MODE) if isinstance(body, dict) else None
        if (not isinstance(sdp, str) or not sdp.startswith("v=0")
                or "\nm=audio " not in sdp or "\x00" in sdp
                or output_mode not in (voice_output.LEGACY_MODE, voice_output.CONTROLLED_MODE)):
            raise ValueError
    except RequestDataTooBig:
        return voice_error(localized("The voice offer is too large.", "طلب الاتصال الصوتي كبير جداً."), 413, "request_too_large")
    except (ValueError, TypeError, UnicodeError, RecursionError):
        return voice_error(localized("A valid voice connection offer is required.", "يلزم طلب اتصال صوتي صالح."), 400, "invalid_offer")

    if not live.configured():
        return voice_error(localized(
            "Add OPENAI_API_KEY to the server environment, then restart to enable live voice.",
            "أضف OPENAI_API_KEY إلى إعدادات الخادم ثم أعد تشغيله لتفعيل المحادثة الصوتية."), 503, "not_configured")

    if (output_mode == voice_output.CONTROLLED_MODE or not voice_quota.unlimited(request.user)
            or getattr(settings, "CHARM_LIVE_DELEGATION_MODE", "client") != "responses"):
        from .live_monitor import monitor_available
        if not monitor_available():
            return voice_error(localized("Voice is temporarily unavailable. Please try again shortly.",
                               "المحادثة الصوتية غير متاحة مؤقتاً. يرجى المحاولة قريباً."),
                               503, "monitor_unavailable", voice_quota.snapshot(request.user))
    try:
        reservation = voice_quota.reserve(request.user)
    except voice_quota.VoiceQuotaError as exc:
        messages = {
            "active_session": ("A voice session is already open for your account. End it before starting another.",
                               "لديك محادثة صوتية مفتوحة. أنهها قبل بدء محادثة أخرى."),
            "quota": ("Today's voice allowance is used up. It resets at midnight in the UAE.",
                      "تم استنفاد الوقت الصوتي المتاح لليوم. يتجدد عند منتصف الليل بتوقيت الإمارات."),
            "monitor_unavailable": ("Voice is temporarily unavailable. Please try again shortly.",
                                    "المحادثة الصوتية غير متاحة مؤقتاً. يرجى المحاولة قريباً."),
        }
        message = messages.get(exc.code, ("Please sign in to start voice.", "يرجى تسجيل الدخول لبدء المحادثة الصوتية."))
        status = {"active_session": 409, "quota": 429, "monitor_unavailable": 503}.get(exc.code, 403)
        return voice_error(localized(*message), status, exc.code, voice_quota.snapshot(request.user))
    # The worker can claim an ACTIVE session immediately, so persist the
    # negotiated policy before calling activate(), never afterward.
    VoiceSession.objects.filter(pk=reservation.pk, status="pending").update(output_mode=output_mode)
    try:
        account_context = agent_memory.context_for_turn(request.user.pk, "", max_chars=1800)
    except Exception as exc:
        logger.warning("Voice startup memory context unavailable (%s)", type(exc).__name__)
        account_context = ""
    from .account_preferences import preference_context
    preferences = preference_context(request.user.pk, max_chars=1800)
    if preferences:
        account_context = preferences + "\n\n" + account_context
    try:
        options = {"account_context": account_context}
        if output_mode == voice_output.CONTROLLED_MODE:
            options["output_mode"] = output_mode
        result = live.create_session(sdp, translation.get_language() or "en", **options)
    except live.LiveError as exc:
        # A lost/invalid handshake may hide an accepted billable provider call.
        # Only definite rejection releases a normal account's reservation.
        if reservation.allocated_seconds is None or exc.code in ("credentials", "provider_limit", "not_configured"):
            voice_quota.fail(reservation)
        else:
            voice_quota.mark_unconfirmed(reservation.pk)
        logger.warning("GPT-Live session initialization failed (%s)",
                       exc.code if exc.code in {"credentials", "provider_limit", "not_configured",
                                               "connection", "invalid_response", "provider_error"} else "provider_error")
        messages = {
            "credentials": (
                "OpenAI rejected the key or GPT-Live access. Check the project's API key and model access.",
                "رفض OpenAI المفتاح أو الوصول إلى GPT-Live. تحقق من مفتاح المشروع وصلاحية النموذج."),
            "provider_limit": (
                "OpenAI's usage limit was reached. Check API billing and limits, then retry.",
                "تم بلوغ حد استخدام OpenAI. تحقق من رصيد وحدود API ثم أعد المحاولة."),
        }
        message = messages.get(exc.code, (
            "The live voice connection could not start. Please try again.",
            "تعذر بدء الاتصال الصوتي. يرجى المحاولة مجدداً."))
        return voice_error(localized(*message), 503 if exc.code in ("credentials", "provider_limit", "not_configured") else 502, exc.code)
    item = voice_quota.activate(reservation, result["session"]["id"])
    return JsonResponse({**result, "usage_id": str(item.pk),
                         "output_mode": item.output_mode, "turn_revision": item.turn_revision,
                         "replies_url": (reverse("charm:voice_replies", args=[item.pk])
                                         if item.output_mode == voice_output.CONTROLLED_MODE else None),
                         "close_url": reverse("charm:voice_close", args=[item.pk]),
                         "ready_url": reverse("charm:voice_ready", args=[item.pk]),
                         "allowance": voice_quota.snapshot(request.user),
                         "max_duration_seconds": item.allocated_seconds}, status=201)


@preview_only
@require_GET
def ready(request, pk):
    """Allow the phone to wait until the transcript observer is attached."""
    from .live_monitor import session_reasoning_ready
    item = VoiceSession.objects.filter(user=request.user, pk=pk).first()
    if item is None:
        return JsonResponse({"error": "Voice session not found."}, status=404)
    return JsonResponse({"ready": session_reasoning_ready(item)})


@preview_only
@require_GET
def replies(request, pk):
    """Cheap owned metadata only. Never synthesize speech or call a model here."""
    item = VoiceSession.objects.filter(user=request.user, pk=pk).first()
    if item is None:
        return voice_error("Voice session not found.", 404, "not_found")
    closed = (item.status != "active" or item.close_requested or item.ended_at is not None)
    if item.output_mode == voice_output.CONTROLLED_MODE:
        closed = not voice_output._active(item)
    result = {"output_mode": item.output_mode, "turn_revision": item.turn_revision,
              "input_end_ms": item.input_end_ms, "input_event_id": item.input_event_id,
              "closed": closed, "reply": None}
    if item.output_mode == voice_output.CONTROLLED_MODE and not closed:
        reply = VoiceReply.objects.filter(session=item, turn_revision=item.turn_revision).first()
        if reply is not None and reply.status != VoiceReply.Status.CANCELLED:
            audio_url = reverse("charm:voice_reply_audio", args=[item.pk, reply.pk])
            segments = voice_output.reply_segments(reply.text) if reply.status == "ready" and not reply.delivered_at else []
            result["reply"] = {"id": str(reply.pk), "turn_revision": reply.turn_revision,
                "status": reply.status, "text": reply.text, "delivered": reply.delivered_at is not None,
                "audio_url": audio_url,
                "segments": [{"index": index, "audio_url": audio_url + "?segment=" + str(index)}
                             for index in range(len(segments))],
                "ack_url": reverse("charm:voice_reply_ack", args=[item.pk, reply.pk]),
                "error_code": reply.error_code, "message": reply.text if reply.status == "error" else ""}
    return JsonResponse(result)


@preview_only
@require_POST
def reply_audio(request, pk, reply_id):
    from .voice_speech import render_voice_reply
    return render_voice_reply(request, pk, reply_id)


@preview_only
@require_POST
def reply_ack(request, pk, reply_id):
    try:
        if request.content_type != "application/json" or len(request.body) > 2048:
            raise ValueError
        body = json.loads(request.body)
        revision = body.get("turn_revision") if isinstance(body, dict) else None
        if type(revision) is not int or revision < 1 or body.get("status") != "played":
            raise ValueError
    except (ValueError, TypeError, UnicodeError, RecursionError, RequestDataTooBig):
        return voice_error("A completed playback acknowledgment is required.", 400, "invalid_ack")
    try:
        reply = voice_output.acknowledge_played(request.user.pk, pk, reply_id, revision)
    except voice_output.VoiceOutputError as exc:
        return voice_error("This voice reply is no longer available." if exc.code != "audio_not_ready"
                           else "The complete audio is not ready.",
                           404 if exc.code == "not_found" else 409, exc.code)
    return JsonResponse({"id": str(reply.pk), "turn_revision": reply.turn_revision, "delivered": True})


@preview_only
@require_GET
def usage(request):
    allowance = voice_quota.snapshot(request.user)
    item = VoiceSession.objects.filter(user=request.user, status__in=voice_quota.LIVE_STATUSES).order_by("created_at").first()
    active = ({"usage_id": str(item.pk), "status": item.status,
               "close_url": reverse("charm:voice_close", args=[item.pk]),
               "started_at": item.started_at.isoformat() if item.started_at else None} if item else None)
    return JsonResponse({"allowance": allowance, "active_session": active})


@preview_only
@require_GET
def history(request):
    """Account-owned GPT-Live records. Audio is not retained; recent text excerpts are private."""
    now = timezone.now()
    zone = ZoneInfo(settings.CHARM_VOICE_TIME_ZONE)
    today = now.astimezone(zone).date()
    first_of_month = today.replace(day=1)
    sessions = VoiceSession.objects.filter(user=request.user).order_by("-created_at")
    records = list(sessions[:100])
    def charged_seconds(item):
        return round(voice_quota._display_charge(item, now), 1)

    def recorded_seconds(item):
        # An unconfirmed reservation may be charged in full for quota safety.
        # It is not proof that the person spoke for the reserved duration.
        if item.status == VoiceSession.Status.UNCONFIRMED:
            return round(item.used_seconds, 1)
        return charged_seconds(item)
    return JsonResponse({
        "sessions": [
            {"id": str(item.pk), "status": item.status,
             "started_at": (item.started_at or item.created_at).isoformat(),
             "ended_at": item.ended_at.isoformat() if item.ended_at else None,
             "duration_seconds": recorded_seconds(item)}
            for item in records if item.status != VoiceSession.Status.FAILED
        ],
        "today_seconds": round(sum(charged_seconds(item) for item in sessions.filter(day=today)), 1),
        "last_7_days_seconds": round(sum(charged_seconds(item) for item in sessions.filter(
            day__gte=today - timedelta(days=6), day__lte=today)), 1),
        "month_seconds": round(sum(charged_seconds(item) for item in sessions.filter(
            day__gte=first_of_month, day__lte=today)), 1),
        "timezone": settings.CHARM_VOICE_TIME_ZONE,
    })


@preview_only
@require_POST
def close(request, pk):
    # The browser may request closure; only the server monitor/provider records usage.
    # Submitted durations or usage fields are deliberately ignored.
    try:
        item = voice_quota.request_close(request.user, pk)
    except voice_quota.VoiceQuotaError:
        return voice_error(localized("Voice session not found.", "لم يتم العثور على المحادثة الصوتية."), 404, "not_found")
    voice_output.invalidate_session(request.user.pk, item.pk)
    return JsonResponse({"usage_id": str(item.pk), "status": item.status,
                         "close_requested": item.close_requested,
                         "allowance": voice_quota.snapshot(request.user)}, status=202)
