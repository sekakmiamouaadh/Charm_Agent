"""
Shared model foundations for the whole site.

Every content app builds on the abstract bases defined here, so translation
and timestamp behaviour stays identical across services, projects, blog posts
and partners.
"""

from django.db import models
from django.utils.translation import get_language
from django.utils.translation import gettext_lazy as _


class TimeStampedModel(models.Model):
    """Adds automatic created/updated bookkeeping."""

    created_at = models.DateTimeField(_("created"), auto_now_add=True)
    updated_at = models.DateTimeField(_("updated"), auto_now=True)

    class Meta:
        abstract = True


class TranslatableMixin(models.Model):
    """
    Gives a model paired English/Arabic fields with a clean accessor.

    Editor-entered content cannot use Django's gettext catalogues, because those
    only cover strings that exist in the source code. Instead each translatable
    field is stored as an explicit pair — `title_en` and `title_ar` — and the
    model lists the base names in `TRANSLATED_FIELDS`:

        class Service(TranslatableMixin):
            TRANSLATED_FIELDS = ("title", "summary")
            title_en = models.CharField(max_length=140)
            title_ar = models.CharField(max_length=140, blank=True)
            ...

    A read-only `title` property is then generated automatically, returning the
    Arabic value when Arabic is the active language and a translation actually
    exists, and the English value otherwise. Templates stay simple and language
    agnostic — `{{ service.title }}` — and a half-translated site degrades to
    English rather than showing blanks.

    Chosen over a third-party translation package deliberately: it is a few
    lines of obvious code with no dependency to keep current across Django
    upgrades, and the paired fields sit naturally in the admin.
    """

    #: Base names of translatable fields. Each needs `<name>_en` and `<name>_ar`.
    TRANSLATED_FIELDS = ()

    class Meta:
        abstract = True

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        for base_name in cls.TRANSLATED_FIELDS:
            # Never shadow a real concrete field of the same name.
            if base_name in cls.__dict__:
                continue
            setattr(cls, base_name, _translated_property(base_name))

    def translated(self, base_name):
        """Return `base_name` in the active language, falling back to English."""
        english = getattr(self, f"{base_name}_en", "") or ""
        language = get_language() or "en"
        if language.split("-")[0] == "ar":
            arabic = getattr(self, f"{base_name}_ar", "") or ""
            if arabic.strip():
                return arabic
        return english


def _translated_property(base_name):
    def getter(self):
        return self.translated(base_name)

    getter.__name__ = base_name
    getter.__doc__ = f"`{base_name}_ar` when Arabic is active, else `{base_name}_en`."
    return property(getter)


class PublishedQuerySet(models.QuerySet):
    def published(self):
        return self.filter(is_published=True)


class PublishableModel(TimeStampedModel):
    """Content that editors can stage before it becomes publicly visible."""

    is_published = models.BooleanField(
        _("published"),
        default=False,
        help_text=_("Unpublished items are visible in the admin only."),
    )
    display_order = models.PositiveIntegerField(
        _("display order"),
        default=100,
        help_text=_("Lower numbers appear first."),
    )

    objects = PublishedQuerySet.as_manager()

    class Meta:
        abstract = True


