# Home Assistant home bridge

Run this bridge on an always-on computer inside the home LAN. It reads Home Assistant over HTTP/WebSocket and maintains an outbound HTTPS connection to Charm. The cloud backend cannot discover a private home network directly.

```sh
python3 -m venv .venv-bridge
.venv-bridge/bin/pip install -r requirements.txt
.venv-bridge/bin/python home-assistant-bridge.py --config /private/path/home-assistant.json
```

Pair through the app to obtain the account-owned connection ID and bridge token. The private JSON file requires `charm_url` (HTTPS origin only), `connection_id`, `bridge_token`, `home_assistant_url` (your local HA origin), and `home_assistant_token`. Keep it outside Git with mode 600. Enter tokens on your device, never in chat or source code. The Home Assistant token must have the access needed for the chosen inventory and service calls.

`--once` syncs/polls once for setup checks. Normal operation must stay running; otherwise Charm reports an unavailable bridge. `deploy/home-assistant/` contains a user-service example. Commands distinguish accepted requests from verified state observations; uncertain service calls are not retried automatically. Tools/legacy iOS aliases point to this one implementation.
