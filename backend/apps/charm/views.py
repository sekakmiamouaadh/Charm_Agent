"""Session-owned preview workspace with a server-side DeepSeek connection."""
from datetime import timedelta
import json
import logging
import secrets
import uuid
from functools import wraps
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q, Sum
from django.http import FileResponse, Http404, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone, translation
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django.views.decorators.cache import never_cache

from apps.core.rate_limits import bump
from apps.accounts.models import BetaEnrollment
from apps.core.network import client_ip
from config import homepage
from . import agent_memory, deepseek, live, quota
from .models import Attachment, Conversation, Message, TokenBudget
from .pdf_isolation import inspect_pdf

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_STORED_BYTES = 100 * 1024 * 1024
logger = logging.getLogger(__name__)
REPLY_LEASE_SECONDS = 240


class AlreadyCompleted(Exception):
    pass


class ReplyStream:
    """Release a claimed turn even if the client closes before first iteration."""

    def __init__(self, iterator, conversation_id, reply_token):
        self.iterator = iterator
        self.conversation_id = conversation_id
        self.reply_token = reply_token

    def __iter__(self):
        return self.iterator

    def close(self):
        try:
            self.iterator.close()
        finally:
            # A started generator records its outcome in its own finally block.
            # If it never started, that block cannot execute. The token check
            # also prevents this response from clearing a later retry's claim.
            Conversation.objects.filter(pk=self.conversation_id, reply_token=self.reply_token).update(
                reply_token=None, reply_started_at=None)


def localized(en, ar):
    return ar if translation.get_language().startswith("ar") else en


def is_charm_owner(request):
    user = request.user
    return bool(
        user.is_authenticated
        and user.is_superuser
        and user.get_username() == settings.CHARM_OWNER_USERNAME
    )


def has_charm_access(request):
    """The owner or an active customer with a confirmed account email."""
    user = request.user
    if not user.is_authenticated or not user.is_active:
        return False
    if is_charm_owner(request):
        return True
    if user.is_staff or user.is_superuser or not user.email:
        return False
    return BetaEnrollment.objects.filter(
        user=user, email=user.email, verified_at__isnull=False,
    ).exists()


@never_cache
@require_GET
def coming_soon(request):
    if has_charm_access(request):
        return redirect("charm:workspace")
    version = homepage.ACTIVE_DESIGN
    return render(request, "pages/charm_coming_soon.html", {
        "design_version": version,
        "design_css": f"home_designs/{version}/home.css",
        "design_header_template": f"home_designs/{version}/header.html",
        "design_footer_template": f"home_designs/{version}/footer.html",
    })