class SiteSettings(TranslatableMixin, TimeStampedModel):
    """
    Single-row model holding the contact and identity details that appear in
    the header, footer, contact page and structured data.

    Kept in the database rather than in settings so the details can be corrected
    from the admin without a redeploy — a phone number should never require a
    developer.

    Every default below is a deliberately obvious placeholder. See
    `deploy/GO-LIVE-CHECKLIST.md` for the full list to replace before launch.
    """

    TRANSLATED_FIELDS = ("tagline", "address", "service_areas", "about_short")

    company_name = models.CharField(_("company name"), max_length=120, default="Charm Technology")

    tagline_en = models.CharField(
        _("tagline (English)"), max_length=200, default="PLACEHOLDER — company tagline"
    )
    tagline_ar = models.CharField(_("tagline (Arabic)"), max_length=200, blank=True)

    about_short_en = models.TextField(
        _("short about (English)"), default="PLACEHOLDER — two-sentence company summary."
    )
    about_short_ar = models.TextField(_("short about (Arabic)"), blank=True)

    # --- Contact -----------------------------------------------------------
    phone = models.CharField(_("phone"), max_length=40, default="PLACEHOLDER-PHONE")
    whatsapp = models.CharField(
        _("WhatsApp number"),
        max_length=40,
        blank=True,
        help_text=_("International format without spaces, e.g. 971500000000."),
    )
    email = models.EmailField(_("email"), default="hello@charmtechnology.net")
    sales_email = models.EmailField(_("sales email"), default="sales@charmtechnology.net")

    address_en = models.TextField(_("address (English)"), default="PLACEHOLDER — street address")
    address_ar = models.TextField(_("address (Arabic)"), blank=True)

    service_areas_en = models.CharField(
        _("service areas (English)"),
        max_length=300,
        default="PLACEHOLDER — cities served",
        help_text=_("Comma separated."),
    )
    service_areas_ar = models.CharField(_("service areas (Arabic)"), max_length=300, blank=True)

    opening_hours = models.CharField(
        _("opening hours"), max_length=200, default="PLACEHOLDER — Sun-Thu 09:00-18:00"
    )
    founded_year = models.PositiveIntegerField(_("founded year"), default=2015)
    map_embed_url = models.URLField(
        _("map embed URL"),
        blank=True,
        help_text=_("Google Maps 'Embed a map' src URL for the contact page."),
    )

    # --- Structured data ---------------------------------------------------
    # Search engines cannot read "Sun-Thu 09:00-18:00": it needs a day list and
    # two times. These three fields exist only for the machine-readable
    # opening hours in the LocalBusiness block, so the human-readable line above
    # can stay however the owner likes to write it. Leave any of them blank and
    # the opening hours are simply left out of the structured data.

    latitude = models.DecimalField(
        _("latitude"),
        max_digits=9,
        decimal_places=6,
        null=True,
        blank=True,
        help_text=_("Optional. Map-pin latitude for local search, e.g. 25.204849."),
    )
    longitude = models.DecimalField(
        _("longitude"),
        max_digits=10,
        decimal_places=6,
        null=True,
        blank=True,
        help_text=_("Optional. Map-pin longitude, e.g. 55.270782."),
    )
    price_range = models.CharField(
        _("price range"),
        max_length=12,
        blank=True,
        help_text=_(
            "Optional. A band rather than a number, e.g. $$$. Leave blank to omit."
        ),
    )
    opening_days = models.CharField(
        _("opening days"),
        max_length=60,
        blank=True,
        help_text=_(
            "Comma separated two-letter codes: Su, Mo, Tu, We, Th, Fr, Sa. "
            "Used for search engines only — the line above is what visitors read."
        ),
    )
    opens_at = models.TimeField(_("opens at"), null=True, blank=True)
    closes_at = models.TimeField(_("closes at"), null=True, blank=True)

    # --- Social ------------------------------------------------------------
    instagram_url = models.URLField(_("Instagram"), blank=True)
    facebook_url = models.URLField(_("Facebook"), blank=True)
    linkedin_url = models.URLField(_("LinkedIn"), blank=True)
    youtube_url = models.URLField(_("YouTube"), blank=True)
    tiktok_url = models.URLField(_("TikTok"), blank=True)

    # --- SEO ---------------------------------------------------------------
    default_meta_description = models.CharField(
        _("default meta description"),
        max_length=300,
        default=(
            "Charm Technology designs and installs Control4 smart home automation, "
            "structured networking, CCTV security and multi-room audio."
        ),
    )

    class Meta:
        verbose_name = _("site settings")
        verbose_name_plural = _("site settings")

    #: Day codes accepted in `opening_days`. Matched case-insensitively; the
    #: schema.org spelling is applied when the value is emitted.
    DAY_CODES = ("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")

    def __str__(self):
        return self.company_name

    def save(self, *args, **kwargs):
        # Enforce the singleton: there is only ever row 1.
        self.pk = 1
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):  # pragma: no cover - guarded in admin too
        raise RuntimeError("Site settings cannot be deleted.")

    @classmethod
    def load(cls):
        """Return the settings row, creating it with defaults on first access."""
        instance, _created = cls.objects.get_or_create(pk=1)
        return instance

    @property
    def service_area_list(self):
        return [area.strip() for area in self.service_areas.split(",") if area.strip()]

    @property
    def whatsapp_url(self):
        if not self.whatsapp:
            return ""
        digits = "".join(character for character in self.whatsapp if character.isdigit())
        return f"https://wa.me/{digits}"

    @property
    def social_links(self):
        """Non-empty social links as (label, url) pairs, in display order."""
        candidates = (
            ("Instagram", self.instagram_url),
            ("Facebook", self.facebook_url),
            ("LinkedIn", self.linkedin_url),
            ("YouTube", self.youtube_url),
            ("TikTok", self.tiktok_url),
        )
        return [(label, url) for label, url in candidates if url]

    # -- Structured data helpers -------------------------------------------

    @property
    def has_geo(self):
        """Both coordinates present — a lone latitude is not a location."""
        return self.latitude is not None and self.longitude is not None

    @property
    def opening_hours_specification(self):
        """
        The opening hours as a schema.org `OpeningHoursSpecification`, or None.

        Returns None rather than an empty shell whenever any of the three
        structured fields is missing, so the template can drop the block
        entirely instead of publishing `"opens": ""` to a crawler.
        """
        if not (self.opening_days and self.opens_at and self.closes_at):
            return None

        wanted = {code.lower(): code for code in self.DAY_CODES}
        days = []
        for raw in self.opening_days.split(","):
            code = wanted.get(raw.strip().lower())
            # Unknown codes are dropped rather than passed through: a typo
            # should shrink the day list, never produce an invalid URL.
            if code and code not in days:
                days.append(code)

        if not days:
            return None

        return {
            "@type": "OpeningHoursSpecification",
            "dayOfWeek": [f"https://schema.org/{day}" for day in days],
            "opens": self.opens_at.strftime("%H:%M"),
            "closes": self.closes_at.strftime("%H:%M"),
        }


