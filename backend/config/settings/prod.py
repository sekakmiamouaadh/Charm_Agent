from django.core.exceptions import ImproperlyConfigured
from .base import *
DEBUG = False
if len(SECRET_KEY) < 32 or SECRET_KEY == "insecure-dev-key-override-in-production":
    raise ImproperlyConfigured("Set a strong DJANGO_SECRET_KEY for production")
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = True
SECURE_SSL_REDIRECT = env_bool("DJANGO_SECURE_SSL_REDIRECT", True)
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_HSTS_SECONDS = int(env("DJANGO_HSTS_SECONDS", "31536000"))
STATICFILES_STORAGE = "whitenoise.storage.CompressedManifestStaticFilesStorage"
STORAGES = {"default":{"BACKEND":"django.core.files.storage.FileSystemStorage"}, "staticfiles":{"BACKEND":STATICFILES_STORAGE}}
