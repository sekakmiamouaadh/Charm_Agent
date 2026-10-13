"""Database counters shared by threads, workers and instances."""
from datetime import timedelta
from hashlib import sha256
from django.db.models import F
from django.utils import timezone
from .models import RateLimitCounter


def _key(key):
    return sha256(key.encode()).hexdigest()


def count(key):
    row = RateLimitCounter.objects.filter(pk=_key(key), expires_at__gt=timezone.now()).first()
    return row.count if row else 0


def bump(key, window):
    now = timezone.now()
    query = RateLimitCounter.objects.filter(pk=_key(key))
    # Successful logins clear their counter, and the mail worker removes expired
    # rows. Either can delete this row between our queries. Reserve again if so;
    # an ordinary successful login must not make a concurrent login return 503.
    for _ in range(3):
        _row, created = RateLimitCounter.objects.get_or_create(
            pk=_key(key), defaults={'count': 1, 'expires_at': now + timedelta(seconds=window)})
        if created:
            return 1
        # Conditional reset: only one concurrent request starts the new window.
        if query.filter(expires_at__lte=now).update(count=1, expires_at=now + timedelta(seconds=window)):
            return 1
        if not query.update(count=F('count') + 1):
            continue
        value = query.values_list('count', flat=True).first()
        if value is not None:
            return value
    # Keep authentication fail-closed during sustained database contention.
    raise RuntimeError('Rate-limit counter changed repeatedly during reservation')


def clear(key):
    RateLimitCounter.objects.filter(pk=_key(key)).delete()
