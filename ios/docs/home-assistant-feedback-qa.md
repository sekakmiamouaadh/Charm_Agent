# Home Assistant feedback and voice settings QA — 0.2.38 (39)

Verified on 12 October 2026 using Xcode 27.0 on the rented Apple-silicon Mac,
an iPhone 17 Pro simulator running iOS 27, and the account-authenticated local
HTTP/WebSocket fixture. No real Home Assistant access token or physical device
was used by these simulator tests.

## Results

- Full final run: **51 passed, 0 failed, 0 skipped** — 41 native unit tests,
  8 Home Assistant UI tests and 2 sidebar/profile UI tests.
- After the final shared batch-age reference correction: **24 passed, 0 failed,
  0 skipped** — 23 Home Assistant unit tests and the live-state/freshness/reconnect
  UI scenario. These are overlapping regression tests, not 24 additional scenarios.
- Visual inspection of exported simulator screenshots confirmed readable English
  and Arabic layouts in light/dark appearance, the official Home Assistant logo,
  working system navigation and inventory, and the voice-provider settings page.

The bridge tests exercise a single service call followed by an exact-target state
read, accepted-only fallback when the read fails, ordered state transitions,
retry-stable batches, monotonic observation age, and reconnect baselines.
The UI test waits over 30 seconds to verify an unchanged device stays fresh through
periodic state baselines, then checks reconnect and subsequent state updates.

The voice-provider page shows GPT Live selected and explains that DeepSeek reasons
on every completed turn. ElevenLabs + DeepSeek is visibly disabled and labeled
Coming later; this release does not implement or pretend to select that transport.

The full run emitted eight generic SwiftUI `Invalid frame dimension` runtime
warnings. All tests passed and the inspected screens showed no clipping or broken
layout. These warnings are not evidence of a failed Home Assistant command.

## Evidence and limits

The Mac retains `native-tests.xcresult` under
`~/Charm/ha-feedback-final-0.2.38/` and `~/Charm/ha-feedback-age-0.2.38/`.
The corresponding JSON summaries and exported screenshot manifest are retained
in the local QA artifact directory `/tmp/charm-ha-feedback-qa/`.

These tests do not prove physical device completion, home-network discovery or
Local Network permission on a real iPhone. Software receipts distinguish accepted
commands from matching Home Assistant state reports. Continuous monitoring while
the phone is closed requires the always-on bridge at home. Cross-system state
rules need this new app or updated bridge; old snapshot-only clients cannot supply
ordered transition events.
