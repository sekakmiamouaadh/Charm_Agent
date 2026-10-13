from django.conf import settings
from django.urls import reverse
from django.utils.translation import get_language
from .models import SiteSettings

def site_context(request):
    language = get_language() or settings.LANGUAGE_CODE
    match = getattr(request,"resolver_match",None)
    return {"site":SiteSettings.load(),"current_language":language,"is_rtl":language.split("-")[0]=="ar", "available_languages":settings.LANGUAGES,"nav_items":[],"footer_services":[],"auth_next":request.get_full_path() if match and match.namespace!="accounts" else ""}
