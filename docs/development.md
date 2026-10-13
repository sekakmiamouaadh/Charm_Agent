# Development

Use a fresh local database. Do not connect this extracted workspace to production for migrations or tests.

- Backend configuration: `backend/.env`; see `.env.example`. `make setup` creates a private `.venv` without website packages.
- Migrations: `python backend/manage.py migrate --settings=config.settings.dev`.
- Backend checks: `make check`; tests: `CHARM_TEST_DATABASE_URL=... make test`.
- Web: templates and assets live in `web/`; no frontend build is required for the checked-in CSS/JS.
- Native app: open `ios/CharmAgent.xcodeproj` on a Mac; select the `CharmAgent` scheme. See `ios/README.md`.
- Bridge: install `bridges/home-assistant/requirements.txt` in a separate environment. Pair through the app and keep tokens on the home machine. See the bridge's `--help` and `deploy/home-assistant/` service example.
- Metrics: `python tools/agent-metrics.py < application.log`. Reports contain aggregate numeric spans, not transcripts or private reasoning.
- Experimental local voice: install `requirements/voice.txt` in `.venv-voice`; run `python -m unittest discover -s tests/voice`. The Hindsight server has its own installation and model requirements.

Historical website integration tests are kept in the website repository. In this workspace, root navigation tests assert the standalone agent redirect. Account access, CSRF, private app metadata, actual asset loading, ownership, command receipts and migration contracts remain covered.

Generated screenshots, benchmark runs and app builds belong in ignored `artifacts/`. Secrets, controller pairing files, certificates, databases and personal memories must never enter Git. The independent repository starts without a remote; choose a dedicated backend/agent repository before publishing. The existing native-only repository must not be overwritten with an unrelated backend history.
