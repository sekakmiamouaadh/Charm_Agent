# Home Assistant integration

Charm discovers Home Assistant on the iPhone's local network and imports physical
**devices**, **entities**, areas, and advertised service definitions. Discovery uses
`_home-assistant._tcp.local.`; a manual HTTP(S) origin is also supported. Device and
entity registry reads include disabled entities and devices without entities;
`get_states` also supplies active entities that have no registry entry. There is no
hardcoded list of supported device domains. Sensors remain readable; controls depend
on services and features Home Assistant actually implements.

The cloud backend never probes a LAN address and never receives the Home Assistant
access token. The phone stores that token in its account-specific, device-only
Keychain. While Charm is foregrounded, it imports the inventory and relays commands.
For control while the app is closed or the phone is away, run the outbound bridge
below on an always-on computer at home. It needs access to Home Assistant and outbound
HTTPS to Charm. No inbound port forwarding is needed.

## App setup

1. Deploy the Django changes and apply migrations through `charm.0019`. Build the updated iOS
   app. This source change does not deploy either component automatically.
2. Sign in to Charm. Open **Settings → Systems & Protocols → Home Assistant**.
3. Allow iOS Local Network access, search, and select the advertised server. If
   multicast discovery is blocked across VLANs, enter the Home Assistant origin
   manually, for example `http://homeassistant.local:8123` or an HTTPS origin.
   Paths, query strings, credentials embedded in URLs and redirects are rejected.
   Use the actual HTTPS hostname when Home Assistant has TLS enabled.
4. In Home Assistant's profile/security settings, create a long-lived access token.
   Enter it in the app's secure token field. Do not put it in chat or source control.
   Its account must have permission to read the device/entity/area registries and
   call the desired services. Registry read failure aborts the whole import.
5. Tap **Connect and import devices**. The screen shows physical devices and their
   entities. Ask Charm to list Home Assistant devices, inspect their states or
   perform a supported action. Existing Matter controls continue to use their own
   tools and controller.

A connection belongs to one Charm account and one paired mobile installation. An
existing enabled connection cannot silently be rebound by another installation.
The setup screen currently manages one saved Home Assistant connection per phone;
the backend can store up to ten per account. Disconnect first to change servers.
Manual connections use a stable address-derived instance key; discovering that same
server later under its Bonjour UUID is a different connection identity, so disconnect
before switching setup methods.

## Always-on bridge at home

Use a Raspberry Pi, Linux home server, or another always-on host with Python 3.11+.
This is a standalone outbound process, not a Home Assistant add-on. It may run beside
Home Assistant Container. Home Assistant OS users need a separate host/container
runtime; do not assume arbitrary packages can be installed into HA OS.

In the app, choose **Generate bridge key** and copy the connection ID and key into
a private configuration file on the home computer. Generating another key revokes
the old key. This key can only sync/claim/report this connection's commands; it
cannot read chats, operate another connection, or authorize new AI actions.
The Home Assistant token stays on the home computer, separate from this cloud key.

From a checkout copied to the home computer:

```sh
mkdir -p "$HOME/.local/share/charm-home-assistant" "$HOME/.config/charm"
chmod 700 "$HOME/.config/charm"
python3 -m venv "$HOME/.local/share/charm-home-assistant/venv"
"$HOME/.local/share/charm-home-assistant/venv/bin/pip" install -r charm-agent-ai/deploy/home-assistant/requirements.txt
cp charm-agent-ai/scripts/home-assistant-bridge.py "$HOME/.local/share/charm-home-assistant/"
(umask 077; touch "$HOME/.config/charm/home-assistant.json")
chmod 600 "$HOME/.config/charm/home-assistant.json"
```

Use a local editor to fill the private file with these fields, replacing placeholders:

```json
{
  "charm_url": "https://charmtechnology.net",
  "connection_id": "UUID-FROM-THE-APP",
  "bridge_token": "KEY-FROM-THE-APP",
  "home_assistant_url": "http://homeassistant.local:8123",
  "home_assistant_token": "HOME-ASSISTANT-LONG-LIVED-TOKEN"
}
```

Run once to validate inventory and command polling (this can execute an already
queued, user-requested command):

```sh
"$HOME/.local/share/charm-home-assistant/venv/bin/python" \
  "$HOME/.local/share/charm-home-assistant/home-assistant-bridge.py" \
  --config "$HOME/.config/charm/home-assistant.json" --once
```

Then install the user service:

```sh
mkdir -p "$HOME/.config/systemd/user"
cp charm-agent-ai/deploy/home-assistant/charm-home-assistant.service "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now charm-home-assistant.service
journalctl --user -u charm-home-assistant.service -n 30
```

For the user service to survive logout/reboot without an interactive login, the host
administrator must enable lingering for that user (`loginctl enable-linger USER`).
The process retries network connections, but never automatically retries a device
service call with an unknown outcome. The phone and always-on bridge may run together;
the cloud atomically grants each command to one poller and allows only one start.