# ---------------------------------------------------------------------------
# Homepage photographs
# ---------------------------------------------------------------------------


class HomePhoto(TranslatableMixin, TimeStampedModel):
    """
    A photograph with a fixed place on the homepage, below the hero.

    The hero's pictures belong to each service (`ServiceSlide`). These belong to
    the page itself: one on each step of "How we work", and one beside the
    closing call to action. Without them those sections were text on dark
    cards, and read as unfinished under the hero.

    Rows rather than files in the repository, for the same reason as the
    slides: they ship seeded with stock photographs, and the owner replaces
    them with real installation work from the admin. Each place holds one
    photograph, so `slot` is unique, and a place with no row renders without a
    picture rather than with an empty frame.
    """

    TRANSLATED_FIELDS = ("caption",)

    CONSULTATION = "consultation"
    INSTALLATION = "installation"
    AFTERCARE = "aftercare"
    CONTACT = "contact"

    #: In the order the places appear down the page, which the admin keeps.
    SLOT_CHOICES = (
        (CONSULTATION, _("How we work — Consultation")),
        (INSTALLATION, _("How we work — Design and installation")),
        (AFTERCARE, _("How we work — Aftercare")),
        (CONTACT, _("Closing call to action")),
    )

    slot = models.CharField(
        _("place on the homepage"), max_length=20, choices=SLOT_CHOICES, unique=True
    )
    image = models.ImageField(
        _("image"),
        upload_to="home/",
        help_text=_("Landscape, at least 1200px wide. Cropped to fill its frame."),
    )
    caption_en = models.CharField(
        _("caption (English)"),
        max_length=160,
        help_text=_(
            "One short line naming what the photograph shows. It is shown on the "
            "picture and used as its alt text, so describe the picture."
        ),
    )
    caption_ar = models.CharField(_("caption (Arabic)"), max_length=160, blank=True)

    class Meta:
        verbose_name = _("homepage photograph")
        verbose_name_plural = _("homepage photographs")

    def __str__(self):
        return str(self.get_slot_display())


# ---------------------------------------------------------------------------
# Renamed slugs
# ---------------------------------------------------------------------------


