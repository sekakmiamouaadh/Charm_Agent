FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DJANGO_SETTINGS_MODULE=config.settings.prod
ARG CHARM_AGENT_REVISION=development
ENV CHARM_AGENT_REVISION=$CHARM_AGENT_REVISION
WORKDIR /app
COPY requirements/backend.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY backend /app/backend
COPY web /app/web
RUN useradd --system --uid 1001 charm && mkdir -p /app/backend/staticfiles /app/backend/private_uploads && chown -R charm /app
WORKDIR /app/backend
USER charm
RUN DJANGO_SECRET_KEY=build-only-placeholder-not-a-runtime-secret DJANGO_ALLOWED_HOSTS=build.invalid DJANGO_SECURE_SSL_REDIRECT=false python manage.py collectstatic --noinput
EXPOSE 8000
CMD ["gunicorn", "config.wsgi:application", "--bind", "0.0.0.0:8000", "--worker-class", "gthread", "--workers", "2", "--threads", "4", "--timeout", "60", "--access-logfile", "-", "--no-control-socket"]
