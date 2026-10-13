"""Server-owned turn timestamp for relative scheduling, isolated per thread/task.

The clock starts at the final human input fragment (voice) or agent entry (text),
not at the later tool execution. Never populate it from model tool arguments.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from django.utils import timezone

_received_at = ContextVar("charm_request_received_at", default=None)


def current():
    return _received_at.get()


@contextmanager
def bind(received_at=None):
    if received_at is None:
        received_at = current() or timezone.now()
    if timezone.is_naive(received_at):
        raise ValueError("Request time must have a timezone.")
    token = _received_at.set(received_at)
    try:
        yield received_at
    finally:
        _received_at.reset(token)