class SlugRedirect(TimeStampedModel):
    """
    A slug an editor has changed, remembered so the old address still works.

    Every slug field on the site carries the same warning — "changing it breaks
    existing links" — and until now nothing acted on it. A renamed service, or
    a project whose address was tidied up after it was shared, became a 404 for
    anyone holding the old link, including the search engines that had already
    indexed it.

    A row is written automatically by `SlugRedirectMixin.save()` whenever a
    slug changes, and served by the custom 404 handler in `apps/core/views.py`,
    which turns a matched old address into a 301. The redirect is a *permanent*
    one on purpose: the move really is permanent, and telling a crawler that
    lets it transfer what it knew about the old page to the new one.

    `url_name` is stored rather than the path because paths are language
    dependent — the Arabic copy of the same page lives under `/ar/…` — and the
    handler can rebuild the new address in whichever language was asked for.
    """

    url_name = models.CharField(_("route"), max_length=60)
    old_slug = models.SlugField(_("old slug"), max_length=180)
    new_slug = models.SlugField(_("new slug"), max_length=180)

    class Meta:
        verbose_name = _("renamed page")
        verbose_name_plural = _("renamed pages")
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(
                fields=["url_name", "old_slug"], name="core_slugredirect_unique_route_slug"
            ),
        ]

    def __str__(self):
        return f"{self.old_slug} → {self.new_slug} ({self.url_name})"

    @classmethod
    def record(cls, instance, previous_slug):
        """
        Remember that `instance` moved from `previous_slug`.

        The same old slug is updated rather than duplicated, and any *older*
        record that used to point at the slug being replaced is repointed at
        the new one. Without that second step a slug moved a → b → c would
        leave `a → b` behind, and an old link would take two hops to arrive —
        working, but telling a crawler the page moved to `b` when the real
        answer is `c`. Chains of redirects are also how a site ends up with a
        link that looks broken to anything that does not follow 301s.
        """
        url_name = getattr(instance, "REDIRECT_URL_NAME", "")
        if not url_name or not previous_slug:
            return None

        previous_slug = str(previous_slug)[:180]
        current_slug = str(instance.slug)[:180]

        record, _created = cls.objects.update_or_create(
            url_name=url_name,
            old_slug=previous_slug,
            defaults={"new_slug": current_slug},
        )

        (
            cls.objects.filter(url_name=url_name, new_slug=previous_slug)
            .exclude(pk=record.pk)
            .update(new_slug=current_slug)
        )

        return record


class SlugRedirectMixin(models.Model):
    """
    Writes a `SlugRedirect` whenever the instance's slug changes.

    The previous value has to be read before the write, which costs one extra
    query per save on these models. That is the price of the redirect, and
    these are editor-driven content models — saved a handful of times a day by
    a person, not in a loop — so it is a fair trade for never 404-ing a live
    link again.

    `_base_manager` is used rather than `objects`: the default managers on
    these models filter to published rows, and the old slug of an unpublished
    page still needs remembering — it may have been public two minutes ago.
    """

    #: Set on the concrete model, e.g. "services:detail". Without it the mixin
    #: does nothing, which is the right default for a model with no public URL.
    REDIRECT_URL_NAME = ""

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        previous_slug = None
        if self.pk is not None:
            previous_slug = (
                type(self)
                ._base_manager.filter(pk=self.pk)
                .values_list("slug", flat=True)
                .first()
            )

        super().save(*args, **kwargs)

        if previous_slug and previous_slug != self.slug:
            SlugRedirect.record(self, previous_slug)

        return None


class RateLimitCounter(models.Model):
    key = models.CharField(max_length=64, primary_key=True)
    count = models.PositiveIntegerField(default=0)
    expires_at = models.DateTimeField(db_index=True)


class OutgoingEmail(models.Model):
    """Durable mail outbox. Workers lease jobs; successful payloads are erased."""
    subject = models.CharField(max_length=998)
    body = models.TextField()
    from_email = models.EmailField()
    recipients = models.JSONField(default=list)
    reply_to = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    next_attempt = models.DateTimeField(db_index=True)
    attempts = models.PositiveIntegerField(default=0)
    sent_at = models.DateTimeField(null=True, blank=True)
    failed = models.BooleanField(default=False)
    lease = models.UUIDField(null=True, blank=True)
    last_error = models.CharField(max_length=100, blank=True)

    class Meta:
        ordering = ('created_at',)
