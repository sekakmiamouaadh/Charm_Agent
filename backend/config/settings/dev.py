from .base import *
DEBUG = True
EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
PUBLIC_SITE_URL = env("DJANGO_PUBLIC_SITE_URL", "http://127.0.0.1:8100").rstrip("/")

STORAGES = {"default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},"staticfiles":{"BACKEND":"django.contrib.staticfiles.storage.StaticFilesStorage"}}

# Local PostgreSQL commonly runs without TLS; production keeps require.
if DATABASE_URL:
    DATABASES["default"]["OPTIONS"]["sslmode"] = env("DJANGO_DB_SSLMODE", "prefer")
