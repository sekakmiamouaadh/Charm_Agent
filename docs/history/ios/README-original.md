# Charm for iPhone (SwiftUI)

`CharmAgent.xcodeproj` is the native iPhone app. It uses SwiftUI, ActivityKit,
WidgetKit and WebRTC for GPT-Live voice. The earlier local LiveKit implementation
is retained in source but is not offered in the app.

Open `CharmAgent.xcodeproj` in Xcode, select the **CharmAgent** scheme, and run
it on an iPhone simulator. The project also builds for iOS 17 and later. For a
physical iPhone, choose your signing team in both the app and widget targets,
use a unique bundle ID if required by your team, and install from Xcode or a
signed distribution build. An unsigned `.app` build cannot be installed on a
physical iPhone.

The generated Xcode project is committed so XcodeGen is optional. To regenerate
it after changing `project.yml`, run `xcodegen generate` in this directory.
The LiveKit Swift SDK is pinned to 2.17.0. The direct WebRTC package is pinned
in `Packages/WebRTC/Package.swift` for GPT-Live 1 voice.

## Home Assistant

Open the menu, tap your account, then **Systems → Home Assistant → Connect**.
The entire Home Assistant row opens setup, including its official logo and the
space beside it. Search on your home Wi-Fi, or enter the server origin manually
(for example `http://homeassistant.local:8123`). In Home Assistant, open
**User profile → Security → Long-lived access tokens**, create a token and paste
it into Charm. The account needs permission to read device, entity and area
registries. The token stays in this iPhone's Keychain.

After pairing, the screen shows the server address, device/entity inventory,
connection status, retry and server/token change controls. A saved server is
shown as connected only after Home Assistant responds and Charm receives the
inventory. Failed syncs preserve pairing for retry. Replacing or disconnecting
a server must revoke the previous backend bridge before local credentials are
removed. Inventory search matches device entity names and rooms.

If setup reports **Mobile controller authentication required**, Charm's saved
phone registration does not match the current account session or installation.
This is separate from the Home Assistant access token. Version 0.2.35 (36)
securely re-registers the phone and retries setup once. If recovery fails, sign
out of Charm, sign in again, and reconnect Home Assistant. Bridge commands are
not replayed by this recovery.

The phone relays device commands while the app is open. For control when it is
closed, use the always-on home bridge in
[the Home Assistant bridge guide](docs/home-assistant.md). Control4 and KNX are marked Coming
soon; Matter opens the existing pairing page.

For reproducible simulator checks, run a loopback-only fixture on the Mac:

```sh
python3 -m venv /tmp/charm-ha-fixture
/tmp/charm-ha-fixture/bin/pip install -r scripts/home-assistant-simulator-requirements.txt
/tmp/charm-ha-fixture/bin/python scripts/home-assistant-simulator-fixtures.py
```

In another terminal, advertise the test server for Bonjour discovery:

```sh
dns-sd -R 'Charm Fixture Home' _home-assistant._tcp local 19085 \
  internal_url=http://127.0.0.1:19085 uuid=fixture-home
```

Then run the native unit/UI scheme with your simulator ID. Keep simulator
signing enabled so the app has the application identifier required by Keychain:

```sh
xcodebuild test -project CharmAgent.xcodeproj -scheme CharmAgent \
  -destination 'id=YOUR_SIMULATOR_ID' -parallel-testing-enabled NO \
  CODE_SIGNING_ALLOWED=YES CODE_SIGN_IDENTITY=-
```

Home Assistant UI tests use real app navigation and Keychain, plus local HTTP
and WebSocket fixtures on ports 19084/19085. The Home Assistant fixture signs in
through the app's account API and enforces the session cookie, installation ID
and controller credential. The tests cover whole-row taps,
light/dark/Arabic, bad addresses/tokens, mixed inventory, retry, reconfigure,
disconnect and command delivery. Debug-only fixture launch arguments are
compiled out of Release builds. Simulator checks cannot verify discovery of
the user's home LAN, iOS Local Network permission or physical device actions.

