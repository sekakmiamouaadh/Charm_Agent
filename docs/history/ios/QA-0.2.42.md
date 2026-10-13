# Charm 0.2.42 (43) incident verification — 12 October 2026

The production incident included complete spoken commands being split into separate human requests when GPT Live output arrived between input words. This cancelled in-progress reasoning and stored fragmented human history. Backend commit `a51e93d4acd9` groups the independent input stream and defers human memory finalization until settlement or a real new turn. Consumed corrections and admitted-write replay protections remain enforced. The native app applies the same independent input grouping to captions.

Backend commit `0597f2733136` gives the bounded asynchronous Hindsight refresh twenty seconds while foreground recall remains at five seconds. This lets slower semantic reads populate later-turn context without blocking commands. Recent human records and saved preferences remain available immediately.

## Automated verification

- All 815 Charm backend tests passed, including the new production-shaped interleaved transcript regression, command admission, interruptions, duplicate prevention, memory isolation, cache invalidation, Home Assistant, Matter and cross-system automation tests.
- All 95 shared account, core, partner, enquiry and blog tests passed.
- Full native unit and UI baseline: 86 passed, zero failed or skipped.
- Version 0.2.42 full native run: 87 passed (71 unit, 16 UI), zero failed or skipped, Xcode exit 0 and finalized result bundle Passed. This includes every suite and the new concurrent-caption regression. Xcode stalled in its optional simulator diagnostic collector after the tests; stopping only that collector allowed normal result finalization without rerunning or skipping tests.
- Simulator UI coverage includes sign-in, chat scrolling/streaming/stop, profile navigation, Home Assistant discovery, credentials, authentication repair, inventory, reconnect, reconfigure, disconnect, command receipts and English/Arabic diagnostics.

## Live provider checks

Two actual GPT Live WebRTC calls used DeepSeek, an isolated ordinary test account and a mock Home Assistant bridge with no home URL or real device credentials. The account learned an evidenced preference to select the available matching light.

- Light ON, anaphoric OFF and a Home Assistant action scheduled five seconds later each produced the exact expected command and a matching reported state. No command targeted the unavailable light. Each utterance was one human request, and a spoken result arrived after backend completion.
- The fixed phrase “blue apple” was persisted and recalled in a fresh call. Background ingestion completed. Both synthetic accounts were disabled and their Hindsight banks removed after work drained; billing, transcripts and diagnostics were retained.
- Direct semantic checks on newly populated test banks exceeded a ten-second QA deadline. A separate read-only check of the existing account bank returned five relevant matches in 3.462 seconds. The new background timeout has regression coverage; this does not establish that every provider call finishes within twenty seconds.

## Remaining limits

The strict test requiring *all* speech to wait for backend completion still fails: GPT Live can say “Okay”, “Sure” or a similar acknowledgment early. Prompt instructions do not enforce an audio playback gate. The verified command checks passed; the whole live voice QA is not marked green because this stricter speech check and the new-bank semantic deadline failed.

Observation-anchored “on for five seconds, then off” is currently implemented only for Matter. Home Assistant future schedules and cross-system state/time automations are supported; an observation-anchored temporary Home Assistant action is not implemented by this release.

Simulator tests and synthetic browser audio cannot prove physical iPhone microphone/speaker behavior, the actual home LAN, background iOS execution or physical device completion. A service acceptance alone is not a matched-state receipt. The unsigned archive needs Apple signing before installation; the native Codemagic workflow is `charm-native-ios-unsigned`.
