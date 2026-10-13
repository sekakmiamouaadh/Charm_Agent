"""Private, online-only Home Agent installation metadata and launch entry."""
from django.contrib.auth.views import redirect_to_login
from django.http import Http404, JsonResponse
from django.shortcuts import redirect
from django.templatetags.static import static
from django.urls import reverse
from django.utils import translation
from django.views.decorators.http import require_GET

from .views import has_charm_access, preview_only

# One installed application identity across EN/AR and future preview versions.
APP_ID = "/charm-home-agent"
APP_ASSETS = "home_designs/v5/app/"


def _private(response):
    response["Cache-Control"] = "private, no-store"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


@require_GET
def entry(request):
    """Re-check authorization every time a saved Home Screen icon is opened."""
    if not request.user.is_authenticated:
        return _private(redirect_to_login(
            reverse("charm:app_entry"), login_url=reverse("accounts:login"),
        ))
    if not has_charm_access(request):
        raise Http404
    return _private(redirect(f'{reverse("charm:workspace")}?mode=home'))


@preview_only
@require_GET
def manifest(request):
    """No sessions, user identifiers, API credentials or offline cache metadata."""
    if not request.user.is_active:
        raise Http404
    rtl = (translation.get_language() or "en").startswith("ar")
    return JsonResponse({
        "id": APP_ID,
        "name": "Charm Home Agent",
        "short_name": "Charm",
        "description": "وكيل Charm المنزلي" if rtl else "Charm Home Agent",
        "lang": "ar" if rtl else "en",
        "dir": "rtl" if rtl else "ltr",
        "start_url": reverse("charm:app_entry"),
        # Both locale paths and the existing sign-in flow stay in the app window.
        # Manifest scope controls presentation only; server authorization remains mandatory.
        "scope": "/",
        "display": "standalone",
        "background_color": "#0a0a0a",
        "theme_color": "#0a0a0a",
        "icons": [
            {"src": static(f"{APP_ASSETS}icon-{size}.png"), "sizes": f"{size}x{size}",
             "type": "image/png", "purpose": "any maskable"}
            for size in (192, 512)
        ],
    }, content_type="application/manifest+json")
