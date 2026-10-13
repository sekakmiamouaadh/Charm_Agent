"""Monthly DeepSeek allowances; usage is charged from the provider response."""
import json
import re
from dataclasses import dataclass
from datetime import date, timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from .models import TokenBudget, TokenReservation, TokenUsage


class QuotaExceeded(Exception):
    pass


class ReservationConflict(Exception):
    """A reservation is missing, already resolved differently, or inconsistent."""


def unlimited(request):
    user = request.user
    return bool(user.is_authenticated and user.is_active and user.is_superuser)


def current_month():
    today = timezone.now().date()  # Django's aware now is UTC.
    return today.replace(day=1)


def reset_date(month):
    return date(month.year + (month.month == 12), month.month % 12 + 1, 1)


def budget_for(request):
    if request.user.is_authenticated:
        budget, _ = TokenBudget.objects.get_or_create(
            user=request.user, defaults={"monthly_cap": settings.CHARM_USER_MONTHLY_TOKEN_CAP})
    else:
        token = request.session.get("charm_guest")
        if not token:
            import secrets
            token = secrets.token_hex(32)
            request.session["charm_guest"] = token
        budget, _ = TokenBudget.objects.get_or_create(
            guest_token=token, defaults={"monthly_cap": settings.CHARM_GUEST_MONTHLY_TOKEN_CAP})
    return budget


def claim_guest(request, token):
    """Move settled guest use into the account when its projects are claimed.

    An in-flight or uncertain reservation stays on the guest row until it is
    settled or reconciled; subsequent account requests can claim it then.
    """
    if not token or not request.user.is_authenticated:
        return False
    with transaction.atomic():
        guest = TokenBudget.objects.select_for_update().filter(guest_token=token).first()
        if not guest:
            return False
        account = budget_for(request)
        for old in TokenUsage.objects.select_for_update().filter(budget=guest):
            resolved = old.reservations.filter(status__in=(
                TokenReservation.Status.SETTLED, TokenReservation.Status.RELEASED))
            if old.used_tokens or resolved.exists():
                target, _ = TokenUsage.objects.get_or_create(budget=account, month=old.month)
                if old.used_tokens:
                    TokenUsage.objects.filter(pk=target.pk).update(
                        prompt_tokens=F("prompt_tokens") + old.prompt_tokens,
                        completion_tokens=F("completion_tokens") + old.completion_tokens,
                    )
                    TokenUsage.objects.filter(pk=old.pk).update(prompt_tokens=0, completion_tokens=0)
                resolved.update(usage=target)
        if guest.months.filter(held_tokens__gt=0).exists():
            return True
        guest.delete()
        return False


def guest_hold(request):
    if not request.user.is_authenticated:
        return 0
    token = request.session.get("charm_guest")
    if not token:
        return 0
    guest = TokenBudget.objects.filter(guest_token=token).first()
    if not guest:
        return 0
    month = TokenUsage.objects.filter(budget=guest, month=current_month()).first()
    return month.held_tokens if month else 0


def month_for(budget):
    month, _ = TokenUsage.objects.get_or_create(budget=budget, month=current_month())
    return month


def snapshot(request):
    budget = budget_for(request)
    month = month_for(budget)
    used = month.used_tokens
    held = month.held_tokens + guest_hold(request)
    no_limit = unlimited(request)
    return {
        "prompt_tokens": month.prompt_tokens,
        "completion_tokens": month.completion_tokens,
        "used_tokens": used,
        "held_tokens": held,
        "unlimited": no_limit,
        "cap_tokens": None if no_limit else budget.monthly_cap,
        "remaining_tokens": None if no_limit else max(0, budget.monthly_cap - used - held),
        "resets_at": reset_date(month.month).isoformat(),
        "is_guest": not request.user.is_authenticated,
    }


def prompt_allowance(messages, tools=None):
    """Conservatively bound a provider step, including tool schemas/history.

    Continuations contain tool calls and hidden reasoning in addition to plain
    message content. Count the serialized UTF-8 request data, then leave room
    for provider framing rather than estimating only visible text.
    """
    payload = {"messages": messages, "tools": tools or []}
    return (len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            + 64 * len(messages) + 256)