## Agent tools and evidence

- `list_home_assistant_devices`: all physical registry devices, including empty ones.
- `list_home_assistant_entities`: paginated entity inventory; filter by domain/name.
- `get_home_assistant_entity`: current bridge report, freshness and selected attributes.
- `list_home_assistant_services`: paginated service names, then a specific field schema.
- `control_home_assistant_entity`: one targeted, advertised service with validated fields.
- `get_home_assistant_command`: durable receipt for that command.

Every AI mutation passes the existing independent intent review and account-access
checks. Targets are owned database UUIDs, not arbitrary URLs or model-invented entity
IDs. Service data cannot override the target with entity/device/area/floor/label IDs.
Service domains must match the selected entity. Home Assistant remains responsible
for per-entity feature validation. Administrative and other untargeted services are
not exposed through this device control tool. Schedules and state-change rules can combine Matter controls, Home Assistant
services, and notifications. Either connected system can trigger the other. Trigger
entity IDs come from `list_available_states`; HA action UUIDs come from its entity
tools or capability metadata. The observation-anchored `execute_timed_action`
duration plan remains Matter-only. Direct Control4/KNX and camera streaming are not implemented.

The bridge refreshes registry metadata independently of its 750 ms command-poll
cycle. It subscribes to `state_changed`, obtains an initial baseline and refreshes
`get_states` every 15 seconds on that same WebSocket. One ordered uploader preserves
transitions across baseline refreshes; reconnects establish a no-fire baseline.
Batches carry stable retry IDs and monotonic observation ages. Lost state batches
cannot be replayed as new events. Inventory refresh cannot overwrite command results.

After a single successful service POST, the bridge reads the exact target state with
a two-second timeout. The control tool waits briefly for the returned receipt.
`observed` means the fresh Home Assistant report matched the supported requested
state and attributes. It is a software-state report, not proof of physical completion.
`accepted` without a matching report remains unverified. Read failure never repeats
the service call. A transport failure after starting produces `uncertain`; a missing
receipt expires. Neither automatically replays the action.

Cross-system watches require this updated bridge or native app; old snapshot-only
clients can still sync inventory and relay commands, but cannot provide the ordered
live transition stream. Phone-hosted monitoring runs while Charm is foregrounded;
use the always-on home bridge for continuous monitoring while the phone is away.

Disconnect revokes bridge authentication and cancels queued/unstarted commands.
A service already in flight may still complete. Signing out stops the phone bridge;
the independently configured always-on bridge stays paired until disconnected or its
key is rotated. Account access revocation also blocks bridge requests.

## Database and memory

Migration 0015 adds connection, physical-device, entity and command tables. All queries
and tools scope records to the owning account. Each complete validated snapshot updates
existing identities and marks missing records absent. An invalid/partial snapshot does
not remove prior inventory. The current import bounds are 10,000 devices, 20,000 entities
per server and 2 MB per upload; larger homes receive an explicit error, not a silently
truncated inventory. Only selected capability/state attributes are imported; camera URLs,
location history, access tokens and unrelated attributes are excluded.

Hindsight receives account-scoped identity inventory and separately labeled command,
conversation, and automation records through a durable background outbox. Historical
assistant statements never prove actions or device state. Failed indexing retries
without blocking the bridge. A separate learning worker extracts evidenced preferences
and corrections from human conversation into a local account profile; chat, voice,
and independent action review receive that profile without waiting for Hindsight.
Newer corrections supersede old values, and retractions keep a tombstone so old
history cannot restore them. Credentials and unrestricted attributes are excluded.
The app's Hindsight service and coding-agent Hindsight plugin use separate configuration.

## Validation and remaining live checks

Automated Django tests exercise ownership, mixed registries, disabled/removed entities,
stale state, credential rotation, intent review, atomic command claiming, receipt
semantics and memory failure. A local WebSocket/HTTP Home Assistant simulator exercises
the standalone bridge from registry reads through a targeted REST service call and
verifies a repeated start cannot execute twice. Native tests cover URL validation and
registry normalization; they are included in the Xcode project and CI scheme.

Version 0.2.38 (39) passed 51 native simulator tests on the rented Apple-silicon
Mac (41 unit and 10 UI), plus a final 24-test timing regression run. UI coverage
includes English/Arabic and light/dark appearance, Home Assistant connection,
ordered live state, unchanged-state freshness, reconnect, and the voice-provider
settings page. See the native [QA report](../../ios-app/docs/home-assistant-feedback-qa.md).
Simulator fixtures do not verify the home LAN, iOS Local Network permission, actual
HA registry permissions or physical device movement. Those checks require the
updated app or always-on bridge connected at home.

References: [instance discovery](https://developers.home-assistant.io/docs/api/instance_discovery/),
[WebSocket API](https://developers.home-assistant.io/docs/api/websocket/),
[REST API](https://developers.home-assistant.io/docs/api/rest/).
