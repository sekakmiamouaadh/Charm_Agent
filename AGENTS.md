# Charm Agent development

This is the standalone home-agent workspace. The marketing website is a separate project.

- Backend: `backend/apps/charm/`. Identity/session contracts: `backend/apps/accounts/`.
- `backend/apps/core/` preserves existing account infrastructure and database migration history. Public website views and content apps are excluded.
- Native app: `ios/`. Web chat and voice client: `web/`. Home bridge: `bridges/home-assistant/`.
- Run all backend regressions with `python tools/test_backend.py`; use an isolated PostgreSQL URL in `CHARM_TEST_DATABASE_URL` for concurrency tests.
- Keep Python app labels, migration names, account ownership, receipt truthfulness, and existing mobile API routes compatible.
- AI decides intent. Do not introduce keyword routing, disable reasoning, treat memory as permission, or report queued actions as observed.
- Relative timers use server-owned request timestamps; timed durations start after a verified initial state.
- Never copy credentials, production databases, certificates, pairing files, or private user memories into this repository.
- Generated screenshots, test databases, and app archives go in ignored `artifacts/` or `/tmp`.
- Local refactors do not imply a production database cutover. Verify and document deployment separately.