@dataclass(frozen=True)
class Reservation:
    usage_id: int
    tokens: int
    max_output_tokens: int
    ledger_id: object


def reserve(request, messages, output_cap=4096, tools=None):
    budget = budget_for(request)
    usage = month_for(budget)
    if unlimited(request):
        # Preserve provider usage accounting without reserving a monthly cap.
        # The per-response output limit still bounds each provider request.
        row = TokenReservation.objects.create(
            usage=usage, reserved_tokens=0, max_output_tokens=output_cap)
        return Reservation(usage.pk, 0, output_cap, row.pk)
    prompt_limit = prompt_allowance(messages, tools)
    for _ in range(2):
        with transaction.atomic():
            usage.refresh_from_db()
            budget.refresh_from_db(fields=["monthly_cap"])
            inherited_hold = guest_hold(request)
            free = budget.monthly_cap - usage.used_tokens - usage.held_tokens - inherited_hold - prompt_limit
            if free < 64:
                raise QuotaExceeded
            output_limit = min(output_cap, free)
            amount = prompt_limit + output_limit
            updated = TokenUsage.objects.filter(pk=usage.pk).filter(
                prompt_tokens__lte=budget.monthly_cap - inherited_hold - amount - F("completion_tokens") - F("held_tokens")
            ).update(held_tokens=F("held_tokens") + amount)
            if updated:
                row = TokenReservation.objects.create(
                    usage=usage, reserved_tokens=amount, max_output_tokens=output_limit)
                return Reservation(usage.pk, amount, output_limit, row.pk)
    raise QuotaExceeded


def _counts(prompt_tokens, completion_tokens):
    if not all(type(value) is int and value >= 0 for value in (prompt_tokens, completion_tokens)):
        raise ValueError("Provider token usage must be nonnegative integers")


def _locked(reservation):
    row = TokenReservation.objects.select_for_update().get(pk=reservation.ledger_id)
    if row.usage_id != reservation.usage_id or row.reserved_tokens != reservation.tokens:
        raise ReservationConflict("Reservation does not match its ledger row")
    return row


def _settle(row, prompt_tokens, completion_tokens, *, source, actor="", note=""):
    _counts(prompt_tokens, completion_tokens)
    if row.status == TokenReservation.Status.SETTLED:
        if (row.prompt_tokens, row.completion_tokens) != (prompt_tokens, completion_tokens):
            raise ReservationConflict("Reservation was settled with different usage")
        return row
    if row.status not in (TokenReservation.Status.ACTIVE, TokenReservation.Status.UNCERTAIN):
        raise ReservationConflict("Reservation was already released")
    updated = TokenUsage.objects.filter(pk=row.usage_id, held_tokens__gte=row.reserved_tokens).update(
        held_tokens=F("held_tokens") - row.reserved_tokens,
        prompt_tokens=F("prompt_tokens") + prompt_tokens,
        completion_tokens=F("completion_tokens") + completion_tokens,
    )
    if not updated:
        raise ReservationConflict("Reservation hold is missing")
    row.status = TokenReservation.Status.SETTLED
    row.prompt_tokens = prompt_tokens
    row.completion_tokens = completion_tokens
    row.resolved_at = timezone.now()
    row.resolution_source = source
    row.resolution_note = note
    row.reconciled_by = actor
    row.save(update_fields=["status", "prompt_tokens", "completion_tokens", "resolved_at",
                            "resolution_source", "resolution_note", "reconciled_by"])
    return row


def _release(row, *, source, actor="", note=""):
    if row.status == TokenReservation.Status.RELEASED:
        return row
    if row.status == TokenReservation.Status.SETTLED:
        raise ReservationConflict("Reservation was already settled")
    if row.status == TokenReservation.Status.UNCERTAIN and source != "manual_confirmed_nonbilling":
        raise ReservationConflict("Unknown provider usage requires manual confirmation")
    updated = TokenUsage.objects.filter(pk=row.usage_id, held_tokens__gte=row.reserved_tokens).update(
        held_tokens=F("held_tokens") - row.reserved_tokens)
    if not updated:
        raise ReservationConflict("Reservation hold is missing")
    row.status = TokenReservation.Status.RELEASED
    row.resolved_at = timezone.now()
    row.resolution_source = source
    row.resolution_note = note
    row.reconciled_by = actor
    row.save(update_fields=["status", "resolved_at", "resolution_source",
                            "resolution_note", "reconciled_by"])
    return row


