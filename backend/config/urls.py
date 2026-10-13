import os
from django.conf import settings
from django.conf.urls.i18n import i18n_patterns
from django.contrib import admin
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import include, path
from django.views.generic import RedirectView
from apps.charm.views import coming_soon

def home(request):
    return redirect("charm:workspace")

def health(request):
    return JsonResponse({"status":"ok", "service":"charm-agent", "revision":os.environ.get("CHARM_AGENT_REVISION", "development")})

def website_page(page):
    return RedirectView.as_view(url="https://charmtechnology.net/" + page, permanent=False)

core_patterns = ([path("",home,name="home"),path("design-preview/",home,name="design_preview"),path("privacy/",website_page("privacy/"),name="privacy")],"core")
urlpatterns = [path("api/v1/agent/health/",health,name="agent_health"),path("health/",health,name="health"),path("admin/",admin.site.urls),path("i18n/",include("django.conf.urls.i18n"))]
urlpatterns += i18n_patterns(
    path("charm/",coming_soon,name="charm_coming_soon"),
    path("design-preview/charm/",include("apps.charm.urls")),
    path("api/v1/agent/",include("apps.charm.urls",namespace="agent_api")),
    path("account/",include("apps.accounts.urls")),
    path("",include(core_patterns)),prefix_default_language=False)
