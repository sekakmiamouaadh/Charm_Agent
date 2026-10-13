# Home Assistant simulator verification — 0.2.34 (35)

Verified on 12 October 2026 with Xcode 27.0 (27A266a), iOS 27.0,
and an iPhone 17 Pro simulator on the rented Apple silicon Mac.
The screenshots below are actual XCUITest attachments. All servers, accounts,
tokens and devices in these checks are local fixtures.

## Results

All 22 native unit tests passed, including 16 Home Assistant tests.
All 14 distinct UI tests have passing results after correcting language setup.
The initial full run passed all seven Home Assistant UI scenarios, both auth
checks and the chat-scroll check. Three older sidebar/streaming tests expected
English labels after the Arabic check had persisted Arabic in UserDefaults.
They now select English explicitly. A subsequent run passed all six selected
tests: chat scroll, the light/dark/Arabic Home Assistant route, both sidebar
tests, and both streaming tests. Product code was unchanged between those runs.

| Home Assistant UI scenario | Result |
| --- | --- |
| Menu → account → Systems → Home Assistant; official logo and taps on logo/empty space/chevron in light, dark and Arabic | Passed |
| Bonjour advertisement discovered and selected; manual setup remains available | Passed |
| Invalid URL and rejected token produce visible errors without backend setup | Passed |
| Two physical devices and three mixed-domain entities imported; disabled and unregistered entities retained; filter by name/room | Passed |
| Saved server restored through real Keychain after app relaunch, changed, disconnected and absent on next launch | Passed |
| Backend setup and inventory-sync failures can recover; sync retry reuses the saved connection | Passed |
| One queued light command produces one targeted REST call and ordered started/accepted receipts | Passed |
| Matter Devices/Add device route remains reachable; Control4/KNX labelled Coming soon | Passed |

The command test verifies API acceptance, not physical completion. The fixture
reports memory indexing pending; this UI run does not prove a Hindsight retain.
Unit coverage also checks offline reconnect, failed revocation, replacement
recovery and cancellation when the signed-in account changes.

## Screenshots

| Screen | Light | Dark | Arabic |
| --- | --- | --- | --- |
| Systems | [View](qa/systems-light.png) | [View](qa/systems-dark.png) | [View](qa/systems-arabic.png) |
| Server setup | [View](qa/setup-light.png) | [View](qa/setup-dark.png) | [View](qa/setup-arabic.png) |

[Discovered server](qa/discovery.png) · [Connected server](qa/connected.png) ·
[Mixed inventory](qa/inventory.png) · [Matter route](qa/matter.png)

Visual review found no clipped or overlapping content in these screenshots.
Arabic strings are translated; the screens retain the app's current left-to-right
navigation layout.

## Reproduction and limits

Follow the fixture, Bonjour and signed simulator test commands in
[the app README](../README.md#home-assistant). Simulator signing must stay
enabled for real Keychain access; disabling signing caused OSStatus -34018
during an earlier diagnostic run. No insecure credential-storage fallback was added.

The Mac cannot reach the user's home LAN. A physical iPhone on the home network
must still verify Local Network permission, the real server/token permissions,
and actual light/non-light actions. App-closed control requires the separately
installed [always-on bridge](home-assistant.md#always-on-bridge-at-home).
The release IPA is unsigned and requires iPhone signing before installation.

Retained Mac evidence: `~/Charm/home-assistant-ui-tests-v3.xcresult`,
`~/Charm/home-assistant-ui-tests-v4.xcresult`, and their matching `.log` files.
The first bundle records the original language-related failures; the second
records the passing rerun. Stalled diagnostic collectors were stopped after
each run's tests ended so Xcode could finalize the bundles.