def settle(reservation, prompt_tokens, completion_tokens):
    with transaction.atomic():
        return _settle(_locked(reservation), prompt_tokens, completion_tokens,
                       source="provider_usage")


def release(reservation):
    """Release an active request rejected before provider billing."""
    with transaction.atomic():
        return _release(_locked(reservation), source="provider_rejected")


def mark_uncertain(reservation, failure_code):
    """Keep an unknown provider outcome held for a human reconciliation."""
    safe_code = (failure_code if isinstance(failure_code, str) and
                 re.fullmatch(r"[A-Za-z0-9_]{1,40}", failure_code) else "unknown")
    with transaction.atomic():
        row = _locked(reservation)
        if row.status == TokenReservation.Status.ACTIVE:
            row.status = TokenReservation.Status.UNCERTAIN
            row.failure_code = safe_code[:40]
            row.save(update_fields=["status", "failure_code"])
        return row


def reconcile_uncertain(reservation_id, *, actor, note, prompt_tokens=None,
                        completion_tokens=None, confirmed_nonbilling=False):
    """Manually resolve an unknown call after checking provider billing records.

    A confirmed nonbilling result is required to release the hold. Otherwise
    both authoritative provider token counts must be supplied. This is a
    Django-shell/operations helper, not a customer-facing endpoint. A crashed
    process can leave an active row; that row is eligible after one hour.
    """
    if not isinstance(actor, str) or not actor.strip() or len(actor) > 150:
        raise ValueError("A staff actor is required")
    if not isinstance(note, str) or not note.strip() or len(note) > 500:
        raise ValueError("A reconciliation note is required")
    if type(confirmed_nonbilling) is not bool:
        raise ValueError("confirmed_nonbilling must be a boolean")
    if confirmed_nonbilling == (prompt_tokens is not None or completion_tokens is not None):
        raise ValueError("Provide provider usage or confirmed_nonbilling, not both")
    if not confirmed_nonbilling:
        _counts(prompt_tokens, completion_tokens)
    with transaction.atomic():
        row = TokenReservation.objects.select_for_update().get(pk=reservation_id)
        if (row.status == TokenReservation.Status.ACTIVE and
                row.created_at > timezone.now() - timedelta(hours=1)):
            raise ReservationConflict("An in-flight request is not ready for manual reconciliation")
        if confirmed_nonbilling:
            return _release(row, source="manual_confirmed_nonbilling", actor=actor.strip(),
                            note=note.strip())
        return _settle(row, prompt_tokens, completion_tokens,
                       source="manual_provider_usage", actor=actor.strip(), note=note.strip())


class StepBudget:
    """One reservation for each paid model call in a tool-using turn.

    Known usage is settled before the next call. A rejected call releases its
    hold; a call with an unknown provider outcome keeps only its own hold for
    later reconciliation. The object is scoped to one streaming turn.
    """

    _REJECTED = {"credentials", "credits", "rate_limit", "context_limit",
                 "plan_limit", "not_connected"}

    def __init__(self, request):
        self.request = request
        self.active = None

    def start(self, messages, tools, output_cap):
        if self.active is not None:
            raise RuntimeError("A model-step reservation is already active")
        self.active = reserve(self.request, messages, output_cap=output_cap, tools=tools)
        return self.active.max_output_tokens

    def finish(self, prompt_tokens, completion_tokens):
        if self.active is None:
            raise RuntimeError("No model-step reservation is active")
        settle(self.active, prompt_tokens, completion_tokens)
        self.active = None

    def abort(self, error):
        if self.active is None:
            return
        usage = getattr(error, "usage", None)
        if (isinstance(usage, tuple) and len(usage) == 2
                and all(type(value) is int and value >= 0 for value in usage)):
            settle(self.active, *usage)
        elif getattr(error, "code", None) in self._REJECTED:
            release(self.active)
        else:
            # A disconnect, malformed response, or interrupted stream may
            # still have cost tokens. Keep this hold until staff reconciles it.
            mark_uncertain(self.active, getattr(error, "code", type(error).__name__))
        self.active = None
