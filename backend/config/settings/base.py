"""
Base settings shared by every environment.

Configuration is read from environment variables (12-factor) so the same image
runs unchanged on a laptop, App Runner, Lightsail or ECS. Only `dev.py` and
`prod.py` differ, and they differ as little as possible.
"""

from pathlib import Path
import os

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent.parent
PROJECT_ROOT = BASE_DIR.parent
FRONTEND_DIR = PROJECT_ROOT / "web"

load_dotenv(BASE_DIR / ".env")


def env(name, default=None):
    """Read an environment variable, treating an empty string as unset."""
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def env_bool(name, default=False):
    value = env(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def env_list(name, default=None):
    value = env(name)
    if value is None:
        return list(default or [])
    return [item.strip() for item in value.split(",") if item.strip()]


# ---------------------------------------------------------------------------
# Core
# ---------------------------------------------------------------------------

SECRET_KEY = env("DJANGO_SECRET_KEY", "insecure-dev-key-override-in-production")
DEBUG = env_bool("DJANGO_DEBUG", False)
ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS", ["localhost", "127.0.0.1"])
CSRF_TRUSTED_ORIGINS = env_list("DJANGO_CSRF_TRUSTED_ORIGINS", [])

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.sitemaps",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
    # Charm Technology
    "apps.core",
    "apps.accounts",
    "apps.charm",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "apps.charm.uploads.CharmUploadLimitMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "apps.accounts.admin_security.AdminLoginThrottleMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [FRONTEND_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "apps.core.context_processors.site_context",
            ],
        },
    },
]

# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
# Postgres in production, SQLite locally. Set DATABASE_URL to switch.

DATABASE_URL = env("DATABASE_URL")

if DATABASE_URL:
    from urllib.parse import urlparse, unquote

    parsed = urlparse(DATABASE_URL)
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": parsed.path.lstrip("/"),
            "USER": unquote(parsed.username or ""),
            "PASSWORD": unquote(parsed.password or ""),
            "HOST": parsed.hostname or "",
            "PORT": str(parsed.port or ""),
            "CONN_MAX_AGE": int(env("DJANGO_CONN_MAX_AGE", "60")),
            "OPTIONS": {"sslmode": env("DJANGO_DB_SSLMODE", "require")},
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }

# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

#: Customer accounts, in `apps.accounts`. They exist for Charm, the AI agent in
#: private beta, and sign people up by email. The admin keeps its own log-in
#: page at /admin/, so staff are unaffected.
LOGIN_URL = "accounts:login"
LOGIN_REDIRECT_URL = "core:home"
LOGOUT_REDIRECT_URL = "core:home"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# ---------------------------------------------------------------------------
# Internationalisation — English (LTR) and Arabic (RTL)
# ---------------------------------------------------------------------------

LANGUAGE_CODE = "en"
TIME_ZONE = env("DJANGO_TIME_ZONE", "UTC")
USE_I18N = True
USE_TZ = True

LANGUAGES = [
    ("en", "English"),
    ("ar", "العربية"),
]

LOCALE_PATHS = [BASE_DIR / "locale"]

# ---------------------------------------------------------------------------
# Static and media
# ---------------------------------------------------------------------------
# Static files are served by WhiteNoise straight from the app container and
# cached at the CDN edge. Media (admin uploads) goes to S3 in production so it
# survives container replacement.

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [FRONTEND_DIR / "static"]
STATICFILES_FINDERS = [
    "django.contrib.staticfiles.finders.FileSystemFinder",
    "django.contrib.staticfiles.finders.AppDirectoriesFinder",
]

MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"

