# Architecture and code map

The phone sends audio to the selected voice provider. The backend owns account authority, model reasoning, memory and tool execution. Production enables `CHARM_AGENT_AUTONOMOUS_TOOLS`: the reasoning model chooses registered tools and writes its response from receipts; the legacy independent mutation-review mode remains available when disabled. A queued or accepted command is never reported as a verified device change.

| Area | Primary modules under `backend/apps/charm/` |
|---|---|
| Reasoning and tool loop | `deepseek.py`, `intent.py`, `house_context.py`, `account_preferences.py` |
| GPT Live voice supervision | `live.py`, `live_monitor.py`, `voice_output.py`, `voice_speech.py` |
| Durable memory and learning | `agent_memory.py`, `account_preferences.py`, `recent_history.py` |
| Matter devices and acknowledgments | `home_tools.py`, `device_execution.py`, `timed_actions.py` |
| Home Assistant inventory/commands | `home_assistant.py`, `home_assistant_views.py`, `home_skills.py` |
| Cross-system plans and alerts | `automations.py`, `automation_views.py` |
| Account diagnostics and usage | `diagnostics.py`, `quota.py`, `voice_quota.py` |
| HTTP API contracts | `urls.py`, `views.py` |

Module names and Django app labels remain stable deliberately: changing import names and migration history during extraction risks installed clients and existing databases. `apps/accounts` owns sessions, enrollment and paired-controller credentials. `apps/core` retains rate limiting, email infrastructure and the historical shared migration schema, including some dormant website models. Public website views, content apps and frontend templates are not installed.

The web client has its own `web/templates/base.html` and static tree. No source dependency points back to the website. Home Assistant bridge portable loader aliases under `tools/` and `ios/home-assistant-bridge/` resolve inside this repository to the canonical `bridges/home-assistant/` implementation.

The existing `/design-preview/charm/` URLs are retained for installed iOS versions; `/api/v1/agent/` exposes the same API under a clearer standalone prefix. Authentication and account isolation apply to both. Do not change the iOS base URL during a refactor without testing refresh, pairing and active voice sessions.

Memory is layered: local transcripts/actions/preferences are durable; Hindsight indexes redacted account events and refreshes cached semantic context in the background. Slow semantic refresh must not block voice commands. Memory resolves preferences but never supplies permission to execute an old request. Reasoning remains enabled for planning and review. The new saved-plan response path removes only redundant final prose generation when review explicitly confirms the entire request is covered.

Learned home skills persist in the account database. Tools save/retrieve/use/disable bounded advertised HA procedures. Each use binds its recipe version, state guard, one-shot command and result. HA feedback automatically records verified outcomes once; accepted commands alone never count as successful procedures. Skills are knowledge, not authorization. See [learned home skills](learned-home-skills.md).
