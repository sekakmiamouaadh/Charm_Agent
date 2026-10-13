"""Template helpers shared across the site."""

import os

import bleach
import markdown as markdown_lib
from django import template
from django.conf import settings
from django.http import QueryDict
from django.urls import translate_url
from django.utils.safestring import mark_safe

register = template.Library()


@register.simple_tag(takes_context=True)
def language_url(context, language_code):
    """Return the current page's path in `language_code`."""
    request = context.get("request")
    if request is None:
        return "/"
    return translate_url(request.get_full_path(), language_code)


@register.simple_tag(takes_context=True)
def absolute_language_url(context, language_code):
    """Fully-qualified variant of `language_url`, for hreflang and canonicals."""
    request = context.get("request")
    if request is None:
        return ""
    return request.build_absolute_uri(translate_url(request.get_full_path(), language_code))


@register.simple_tag(takes_context=True)
def canonical_url(context):
    """
    The canonical address for the current page.

    Not simply `request.build_absolute_uri()`: that keeps the whole query
    string, so the same article reached from a newsletter link
    (`?utm_source=...`) or a filter chip publishes a second canonical address
    and the two compete with each other.

    `page` is the one parameter worth keeping — page two of the archive is a
    genuinely different document and should point at itself — and everything
    else is dropped.
    """
    request = context.get("request")
    if request is None:
        return ""

    params = QueryDict(mutable=True)
    if "page" in request.GET:
        params["page"] = request.GET["page"]

    encoded = params.urlencode()
    path = f"{request.path}?{encoded}" if encoded else request.path
    return request.build_absolute_uri(path)


@register.simple_tag(takes_context=True)
def is_active(context, *url_names):
    """
    Return "true" when the current view matches any of `url_names`.

    Accepts either a bare name ("home") or a namespaced one ("services:list"),
    and also matches a whole namespace when given just ("services"), so a
    detail page still highlights its top-level nav item.
    """
    request = context.get("request")
    match = getattr(request, "resolver_match", None)
    if match is None:
        return ""

    current_full = match.view_name  # e.g. "services:detail"
    current_namespace = match.namespace  # e.g. "services"

    for name in url_names:
        if name == current_full or name == current_namespace:
            return "true"
    return ""


# Tags permitted in editor-authored Markdown. Anything else is stripped, so a
# compromised or careless admin account cannot inject script into a public page.
ALLOWED_TAGS = [
    "p", "br", "hr", "strong", "em", "b", "i", "u", "s",
    "h2", "h3", "h4", "h5", "h6",
    "ul", "ol", "li",
    "a", "img", "blockquote", "code", "pre",
    "table", "thead", "tbody", "tr", "th", "td",
    "figure", "figcaption", "span", "div",
]

ALLOWED_ATTRIBUTES = {
    "a": ["href", "title", "target", "rel"],
    "img": ["src", "alt", "title", "width", "height", "loading"],
    "th": ["colspan", "rowspan", "scope"],
    "td": ["colspan", "rowspan"],
    "span": ["class"],
    "div": ["class"],
}


@register.filter(name="markdown")
def render_markdown(value):
    """
    Render Markdown from the admin, then sanitise the result.

    Sanitising after rendering (rather than trusting the Markdown library) is
    the safe order: Markdown passes raw HTML through by default, so bleach has
    to be the last step.
    """
    if not value:
        return ""

    html = markdown_lib.markdown(
        value,
        extensions=["extra", "sane_lists", "nl2br"],
        output_format="html",
    )
    cleaned = bleach.clean(
        html,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRIBUTES,
        protocols=["http", "https", "mailto", "tel"],
        strip=True,
    )
    return mark_safe(cleaned)  # noqa: S308 - sanitised on the line above


@register.filter
def reading_time(value):
    """Rough minutes-to-read for an article body, floored at 1."""
    if not value:
        return 1
    return max(1, round(len(value.split()) / 200))


@register.simple_tag
def static_v(path):
    """
    A static URL with the file's modification time on the end.

    Headers alone were not enough to keep a browser off a stale asset. The dev
    server sends `Last-Modified` with no `Cache-Control` and no `ETag`, so a
    browser falls back to a heuristic freshness window and will reuse what it
    has *without asking* — the page renders, nothing errors, and an edit that
    is genuinely on disk simply does not appear. Correcting the headers only
    helps the *next* fetch; a copy already sitting in the cache under the old
    rules stays there until its heuristic window expires.

    Changing the URL sidesteps all of that. `site.css?v=1757...` is a different
    resource from `site.css?v=1756...`, so a stale copy can never be served for
    it no matter what any cache decided earlier.

    Falls back to the plain URL if the file cannot be found — a missing stamp
    is a cosmetic loss, and an asset that fails to render because its version
    could not be read would be a far worse trade.
    """
    from django.contrib.staticfiles import finders
    from django.templatetags.static import static as static_url

    url = static_url(path)
    # Production storage already fingerprints URLs. Avoid filesystem discovery
    # on every page render and preserve immutable caching.
    if not settings.DEBUG:
        return url
    try:
        located = finders.find(path)
        if not located:
            return url
        stamp = os.stat(located).st_mtime_ns
    except (OSError, ValueError, TypeError):
        return url
    return f"{url}{'&' if '?' in url else '?'}v={stamp}"