# Customer plans are private; never mount this directory under MEDIA_URL.
CHARM_UPLOAD_ROOT = Path(env("CHARM_UPLOAD_ROOT", str(BASE_DIR / "private_uploads")))
DEEPSEEK_API_KEY = env("DEEPSEEK_API_KEY", "")
DEEPSEEK_API_KEY_FILE = env("DEEPSEEK_API_KEY_FILE", "")
DEEPSEEK_MODEL = env("DEEPSEEK_MODEL", "deepseek-flash")
HINDSIGHT_URL = env("HINDSIGHT_URL", "")
HINDSIGHT_API_KEY = env("HINDSIGHT_API_KEY", "")
CHARM_LOCAL_VOICE_ENABLED = env("CHARM_LOCAL_VOICE_ENABLED", "false").lower() == "true"
CHARM_AGENT_AUTONOMOUS_TOOLS = env_bool("CHARM_AGENT_AUTONOMOUS_TOOLS", False)
CHARM_LIVE_DELEGATION_MODE = env("CHARM_LIVE_DELEGATION_MODE", "client")
LIVEKIT_URL = env("LIVEKIT_URL", "")
# The worker may use loopback while phones on the local network need a LAN URL.
LIVEKIT_CLIENT_URL = env("LIVEKIT_CLIENT_URL", LIVEKIT_URL)
LIVEKIT_API_KEY = env("LIVEKIT_API_KEY", "")
LIVEKIT_API_SECRET = env("LIVEKIT_API_SECRET", "")
CHARM_USER_MONTHLY_TOKEN_CAP = int(env("CHARM_USER_MONTHLY_TOKEN_CAP", "100000"))
CHARM_GUEST_MONTHLY_TOKEN_CAP = int(env("CHARM_GUEST_MONTHLY_TOKEN_CAP", "20000"))
CHARM_OWNER_USERNAME = env("CHARM_OWNER_USERNAME", "mouaadh")
# GPT-Live is available to the owner and verified customer accounts.
OPENAI_API_KEY = env("OPENAI_API_KEY", "")
OPENAI_API_KEY_FILE = env("OPENAI_API_KEY_FILE", "")
CHARM_SPEECH_MODEL = env("CHARM_SPEECH_MODEL", "gpt-4o-mini-tts-2025-12-15")
CHARM_SPEECH_VOICE = env("CHARM_SPEECH_VOICE", "marin")
# Daily voice allowance uses a fixed local calendar, independent of page locale.
CHARM_VOICE_DAILY_SECONDS = max(15, int(env("CHARM_VOICE_DAILY_SECONDS", "900")))
CHARM_VOICE_GLOBAL_MONTHLY_SECONDS = max(15, int(env("CHARM_VOICE_GLOBAL_MONTHLY_SECONDS", "18000")))
CHARM_VOICE_TIME_ZONE = env("CHARM_VOICE_TIME_ZONE", "Asia/Dubai")

STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

# ---------------------------------------------------------------------------
# Email
# ---------------------------------------------------------------------------

DEFAULT_FROM_EMAIL = env("DJANGO_DEFAULT_FROM_EMAIL", "noreply@charmtechnology.net")
SERVER_EMAIL = DEFAULT_FROM_EMAIL
ENQUIRY_NOTIFICATION_EMAILS = env_list(
    "ENQUIRY_NOTIFICATION_EMAILS", ["sales@charmtechnology.net"]
)
ENQUIRY_CURRENCY = env("ENQUIRY_CURRENCY", "AED")

# ---------------------------------------------------------------------------
# Account email delivery alerts (legacy environment names preserved)
# ---------------------------------------------------------------------------
# The durable outbox preserves account messages during mail outages.
# Notify operators when delivery retries are exhausted, including when a worker
# dies during its final attempt. See `apps/core/delivery_alerts.py`.

# A Slack/Teams/Zapier-style webhook. This is the channel that matters: it does
# not travel through the mail server that may be the thing that broke.
ENQUIRY_ALERT_WEBHOOK = env("ENQUIRY_ALERT_WEBHOOK", "")


def _admins():
    """
    `DJANGO_ADMINS` as Django's `ADMINS` list.

    Accepts `ops@example.com` or `Ops ops@example.com`, comma separated, so
    neither a name nor the colon is compulsory.
    """
    admins = []
    for entry in env_list("DJANGO_ADMINS"):
        name, separator, address = entry.rpartition(":")
        if separator and "@" in address:
            admins.append((name.strip(), address.strip()))
        elif "@" in entry:
            admins.append(("", entry.strip()))
    return admins


ADMINS = _admins()

if env("DJANGO_CACHE_BACKEND", "locmem").lower() == "database":
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.db.DatabaseCache",
            "LOCATION": env("DJANGO_CACHE_TABLE", "charm_cache"),
        }
    }
else:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "charm-technology",
        }
    }

# ---------------------------------------------------------------------------
# Logging — plain stdout, which is what every AWS runtime collects.
# ---------------------------------------------------------------------------

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "standard": {"format": "%(asctime)s %(levelname)s %(name)s: %(message)s"},
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "standard"},
    },
    "root": {"handlers": ["console"], "level": env("DJANGO_LOG_LEVEL", "INFO")},
    "loggers": {
        "django.request": {"handlers": ["console"], "level": "ERROR", "propagate": False},
    },
}

# Only list proxy networks that you control; direct requests ignore forwarded IPs.
TRUSTED_PROXY_CIDRS = env_list("DJANGO_TRUSTED_PROXY_CIDRS", [])
PUBLIC_SITE_URL = env("DJANGO_PUBLIC_SITE_URL", "http://127.0.0.1:8100").rstrip("/")
PASSWORD_RESET_TIMEOUT = 3600