Version 0.2.34 (35) has [navigation results and screenshots](docs/home-assistant-qa.md)
for 22 native unit tests and 14 distinct UI tests, including all seven Home Assistant
UI scenarios. The report records the language-isolation correction and passing rerun.
Version 0.2.35 (36) adds [phone authentication recovery verification](docs/home-assistant-auth-qa.md).

The Home Assistant logomark comes unchanged from the
[official Home Assistant assets](https://github.com/home-assistant/assets/tree/master/logo).

Version 0.2.37 (38) fixes Home Assistant connection URLs containing UUID letters.
The backend also accepts uppercase IDs from existing installations, so saved
connections can sync without being recreated.

Version 0.2.38 (39) separates command polling from inventory refresh, returns exact-target
Home Assistant state observations, and streams ordered state changes for cross-system
automations. Registry refreshes and command readbacks cannot consume automation events.
See the [0.2.38 simulator QA report](docs/home-assistant-feedback-qa.md).

## Voice

Version 0.2.41 (42) keeps **GPT Live direct WebRTC audio** as the default.
GPT Live streams microphone input and its natural voice directly; DeepSeek handles
reasoning and account tools through the server-side monitor. Replies return to the
live conversation without a separate speech-synthesis request. Ordinary calls start
by listening without a client-generated introduction. Settings identifies the
current provider as **GPT Live**; ElevenLabs remains a disabled future option.

Microphone capture starts after both the provider session and the server reasoning
observer are ready. The audio session uses voice processing and prefers the built-in
speaker when iOS selects the receiver, while preserving a selected Bluetooth or
wired route. GPT Live handles conversational interruption. An iOS audio interruption
or media-services reset ends the call, stops capture and offers a fresh connection;
sign-out also closes the transport. Speaker routing and acoustic echo cancellation
still require verification on a physical iPhone.

The app does not record audio. The server stores finalized, redacted voice transcripts
and conversation/command history for the signed-in account. Each new call and reasoned
turn receives bounded private memory context, including saved human preferences and
recent history. Hindsight supplies semantic historical matches in the background;
a durable worker indexes saved conversations, command receipts, plans and outcomes
and retries outages. Explicit memory searches may reuse a recent exact-query result
for the same account, with its recall timestamp; confirmed newer indexing invalidates
that cache. A cold semantic match may become available on a subsequent turn, and
history tools remain available for specific older conversations. Historical requests
and assistant statements cannot authorize a new command or prove current device state.
Schedules and state-change rules can combine Matter and Home Assistant.

The controlled-TTS transport introduced in 0.2.39 remains available for backward
compatibility with clients that explicitly request it. It is not the default voice
path in this release. The [0.2.40 QA notes](QA-0.2.40.md) separate verified regressions
from remaining provider and physical-device limitations.

The previous local
LiveKit implementation remains in source for future work, without an app
selection or separate login.

## Debug mode and command feedback

Open **Settings → Debug mode** to enable diagnostics and refresh recent events.
Capture is scoped to the signed-in account and expires after seven days. The feed
includes request durations, reasoning/tool stages, command delivery and receipts,
automation outcomes, memory indexing/recall status, and phone voice/audio states.
It excludes passwords, tokens, raw recordings, transcripts, device payloads and
private reasoning. At most 5,000 events are retained for up to seven days. Phone
uploads run in the background with bounded buffering and retries; signing out or
turning debug off clears pending phone events. An incompatible debug endpoint or
repeated upload failure stops phone capture until settings are refreshed or the
feature is re-enabled. Backend capture remains governed by the account setting.

The reasoner receives a bounded account-owned home snapshot without foreground
network discovery. Direct commands can finish from reviewed execution receipts
without an extra generated response. Voice fragments settle into the current
request before paid reasoning begins; mutations retain current-turn checks. Instructions
request silent execution and brief factual results instead of progress filler.

Home Assistant reports service acceptance before optional state readback, then
upgrades the receipt with matching fresh feedback. Lost command polls can recover
unstarted commands without repeating an already-started service call. Recurring
automations remain armed after a temporary bridge outage; missed actions are not
replayed. Cross-system rules currently execute Matter and Home Assistant actions.
See the [0.2.41 validation notes](QA-0.2.41.md) for measured results and limits.

App code is grouped into `CharmAgent/Core/` and `CharmAgent/Features/`.
`Shared/VoiceActivityShared.swift` is compiled into both the app and widget
targets, so their Live Activity data types stay identical.

The app signs in to `charmtechnology.net` with the site's email/password
account. Sign-up requires email verification before Home Agent access. A
verified login registers one iPhone device session. Its one-use refresh secret
and short-lived Django cookie are stored in the device-only iOS Keychain. The
app rotates the refresh secret when renewing the access session; the server
revokes the device on token reuse, password change, or sign-out. The access
session lasts one hour, while the device session has a 30-day inactivity and
90-day absolute limit. The backend migration and mobile-session routes must be
deployed before this behavior is available. An older server still permits the
previous 14-day Django session during a staged app rollout.

After sign-in, the voice screen opens in a ready state; microphone
capture starts only when **Start voice** is tapped. The secondary chat button
transitions to text chat within the same Home screen. The large voice button
shrinks into a compact Voice control as the message field appears beside it;
tapping Voice restores the voice stage. Chat replies reveal progressively as
DeepSeek text arrives, with a catch-up animation if the network delivers a burst.
While a reply is in progress, Send becomes Stop; stopping cancels the network
stream and keeps the text already received. Sending a message dismisses the
keyboard and scrolls it into view without adding a blank screen below the
conversation; the answer follows as it grows. Swipe from the left edge
to reveal the chat drawer, which follows the gesture before snapping open or
closed. Control4 and KNX remain unconnected. The Matter Devices page now has
a development-only own-fabric pairing path for a Wi-Fi light, with QR/manual
setup-code entry and on/off and brightness controls. The Systems page has been
checked in the simulator. A physical iPhone pairing attempt reached device
attestation and returned Matter error 32. Version 0.2.25 added the production
PAA trust roots required by Apple's controller setup. Version 0.2.26 adds
server-mediated light commands and state reports while the app is active.
Version 0.2.27 refreshes light state regularly without blocking the command
bridge; pairing and voice control still need a physical-device retest. See
`../systems-and-protocols/matter/README.md` for the signing and production
pairing requirements.

The next unreleased source revision discovers Matter endpoints, reads a
product label for automatic naming, and shows a separate switch for each
gang of a multi-endpoint device such as SONOFF M5. Unsupported endpoint types
are listed without pretending to control them. This revision has passed a
Swift syntax parse but has not been built or tested on the physical device.

The Control4 and KNX marks in `Assets.xcassets` were copied from this site's
existing `../website/Frontend/static/img/logo/` and `../website/Frontend/static/img/partners/`
assets. The iOS app presents them solely to identify the future systems; it
does not claim that a connection or certification exists.

The light and dark Matter lock-ups come from the Connectivity Standards
Alliance's [official brand asset library](https://csa-iot.org/logo-and-brand-assets-library/)
(`Day_PNG` and `Night_PNG`). They identify the planned Matter integration; the
app does not claim Matter certification or verified device support.

For simulator design checks, Debug builds accept `--charm-preview-home`,
`--charm-preview-thread`, `--charm-preview-empty-chat`, `--charm-preview-network-stream`,
`--charm-preview-chat-scroll`,
`--charm-preview-history`, `--charm-preview-settings`,
`--charm-preview-systems`, and
`--charm-preview-dark` and `--charm-preview-voice-transition` launch arguments. The drawer can be inspected with
`--charm-preview-drawer-partial` or `--charm-preview-drawer-open`. Preview
data is compiled out of Release builds.

The active voice Live Activity shows session status and offers Chat, Mute/Unmute,
and End controls. The Home Screen widget offers Start voice, then Chat,
Mute/Unmute, and End during an active session. The circular and rectangular
Lock Screen widgets offer Start voice while idle; the rectangular widget offers
Mute/Unmute and End during a call. Starting capture opens the app in the
foreground before using the microphone.

The simulator validates layout and compile-time compatibility, but it cannot
establish that microphone capture, background audio, Live Activity controls,
and signing work on a physical iPhone. Those flows need a signed device test.

Version 0.2.42 (43) fixes captions fragmented by concurrent GPT Live output. The backend also fixes the corresponding request cancellation and unfinished human memory records. See [incident verification and remaining limits](QA-0.2.42.md).
