# Deployment and extraction boundary

The independent agent now runs alongside the existing Oracle website. See `production-release.md` for the verified rollout and `deploy/oracle/` for the shared-database profile. The fresh-stack instructions below are for a new isolated environment, not the existing live database.

For a NEW isolated stack, configure `backend/.env` with a strong Django secret, allowed host, CSRF origin, HTTPS `DJANGO_PUBLIC_SITE_URL` and provider/memory settings. Set `CHARM_DB_PASSWORD` in your shell to a long URL-safe random password (letters/digits recommended, since Compose uses it in a PostgreSQL URL).

```sh
docker compose -f deploy/compose.yaml build
docker compose -f deploy/compose.yaml up -d db
docker compose -f deploy/compose.yaml run --rm api python manage.py migrate
docker compose -f deploy/compose.yaml run --rm api python manage.py createsuperuser
docker compose -f deploy/compose.yaml up -d
```

The API binds loopback port 8000. Put it behind a trusted HTTPS reverse proxy that replaces forwarded headers. Workers share PostgreSQL and private uploads; only the API publishes a port. Health: `/health/`. Keep automation, voice, ingestion, learning and email workers running. SQLite is not a supported multi-container database.

Production migration requires a tested backup/restore of the existing database and private uploads, a comparison of migration history and account ownership, staging endpoint checks with the installed iOS build, a maintenance/cutover plan and rollback to the previous release. Retaining old app labels avoids destructive schema renames, but does not by itself validate a live data migration. Never run migrations against the live database just because local tests pass.

`deploy/oracle-hindsight/` is an optional separate Hindsight service example. Its private network address and credentials must be provided at runtime. The local Hindsight launcher does not install models or copy the website's environment.
