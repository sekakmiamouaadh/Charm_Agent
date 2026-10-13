"""Fail-closed admin login limiting shared with the customer login."""

import logging

from django.http import HttpResponse
from django.utils.deprecation import MiddlewareMixin

from . import throttle

logger = logging.getLogger(__name__)


class AdminLoginThrottleMiddleware(MiddlewareMixin):
    """Reserve attempts after CSRF validation, before the admin view authenticates."""

    def process_view(self, request, view_func, view_args, view_kwargs):
        if request.method != "POST" or request.path != "/admin/login/":
            return None
        name = request.POST.get("username", "").strip()
        if not name or not request.POST.get("password"):
            return None
        try:
            if throttle.reserve_login_attempt(request, name):
                response = HttpResponse("Too many sign-in attempts. Try again later.", status=429)
                response["Retry-After"] = str(throttle.login_window())
                response["Cache-Control"] = "no-store"
                return response
        except Exception:
            logger.exception("Admin login rate-limit update failed")
            return HttpResponse("Sign-in is temporarily unavailable.", status=503)
        request._charm_admin_login_name = name
        return None

    def process_response(self, request, response):
        name = getattr(request, "_charm_admin_login_name", "")
        if name and response.status_code in (302, 303) and request.user.is_authenticated:
            throttle.clear_login_failures(name)
        return response
