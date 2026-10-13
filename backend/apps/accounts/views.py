"""
Log in, sign up and log out.

Accounts exist for Charm Home Agent. The header's Charm panel invites a
visitor to sign up; confirming the account email grants Home Agent access.
There is no profile page yet: the header shows who is signed in and carries
the log-out button, and that is the whole account surface for now.

These are Django's own authentication views with two corrections that matter
on this site:

* `LoginView` puts the *Django* site into the template context as `site`. That
  would shadow this project's `SiteSettings` — the object every header, footer
  and page title reads — and render them blank, so it is taken out again.
* Both forms are rate limited before any password is checked. See
  `throttle.py`.
"""

import logging

from django.conf import settings
from django.contrib.auth import login as auth_login
from django.contrib.auth import views as auth_views
from django.db import IntegrityError, transaction
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import resolve_url
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters
from django.views.generic import FormView
from django.utils import timezone

from . import throttle
from .forms import LoginForm, SignUpForm

logger = logging.getLogger(__name__)


def _refused(view, form, message, retry_after):
    """
    Re-render a form that a rate limit refused, with the reason and a 429.

    Not a bare status code: the person most likely to see this is a customer
    who has mistyped a password several times, and they need the explanation
    and the form, not a dead end.
    """
    response = view.render_to_response(
        view.get_context_data(form=form, form_error=message), status=429
    )
    response["Retry-After"] = str(retry_after)
    return response


class LoginView(auth_views.LoginView):
    template_name = "accounts/login.html"
    form_class = LoginForm
    redirect_authenticated_user = True

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Django's site, not this project's SiteSettings. See the module docstring.
        context.pop("site", None)
        context.pop("site_name", None)
        return context

    def post(self, request, *args, **kwargs):
        email = request.POST.get("username", "").strip()
        if email and request.POST.get("password"):
            try:
                blocked = throttle.reserve_login_attempt(request, email)
            except Exception:
                logger.exception("Customer login rate-limit update failed")
                return HttpResponse("Sign-in is temporarily unavailable.", status=503)
            if blocked:
                # An unbound form cannot accidentally verify the supplied password.
                form = self.get_form_class()(request, initial={"username": email})
                return _refused(self, form, throttle.login_throttled_message(), throttle.login_window())
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        throttle.clear_login_failures(form.cleaned_data["username"])
        return super().form_valid(form)


@method_decorator(
    [sensitive_post_parameters("password1", "password2"), csrf_protect, never_cache],
    name="dispatch",
)
class SignUpView(auth_views.RedirectURLMixin, FormView):
    """Create an account, log it in, and return to where the visitor was."""

    template_name = "accounts/signup.html"
    form_class = SignUpForm

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            redirect_to = self.get_success_url()
            if redirect_to == request.path:
                redirect_to = self.get_default_redirect_url()
            return HttpResponseRedirect(redirect_to)
        return super().dispatch(request, *args, **kwargs)

    def get_default_redirect_url(self):
        return resolve_url(settings.LOGIN_REDIRECT_URL)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context[self.redirect_field_name] = self.get_redirect_url()
        return context

    def post(self, request, *args, **kwargs):
        if throttle.signup_blocked(request):
            if request.headers.get("Accept") == "application/json":
                response = JsonResponse({"error": str(throttle.SIGNUP_THROTTLED_MESSAGE)}, status=429)
                response["Retry-After"] = str(throttle.signup_window())
                return response
            # Keep what they typed, bar the passwords, so trying again later
            # does not mean starting from nothing.
            initial = {name: request.POST.get(name, "") for name in ("first_name", "last_name", "email")}
            form = self.get_form_class()(initial=initial)
            return _refused(self, form, throttle.SIGNUP_THROTTLED_MESSAGE, throttle.signup_window())
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        if form.is_spam:
            return self._pretend_success()

        try:
            with transaction.atomic():
                user = form.save()
                from .models import BetaEnrollment
                from .emails import queue_verification
                enrollment = BetaEnrollment.objects.create(user=user, email=user.email)
                queue_verification(enrollment)
        except IntegrityError:
            # Two submissions for one address raced past `clean_email`, and
            # the unique username caught the second.
            form.add_error("email", form.error_messages["duplicate_email"])
            return self.form_invalid(form)

        throttle.record_signup(self.request)
        auth_login(self.request, user)
        logger.info("Account %s created.", user.pk)
        if self.request.headers.get("Accept") == "application/json":
            return JsonResponse({"verification_required": True, "email": user.email}, status=201)
        return HttpResponseRedirect(self.get_success_url())

    def form_invalid(self, form):
        # A bot that filled the honeypot and got something else wrong still
        # sees success, so no combination of inputs reveals the trap.
        if form.is_spam:
            return self._pretend_success()
        if self.request.headers.get("Accept") == "application/json":
            return JsonResponse({"errors": {name: [str(error) for error in errors]
                                            for name, errors in form.errors.items()}}, status=400)
        return super().form_invalid(form)

    def _pretend_success(self):
        logger.info("Honeypot tripped on the sign-up form; no account created.")
        if self.request.headers.get("Accept") == "application/json":
            return JsonResponse({"verification_required": True}, status=201)
        return HttpResponseRedirect(self.get_success_url())


