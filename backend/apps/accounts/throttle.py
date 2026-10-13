"""Shared database rate limits for customer and admin authentication."""

import hashlib
import logging
import unicodedata

from django.conf import settings
from apps.core import rate_limits
from django.utils.translation import gettext_lazy as _

from apps.core.network import client_ip

logger = logging.getLogger(__name__)

KEY_PREFIX = "account-throttle"

#: Password attempts allowed against one account within the window.
DEFAULT_LOGIN_ACCOUNT_LIMIT = 8

#: Password attempts allowed from one address, across every account.
DEFAULT_LOGIN_IP_LIMIT = 30

DEFAULT_LOGIN_WINDOW = 15 * 60

#: Accounts one address may create within the window. A household or an office
#: shares one address, so this is not one.
DEFAULT_SIGNUP_IP_LIMIT = 10

DEFAULT_SIGNUP_WINDOW = 60 * 60

SIGNUP_THROTTLED_MESSAGE = _(
    "Several accounts have already been created from this connection in the "
    "last hour, so this one was not. Please try again later, or contact us and "
    "we will set yours up."
)


def _setting(name, default):
    return int(getattr(settings, name, default) or default)


def _count(key):
    try:
        return rate_limits.count(key)
    except Exception:  # noqa: BLE001 - a cache fault must not lock anyone out
        logger.warning("Account rate-limit cache unavailable; allowing this request.", exc_info=True)
        return 0


def _bump(key, window):
    try:
        rate_limits.bump(key, window)
    except Exception:  # noqa: BLE001 - a cache fault must not lock anyone out
        logger.warning("Account rate-limit cache unavailable; attempt not counted.", exc_info=True)


def _account_key(email):
    """
    The per-account counter's key.

    Hashed, so the cache never holds an address in plain text, and so an
    address of any length or character set still makes a valid key.
    """
    # Django's UsernameField normalizes before authentication. Compatibility
    # spellings must reserve and clear the same account counter on every route.
    canonical = unicodedata.normalize("NFKC", email).strip().lower()
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"{KEY_PREFIX}:login:account:{digest}"


def _ip_key(scope, request):
    return f"{KEY_PREFIX}:{scope}:ip:{client_ip(request)}"


# -- Log in -----------------------------------------------------------------


def login_window():
    return _setting("ACCOUNT_LOGIN_WINDOW", DEFAULT_LOGIN_WINDOW)


def reserve_login_attempt(request, email):
    """Atomically count a password attempt before checking it on either route.

    Both the customer and admin login use these keys. A database failure raises
    to the caller, which refuses authentication rather than failing open.
    """
    window = login_window()
    ip_count = rate_limits.bump(_ip_key("login", request), window)
    if ip_count > _setting("ACCOUNT_LOGIN_IP_LIMIT", DEFAULT_LOGIN_IP_LIMIT):
        logger.warning("Login rate limit hit for IP %s.", client_ip(request))
        return True
    account_count = rate_limits.bump(_account_key(email), window) if email else 0
    blocked = bool(email and account_count > _setting("ACCOUNT_LOGIN_ACCOUNT_LIMIT", DEFAULT_LOGIN_ACCOUNT_LIMIT))
    if blocked:
        logger.warning("Login rate limit hit for IP %s.", client_ip(request))
    return bool(blocked)


def clear_login_failures(email):
    """A successful log-in resets its account counter; IP traffic stays counted."""
    try:
        rate_limits.clear(_account_key(email))
    except Exception:  # noqa: BLE001 - a cache fault must not break a log-in
        logger.warning("Account rate-limit cache unavailable; failures not cleared.", exc_info=True)


def login_throttled_message():
    minutes = max(1, round(login_window() / 60))
    return _(
        "There have been too many attempts to log in to this account. For its "
        "security, please wait %(minutes)s minutes before trying again."
    ) % {"minutes": minutes}


# -- Sign up ----------------------------------------------------------------


def signup_window():
    return _setting("ACCOUNT_SIGNUP_WINDOW", DEFAULT_SIGNUP_WINDOW)


def signup_blocked(request):
    if _count(_ip_key("signup", request)) >= _setting("ACCOUNT_SIGNUP_IP_LIMIT", DEFAULT_SIGNUP_IP_LIMIT):
        logger.warning("Sign-up rate limit hit for IP %s.", client_ip(request))
        return True
    return False


def record_signup(request):
    _bump(_ip_key("signup", request), signup_window())
