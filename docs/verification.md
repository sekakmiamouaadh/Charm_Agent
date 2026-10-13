# Extraction verification — 13 October 2026

This records the initial local extraction. Subsequent verified deployment is documented in `production-release.md`.

- **917 backend tests passed**, including PostgreSQL row locking/concurrency, account revocation, Matter/Home Assistant/mixed plans, memory, transcript corrections, provider accounting, truthful receipts and the new timer/coverage tests. Executed from this folder using its own `.venv` with isolated PostgreSQL, in 26.337 seconds. Scripted provider results test enforcement; they do not prove a live model always interprets a phrase correctly.
- **31 local voice/metrics tests passed** in 0.128 seconds using the separately installed LiveKit environment. Local voice imports now load this workspace's environment, not the website's. No live audio was sent.
- Standalone Django system checks passed; `makemigrations --check --dry-run` reported **No changes detected**. All preserved migrations applied to a fresh fixture PostgreSQL database. Both development static collection and production manifest/compression passed. A dangling bundled LiveKit source-map reference was removed; the JavaScript runtime code is unchanged.
- Headless Chromium checked health, login, public entry, authenticated English/Arabic workspace, the new API-prefix workspace voice-panel toggling, account-error focus and a 390-pixel mobile layout without horizontal overflow. Six pages returned 200 with **zero static-asset errors and zero JavaScript page errors**. Screenshot: ignored `artifacts/standalone-web.png`; structured results: `benchmarks/2026-10-13/standalone-browser.json`.
- Real scheduler fixture measurements are documented in `timing.md`; no provider latency estimate is presented as a fresh live measurement.
- iOS Swift/project resources remain the existing snapshot. No Xcode simulator build, physical-device installation, microphone capture, speaker routing or Apple signing validation was performed in this extraction.
- Docker is unavailable on this host. Compose inputs were structurally checked, including shared PostgreSQL, non-public worker ports and matching command options; the container image/stack is **not runtime-verified**.
- No production deployment/cutover occurred. No existing user database, memory bank, credentials, certificates or controller pairing was copied, changed or deleted. The live Oracle release continues independently.

The original website remains intact. Website-only header/marketing tests stay in its repository; standalone root-navigation tests now check the agent redirect instead. Historical root-level access-revocation tests are discovered by the new runner and their hand-built voice-run fixture was brought up to the current handler contract.

Final focused verification after the development-port change: **45 backend tests passed** and **31 local voice/metrics tests passed**. `uv pip check` reports all 38 installed backend packages compatible.

After extracting the small account-form script, the final **45 account/private-workspace tests passed** in 1.765 seconds; Chromium checks passed again against restarted final templates.

Deployment preparation: **917 backend tests passed again in 29.504 seconds** after portable Windows bridge loaders, SMTP production settings and health metadata were added. The 32 production migration files match source operations after normalizing CRLF/LF. A fresh server-side backup was created; deployment results are recorded separately.
