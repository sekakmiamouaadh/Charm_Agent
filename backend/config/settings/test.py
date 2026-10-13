"""Isolated tests never inherit a live database or provider credentials."""
from urllib.parse import urlparse, unquote
from .dev import *
url = os.environ.get("CHARM_TEST_DATABASE_URL", "")
if url:
    parsed = urlparse(url)
    if parsed.scheme not in {"postgres", "postgresql"}:
        raise ValueError("CHARM_TEST_DATABASE_URL must be PostgreSQL")
    DATABASES = {"default":{"ENGINE":"django.db.backends.postgresql", "NAME":parsed.path.lstrip("/"), "USER":unquote(parsed.username or ""), "PASSWORD":unquote(parsed.password or ""), "HOST":parsed.hostname or "127.0.0.1", "PORT":str(parsed.port or "5432"), "CONN_MAX_AGE":0}}
else:
    DATABASES = {"default":{"ENGINE":"django.db.backends.sqlite3", "NAME":":memory:"}}
HINDSIGHT_URL = DEEPSEEK_API_KEY = DEEPSEEK_API_KEY_FILE = OPENAI_API_KEY = OPENAI_API_KEY_FILE = ""
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
ALLOWED_HOSTS = ["testserver", "localhost", "127.0.0.1"]
CHARM_UPLOAD_ROOT = Path(os.environ.get("CHARM_TEST_UPLOAD_ROOT", "/tmp/charm-agent-test-uploads"))