class LogoutView(auth_views.LogoutView):
    """
    Log out, and return to the page the button was pressed on.

    POST only, as Django requires: a log-out link that any other site could
    embed would sign visitors out behind their backs.
    """

    def post(self, request, *args, **kwargs):
        # A native device session must not outlive logout of its access cookie.
        if request.user.is_authenticated and request.session.session_key:
            from .models import MobileSession
            MobileSession.objects.filter(
                user=request.user,
                session_key=request.session.session_key,
                revoked_at__isnull=True,
            ).update(revoked_at=timezone.now())
        return super().post(request, *args, **kwargs)

    def get_success_url(self):
        url = super().get_success_url()
        # Django renders a "logged out" template when the target is the
        # log-out address itself. This site has none, so go home instead.
        if url == self.request.get_full_path():
            return resolve_url(settings.LOGOUT_REDIRECT_URL or "core:home")
        return url


from urllib.parse import urlsplit
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core import signing
from django.shortcuts import render, redirect
from django.urls import reverse_lazy
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.generic import TemplateView
from apps.core import rate_limits
from apps.core.network import client_ip
from .forms import RecoveryForm, NewPasswordForm
from .models import BetaEnrollment
from .emails import queue_verification


class CustomerContextMixin:
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.pop('site', None)
        context.pop('site_name', None)
        return context


class PasswordResetView(CustomerContextMixin, auth_views.PasswordResetView):
    template_name = 'accounts/password_reset.html'
    email_template_name = 'accounts/password_reset_email.txt'
    subject_template_name = 'accounts/password_reset_subject.txt'
    form_class = RecoveryForm
    success_url = reverse_lazy('accounts:password_reset_done')

    def form_valid(self, form):
        # Generic success for unknown and limited addresses prevents enumeration.
        ip_count = rate_limits.bump('recovery:ip:' + client_ip(self.request), 3600)
        email_count = rate_limits.bump('recovery:email:' + form.cleaned_data['email'].lower(), 3600)
        if ip_count <= 10 and email_count <= 3:
            origin = urlsplit(settings.PUBLIC_SITE_URL)
            form.save(domain_override=origin.netloc, use_https=origin.scheme == 'https',
                from_email=settings.DEFAULT_FROM_EMAIL,
                subject_template_name=self.subject_template_name,
                email_template_name=self.email_template_name, request=self.request)
        return redirect(self.success_url)


class PasswordResetConfirmView(CustomerContextMixin, auth_views.PasswordResetConfirmView):
    template_name = 'accounts/password_reset_confirm.html'
    form_class = NewPasswordForm
    success_url = reverse_lazy('accounts:password_reset_complete')


class BetaStatusView(LoginRequiredMixin, TemplateView):
    template_name = 'accounts/beta_status.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        enrollment, _created = BetaEnrollment.objects.get_or_create(user=self.request.user,
            defaults={'email': self.request.user.email})
        if enrollment.email != self.request.user.email:
            enrollment.email = self.request.user.email
            enrollment.verified_at = enrollment.invited_at = None
            enrollment.save()
        context['enrollment'] = enrollment
        return context

    def post(self, request, *args, **kwargs):
        context = self.get_context_data()
        enrollment = context['enrollment']
        if not enrollment.is_verified:
            count = rate_limits.bump('verify:user:' + str(request.user.pk), 3600)
            ip_count = rate_limits.bump('verify:ip:' + client_ip(request), 3600)
            if count <= 3 and ip_count <= 10:
                queue_verification(enrollment)
                context['notice'] = _('Check your inbox shortly for a confirmation email.')
            else:
                context['notice'] = _('Please wait an hour before requesting another confirmation email.')
        return self.render_to_response(context)


class VerifyEmailView(TemplateView):
    template_name = 'accounts/verify_email.html'

    def enrollment(self):
        try:
            data = signing.loads(self.kwargs['token'], salt='beta-email', max_age=86400)
            return BetaEnrollment.objects.select_related('user').get(
                user_id=data['user'], email=data['email'], user__email=data['email'])
        except (signing.BadSignature, KeyError, BetaEnrollment.DoesNotExist):
            return None

    def get_context_data(self, **kwargs):
        return super().get_context_data(valid=bool(self.enrollment()), **kwargs)

    def post(self, request, *args, **kwargs):
        enrollment = self.enrollment()
        if not enrollment:
            return self.render_to_response(self.get_context_data(), status=400)
        if not enrollment.verified_at:
            enrollment.verified_at = timezone.now()
            enrollment.save(update_fields=['verified_at'])
        return render(request, self.template_name, {'valid': True, 'confirmed': True})
