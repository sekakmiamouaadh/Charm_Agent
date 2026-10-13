# Develop on Windows

Install Git for Windows, Python 3.13 and optionally VS Code. Clone the private repository after signing into GitHub, then open its folder. PowerShell commands do not require activating a script or changing execution policy:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements\backend.txt
Copy-Item .env.example backend\.env
.\.venv\Scripts\python.exe backend\manage.py migrate --settings=config.settings.dev
.\.venv\Scripts\python.exe backend\manage.py createsuperuser --settings=config.settings.dev
.\.venv\Scripts\python.exe backend\manage.py runserver 127.0.0.1:8100 --settings=config.settings.dev
```

Set `CHARM_OWNER_USERNAME` in `backend/.env` to the local superuser name. Open `http://127.0.0.1:8100/account/login/`. Configure your own development provider keys and Hindsight endpoint in that private file. Do not download or point development at the production database. Real production account memories remain on the server.

SQLite supports a single-process UI preview. Install local PostgreSQL, or use Docker Desktop's Linux engine for simultaneous web/voice/automation/memory workers and concurrency tests. With a disposable local database:

```powershell
$env:CHARM_TEST_DATABASE_URL = 'postgresql://user:password@127.0.0.1:5432/charm_agent_test'
.\.venv\Scripts\python.exe tools\test_backend.py
```

To run workers, open separate PowerShell terminals and use the same Python with `backend\manage.py monitor_voice_sessions`, `run_automations --poll-interval 0.1`, `run_account_memory`, and `run_account_memory --learning-only`, adding `--settings=config.settings.dev` to each command. Account email delivery uses `process_email_queue`.

The bridge entry points are ordinary Python loader files, so Windows clones do not require administrator permission, developer mode or Git symlink support. They execute the one canonical bridge in `bridges/home-assistant/`. Nested requirement files reference its dependency file.

You can edit Swift/iOS code on Windows. Xcode, simulator tests, signing and iPhone builds require the rented Mac or a macOS CI runner. The existing iOS project remains in `ios/CharmAgent.xcodeproj`; backend development does not require Xcode. Experimental local LiveKit/STT/TTS has its own optional environment and models; it is not needed for the native GPT Live integration.

## Continue safely

Pull `main` before editing, keep credentials and generated output ignored, run relevant tests, then commit/push a feature branch. Deployments require the server's private environment and are documented separately; pushing source does not automatically deploy production.
