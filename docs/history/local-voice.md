# Local LiveKit voice trial

Commands below run from the repository root. The worker uses its own Python
environment with dependencies from `charm-agent-ai/requirements-voice.txt`.

The local trial at `http://127.0.0.1:8000/design-preview/charm/voice/local/` uses a **self-hosted LiveKit server on this computer**. LiveKit carries WebRTC audio; Speaches runs Whisper STT and Piper English/Arabic TTS locally. The worker sends completed speech turns through a signed, loopback-only Django stream to the same DeepSeek agent loop used by text chat. DeepSeek V4.1 Flash (`deepseek-flash`) reasons over the account-scoped device, automation, history, plan, memory, and information tools there. The iPhone Debug app can join from the same LAN; speech, memory, and the worker remain on loopback. DeepSeek remains an external API.

The server's bounded information tools cover time, arithmetic, English/Arabic Wikipedia reference search, and live web search using `TAVILY_API_KEY` or `BRAVE_SEARCH_API_KEY` when configured **server-side** in the private `website/backend/.env`. LiveKit dispatch metadata carries only the account and room identity; the local worker derives a short-lived HMAC credential from the shared LiveKit server secret, and the Django bridge checks that credential against an expiring server-side room allowlist. The iPhone receives no worker credential. The worker has no direct DeepSeek key or local device-control code, and the bridge records provider token use against the signed account. Starting another user turn invalidates older server work across Django workers before a later tool action can run. Device control still depends on the paired iPhone reporting a real Matter observation; an accepted command is not proof the light changed. This local trial does not yet archive exact voice dialogue or duration in the account history. The existing website GPT-Live voice route remains available.

The development machine has the required tools installed under `~/.local/share/charm-agent-tools/` and the LiveKit binary in `~/.local/bin/`. The website's ignored `backend/.env` has the matching LiveKit key, secret, and local service URLs. The separate LiveKit key file is `~/.local/share/charm-agent-tools/livekit.keys`. Keep both files private. Speaches' `model_aliases.json` maps `tts-1` to the local English Piper model and `tts-1-hd` to the Arabic model; these aliases make the LiveKit plugin request WAV audio.

After a reboot, run these in separate terminals from the repository root:

```bash
$HOME/.local/bin/livekit-server --dev --bind 127.0.0.1 --bind 192.168.10.148 --node-ip 192.168.10.148 --key-file "$HOME/.local/share/charm-agent-tools/livekit.keys"
```

```bash
cd "$HOME/.local/share/charm-agent-tools/speaches"
PATH="$HOME/.local/share/charm-agent-tools/bin:$PATH" LOG_LEVEL=info ENABLE_UI=false STT_MODEL_TTL=-1 TTS_MODEL_TTL=-1 WHISPER__INFERENCE_DEVICE=cuda WHISPER__COMPUTE_TYPE=float16 .venv/bin/uvicorn --factory --host 127.0.0.1 --port 8001 speaches.main:create_app
```

```bash
$HOME/.local/share/charm-agent-tools/voice-venv/bin/python charm-agent-ai/scripts/start-local-hindsight.py
```

```bash
$HOME/.local/share/charm-agent-tools/voice-venv/bin/python charm-agent-ai/apps/charm/voice_worker.py start
```

```bash
website/.venv-linux/bin/python website/backend/manage.py runserver --settings=config.settings.preview 127.0.0.1:8000
```

For an iPhone on the same Wi-Fi, keep the loopback Django server and start a
second one bound to this computer's LAN address:

```bash
DJANGO_PREVIEW_HOSTS=192.168.10.148 website/.venv-linux/bin/python website/backend/manage.py runserver --noreload --settings=config.settings.preview 192.168.10.148:8000
```

Set `LIVEKIT_CLIENT_URL=ws://192.168.10.148:7880` in the private
`website/backend/.env`; leave `LIVEKIT_URL=ws://127.0.0.1:7880` for the local
worker. If DHCP changes the computer's address, update both settings, the
LiveKit bind and node IP, and the iOS Debug API origin. These are development
HTTP/WebSocket endpoints; do not publish them on the internet.

Sign in at `http://127.0.0.1:8000/account/login/`, then open the trial page. The local preview owner credentials are in `~/.local/share/charm-agent-tools/local-owner-login.txt` (mode `0600`). The trial route is available only in `DEBUG` mode to the configured owner when `CHARM_LOCAL_VOICE_ENABLED=true`.