def preview_only(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not has_charm_access(request):
            raise Http404
        response = view(request, *args, **kwargs)
        response["X-Robots-Tag"] = "noindex, nofollow"
        response["Cache-Control"] = "private, no-store"
        return response
    return wrapped


def owned(request):
    token = request.session.get("charm_guest")
    if request.user.is_authenticated:
        # Signing in keeps this browser's projects and makes them account-owned.
        if token:
            has_hold = quota.claim_guest(request, token)
            Conversation.objects.filter(user__isnull=True, guest_token=token).update(user=request.user, guest_token="")
            if not has_hold:
                request.session.pop("charm_guest", None)
        return Conversation.objects.filter(user=request.user)
    if not token:
        token = secrets.token_hex(32)
        request.session["charm_guest"] = token
    return Conversation.objects.filter(user__isnull=True, guest_token=token)


def summary(item):
    return {"id": str(item.pk), "title": item.title, "updated_at": item.updated_at.isoformat(),
            "archived_at": item.archived_at.isoformat() if item.archived_at else None,
            "url": reverse("charm:conversation", args=[item.pk]),
            "messages_url": reverse("charm:messages", args=[item.pk]),
            "reply_url": reverse("charm:reply", args=[item.pk])}


def is_reply_busy(item):
    return bool(item.reply_token and item.reply_started_at and item.reply_started_at > timezone.now() - timedelta(seconds=REPLY_LEASE_SECONDS))


def reply_error_text(code):
    messages = {
        "credentials": ("DeepSeek rejected the configured key. Please contact Charm.", "رفض DeepSeek المفتاح المُعدّ. يرجى التواصل مع Charm."),
        "credits": ("The AI service needs account credit. Please contact Charm.", "تحتاج خدمة الذكاء الاصطناعي إلى رصيد. يرجى التواصل مع Charm."),
        "rate_limit": ("Charm is receiving too many requests. Please try again later.", "يتلقى Charm طلبات كثيرة. يرجى المحاولة لاحقاً."),
        "context_limit": ("This conversation is too long for one response. Start a new project with a summary.", "هذه المحادثة طويلة جداً. ابدأ مشروعاً جديداً مع ملخص."),
        "quota": ("You’ve reached your monthly Charm token limit. It resets next month.", "لقد وصلت إلى حد الرموز الشهري في Charm. سيُعاد تعيينه الشهر القادم."),
        "output_limit": ("The response reached its length limit before an answer was ready. Try a shorter request.",
                         "بلغ الرد حد الطول قبل أن تصبح الإجابة جاهزة. جرّب طلباً أقصر."),
    }
    return localized(*messages.get(code, ("Charm couldn’t finish the response. Your message is saved—please retry.", "تعذر على Charm إكمال الرد. رسالتك محفوظة، يرجى إعادة المحاولة.")))


def detail(item, request):
    data = summary(item)
    data["messages"] = [
        {"id": str(message.pk), "role": message.role, "text": message.text,
         "thinking_enabled": message.thinking_enabled,
         "reasoning_text": message.reasoning_text if message.role == "assistant" else "",
         "token_usage": ({"prompt": message.prompt_tokens, "completion": message.completion_tokens,
                          "total": message.prompt_tokens + message.completion_tokens}
                         if message.prompt_tokens is not None and message.completion_tokens is not None else None),
         "attachments": [{"id": str(plan.pk), "name": plan.name, "size": plan.size, "pages": plan.pages,
                          "url": reverse("charm:plan", args=[plan.pk])} for plan in message.attachments.all()]}
        for message in item.messages.prefetch_related("attachments")
    ]
    if not deepseek.configured():
        status = "not_connected"
    elif is_reply_busy(item):
        status = "processing"
    elif data["messages"] and data["messages"][-1]["role"] == "assistant":
        status = "complete"
    elif item.reply_error:
        status = "failed"
    else:
        status = "ready"
    data["reply_status"] = status
    data["reply_error"] = reply_error_text(item.reply_error) if status == "failed" else ""
    data["reply_truncated"] = item.reply_error == "length"
    data["reply_warning"] = localized(
        "This answer reached its length limit. Ask Charm to continue if needed.",
        "بلغت هذه الإجابة حد الطول. اطلب من Charm المتابعة عند الحاجة.",
    ) if data["reply_truncated"] else ""
    data["token_balance"] = quota.snapshot(request)
    return data


@preview_only
@require_GET
@ensure_csrf_cookie
def workspace(request):
    projects = [summary(item) for item in owned(request)[:50]]
    return render(request, f"home_designs/{homepage.PREVIEW_DESIGN}/charm.html", {
        "design_version": homepage.PREVIEW_DESIGN,
        "is_design_preview": True,
        "charm_ai_configured": deepseek.configured(),
        "charm_config": {"conversations_url": reverse("charm:conversations"),
                         "usage_url": reverse("charm:usage"),
                         "ai_configured": deepseek.configured(),
                         "voice": live.client_config(request.user),
                         "token_balance": quota.snapshot(request),
                         "conversations": projects},
    })


@preview_only
@require_GET
def usage(request):
    return JsonResponse({"token_balance": quota.snapshot(request)})


def error(message, status=400):
    return JsonResponse({"error": message}, status=status)


def stream_event(name, payload):
    return f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def validate_plan(upload):
    if Path(upload.name).suffix.lower() != ".pdf" or upload.size > MAX_FILE_BYTES:
        raise ValidationError(localized("Choose a PDF up to 10 MB.", "اختر ملف PDF بحجم لا يتجاوز 10 ميجابايت."))
    try:
        parsed = inspect_pdf(upload.read(MAX_FILE_BYTES + 1))
    finally:
        upload.seek(0)
    if parsed is None:
        raise ValidationError(localized("This PDF could not be opened. Export it again and retry.", "تعذر فتح ملف PDF. صدّره مرة أخرى ثم أعد المحاولة."))
    return parsed["page_count"]


def save_message(request, item=None):
    # Modest preview quotas also bound how much private data a guest can store.
    scope = owned(request)
    owner = request.user.pk if request.user.is_authenticated else request.session["charm_guest"]
    if (bump(f"charm-send-owner:{owner}", 3600) > 60
            or bump(f"charm-send-ip:{client_ip(request)}", 3600) > 300):
        return error(localized("Too many messages. Please try again later.", "رسائل كثيرة. يرجى المحاولة لاحقاً."), 429)
    if item and is_reply_busy(item):
        return error(localized("Please wait for Charm to finish its response.", "يرجى الانتظار حتى ينتهي Charm من الرد."), 409)
    text = request.POST.get("message", "").strip()
    files = request.FILES.getlist("plans")
    if getattr(request, "charm_upload_rejected", False):
        return error(localized("Upload up to 3 PDFs, each no larger than 10 MB.", "ارفع حتى 3 ملفات PDF، بحجم لا يتجاوز 10 ميجابايت لكل ملف."), 413)
    if not text and not files:
        return error(localized("Add a message or a PDF plan.", "أضف رسالة أو مخطط PDF."))
    if len(text) > 5000 or len(files) > 3:
        return error(localized("Use up to 5,000 characters and 3 PDFs per message.", "الحد الأقصى 5000 حرف و3 ملفات PDF لكل رسالة."))
    if (item is None and scope.count() >= 50) or (item and item.messages.count() >= 200):
        return error(localized("This preview has reached its project limit. Delete an older project to continue.", "وصلت المعاينة إلى الحد الأقصى. احذف مشروعاً قديماً للمتابعة."), 429)
    used = Attachment.objects.filter(message__conversation__in=scope).aggregate(total=Sum("size"))["total"] or 0
    if used + sum(upload.size for upload in files) > MAX_STORED_BYTES:
        return error(localized("Plan storage is full. Delete an older project first.", "مساحة المخططات ممتلئة. احذف مشروعاً قديماً أولاً."), 413)
    try:
        plans = [(upload, validate_plan(upload)) for upload in files]
    except ValidationError as exc:
        return error(exc.messages[0])
    saved_files = []
    budget = quota.budget_for(request)
    try:
        with transaction.atomic():
            # Serialize admission across all this owner's conversations. An
            # UPDATE acquires the write lock on SQLite as well as PostgreSQL,
            # before reading the balance that authorizes persistent writes.
            TokenBudget.objects.filter(pk=budget.pk).update(monthly_cap=F("monthly_cap"))
            if item:
                item = Conversation.objects.select_for_update().get(pk=item.pk)
                if is_reply_busy(item):
                    return error(localized("Please wait for Charm to finish its response.", "يرجى الانتظار حتى ينتهي Charm من الرد."), 409)
            if (item is None and scope.count() >= 50) or (item and item.messages.count() >= 200):
                return error(localized("This preview has reached its project limit. Delete an older project to continue.", "وصلت المعاينة إلى الحد الأقصى. احذف مشروعاً قديماً للمتابعة."), 429)
            used = Attachment.objects.filter(message__conversation__in=scope).aggregate(total=Sum("size"))["total"] or 0
            if used + sum(upload.size for upload in files) > MAX_STORED_BYTES:
                return error(localized("Plan storage is full. Delete an older project first.", "مساحة المخططات ممتلئة. احذف مشروعاً قديماً أولاً."), 413)
            if item is None:
                title = " ".join(text.split())[:100] or Path(files[0].name).stem[:100]
                item = Conversation.objects.create(
                    title=title, user=request.user if request.user.is_authenticated else None,
                    guest_token="" if request.user.is_authenticated else request.session["charm_guest"],
                )
            message = Message.objects.create(conversation=item, text=text)
            if item.user_id:
                agent_memory.enqueue_message(message)
            for upload, pages in plans:
                plan = Attachment(message=message, name=Path(upload.name).name[:160], size=upload.size, pages=pages)
                plan.file.save(upload.name, upload, save=False)
                saved_files.append(plan.file)
                plan.save()
            item.reply_error = ""
            item.reply_token = None
            item.reply_started_at = None
            item.save(update_fields=["updated_at", "reply_error", "reply_token", "reply_started_at"])
    except Exception:
        for stored in saved_files:
            stored.delete(save=False)
        raise
    # Save first. The separate reply request can be retried without duplicating the message.
    return JsonResponse(detail(item, request), status=201)


@preview_only
@require_http_methods(["GET", "POST"])
def conversations(request):
    if request.method == "GET":
        archived = request.GET.get("archived") == "1"
        return JsonResponse({"conversations": [summary(item) for item in
                    owned(request).filter(archived_at__isnull=not archived)[:50]]})
    return save_message(request)


@preview_only
@require_http_methods(["GET", "DELETE", "PATCH"])
def conversation(request, pk):
    item = get_object_or_404(owned(request), pk=pk)
    if request.method == "DELETE":
        item.delete()
        return JsonResponse({"deleted": True})
    if request.method == "PATCH":
        try:
            payload = json.loads(request.body)
        except (ValueError, UnicodeError):
            return error("Invalid archive request.")
        if not isinstance(payload, dict) or type(payload.get("archived")) is not bool:
            return error("Invalid archive request.")
        item.archived_at = timezone.now() if payload["archived"] else None
        item.save(update_fields=["archived_at"])
        return JsonResponse(summary(item))
    return JsonResponse(detail(item, request))


@preview_only
@require_POST
def messages(request, pk):
    return save_message(request, get_object_or_404(owned(request), pk=pk))


@preview_only
@require_POST
def reply(request, pk):
    item = get_object_or_404(owned(request), pk=pk)
    if not deepseek.configured():
        return JsonResponse(detail(item, request))
    latest = item.messages.last()
    if not latest or latest.role == "assistant":
        return JsonResponse(detail(item, request))
    token = uuid.uuid4()
    now = timezone.now()
    claimable = (Q(reply_token__isnull=True) | Q(reply_started_at__isnull=True)
                 | Q(reply_started_at__lte=now - timedelta(seconds=REPLY_LEASE_SECONDS)))
    claimed = Conversation.objects.filter(pk=pk).filter(claimable).update(
        reply_token=token, reply_started_at=now, reply_error="")
    if not claimed:
        item.refresh_from_db()
        return JsonResponse(detail(item, request), status=202)
    thinking = request.POST.get("thinking") == "1"

    def generate():
        failure = ""
        reply_note = ""
        try:
            yield stream_event("start", {"thinking": thinking})
            # Re-read after claiming: another request may have finished this turn.
            latest_message = item.messages.last()
            if latest_message.role == "assistant":
                raise AlreadyCompleted
            if bump(f"charm-ai-owner:{request.user.pk if request.user.is_authenticated else request.session['charm_guest']}", 3600) > 30 or bump(
                f"charm-ai-ip:{client_ip(request)}", 3600) > 300:
                raise deepseek.DeepSeekError("rate_limit")
            provider_messages = deepseek.build_messages(item, translation.get_language())
            step_budget = quota.StepBudget(request)
            completion = None
            for event in deepseek.stream_agent_completion(provider_messages, 8192 if thinking else 4096,
                                                          thinking=thinking, user_id=item.user_id,
                                                          step_budget=step_budget,
                                                          request_id=f"chat:{item.pk}:{latest_message.pk}"):
                if event["type"] == "complete":
                    completion = event["completion"]
                else:
                    yield stream_event(event["type"], {"delta": event["delta"]})
            if completion is None:
                raise deepseek.DeepSeekError("invalid_response")
            reply_note = "length" if completion.finish_reason == "length" else ""
            with transaction.atomic():
                locked = Conversation.objects.select_for_update().filter(pk=pk, reply_token=token).first()
                if locked and locked.messages.last().pk == latest_message.pk:
                    saved_reply, _ = Message.objects.get_or_create(reply_to=latest_message, defaults={
                        "conversation": locked, "role": "assistant", "text": completion.text,
                        "thinking_enabled": thinking, "reasoning_text": completion.reasoning_text,
                        "prompt_tokens": completion.prompt_tokens, "completion_tokens": completion.completion_tokens})
                    if locked.user_id:
                        agent_memory.enqueue_message(saved_reply)
                    locked.save(update_fields=["updated_at"])
        except AlreadyCompleted:
            pass
        except quota.QuotaExceeded:
            failure = "quota"
        except deepseek.DeepSeekError as exc:
            failure = exc.code
            logger.warning("Charm provider response failed: %s", failure)
        except GeneratorExit:
            failure = "unavailable"
            raise
        except Exception:
            # Never expose request bodies, keys or provider diagnostics.
            failure = "unavailable"
            logger.warning("Charm provider response failed unexpectedly")
        finally:
            Conversation.objects.filter(pk=pk, reply_token=token).update(
                reply_token=None, reply_started_at=None, reply_error=failure or reply_note)
        finished = get_object_or_404(owned(request), pk=pk)
        yield stream_event("complete" if not failure else "failed", {"detail": detail(finished, request)})

    response = StreamingHttpResponse(ReplyStream(generate(), pk, token), content_type="text/event-stream; charset=utf-8")
    response["X-Accel-Buffering"] = "no"
    return response


@preview_only
@require_GET
def download_plan(request, pk):
    plan = get_object_or_404(Attachment, pk=pk, message__conversation__in=owned(request))
    try:
        response = FileResponse(plan.file.open("rb"), as_attachment=True, filename=plan.name, content_type="application/pdf")
    except FileNotFoundError as exc:
        raise Http404 from exc
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = "sandbox"
    return response
