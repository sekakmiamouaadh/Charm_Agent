# Charm Agent

Standalone home AI agent and clients. Open this folder as your development workspace; the marketing website is a separate project.

| Folder | Purpose |
|---|---|
| `backend/` | Django API, account access, reasoning, device control, scheduling, memory |
| `ios/` | SwiftUI iPhone app, widget, unit and UI tests |
| `web/` | Browser chat/voice client and its own templates/assets |
| `bridges/home-assistant/` | Canonical home-side bridge; the cloud cannot discover your home LAN directly |
| `requirements/` | Separate backend and experimental local voice dependencies |
| `tools/` | Test discovery, aggregate timing metrics, local Hindsight launcher |
| `deploy/` | Independent container stack and bridge/memory service examples |
| `docs/` | Current architecture, development, timing and deployment notes |
| `docs/history/` | Historical reports and old paths; reference only |

## Start locally

Python 3.13 and `uv` are recommended. From this folder:

```sh
make setup
cp .env.example backend/.env
.venv/bin/python backend/manage.py migrate --settings=config.settings.dev
.venv/bin/python backend/manage.py createsuperuser --settings=config.settings.dev
make run
```

Set `CHARM_OWNER_USERNAME` in `backend/.env` to that superuser name for owner access. Ordinary customer accounts require verified beta enrollment. Open `http://127.0.0.1:8100/account/login/`, then `/design-preview/charm/`. Port 8100 keeps this development server separate from the website. Provider keys and Hindsight configuration are optional for opening the UI, but required for real AI/semantic-memory calls. No real credentials or user data were copied here.

In separate terminals, run `make voice`, `make automation`, `make memory`, `make learning`, and `make email` as needed. Keep both memory workers running: ingestion/cache refresh and preference learning have separate queues. Run all concurrent workers on PostgreSQL; SQLite is only suitable for a single-process UI preview.

```sh
make check
CHARM_TEST_DATABASE_URL=postgresql://user:password@127.0.0.1:5432/charm_agent_test make test
```

`tools/test_backend.py` discovers both historical root-level and package tests. Tests use an isolated database and disable real provider keys. PostgreSQL is required for row-lock and multi-thread regressions. The local LiveKit experiment uses its own environment and `requirements/voice.txt`; it is separate from the native app's GPT Live path.

The local `.venv` is already installed in this delivered workspace. Configure `backend/.env` and a local account before starting real calls.

Windows: [PowerShell setup and development](docs/windows.md).

Read [architecture](docs/architecture.md), [development](docs/development.md), [timing changes](docs/timing.md), and [deployment](docs/deployment.md). Previous production code remains in the website checkout until an explicit deployment cutover; this workspace is the new development source, not a claim that production has moved.
