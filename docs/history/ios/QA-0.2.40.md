# Charm iOS 0.2.40 (41) — QA status

Source validated on 12 October 2026. Native version 0.2.40 (41).
Release archive identity, checksum and timing are recorded separately in
`gpt-live-release.json` alongside the unsigned IPA.

## Changes

- Restore GPT Live's direct duplex WebRTC voice and output captions as the default
  on iOS and the web. DeepSeek still handles completed-turn reasoning and account
  tools. Normal calls no longer wait for a separate synthesized-audio download.
  The controlled-TTS protocol remains supported for clients that request it.
- Configure audio through WebRTC's shared audio session, prefer the built-in speaker
  when the receiver is selected, preserve Bluetooth/wired routes, and balance audio
  activation and deactivation. An iOS interruption or media-services reset ends the
  call with a reconnect message; sign-out stops capture and closes the transport.
- Keep microphone capture disabled until the provider session and reasoning observer
  are ready. Ordinary startup adds no greeting instruction. Backend instructions
  request quiet waiting and one useful answer instead of routine progress speech.
- Review two to four independent, exact-target direct controls in one bounded model
  request. Each action retains its own decision bound to the account, original
  dialogue, normalized arguments and inventory snapshot. Execution remains serial
  with current authority checks, write latches and the persistent deduplication
  ledger. Named targets, repeated targets, mixed tools and scheduled actions retain
  the existing review path.
- Reuse successful Hindsight recall only for the same account and exact redacted
  query for up to 120 seconds, with explicit historical provenance and timestamp.
  Newly confirmed indexing invalidates the result and admits background hydration
  refresh without foreground network work. Long memory results remain valid JSON.
- Remove the Home Assistant keyboard-toolbar host that produced invalid-frame warnings on iOS 27. A focused navigation-bar Done button dismisses the keyboard; the final targeted UI run has zero runtime warnings.
- Reconcile Home Assistant command feedback with fresh matching state reports and
  retain bounded receipt waiting. Missing watched Home Assistant attributes become
  unavailable rather than leaving old automation values falsely fresh. Acceptance,
  reported state and physical completion remain distinct claims.

## Verified

| Scope | Result | Evidence and limit |
| --- | --- | --- |
| Charm backend app | 760 passed, 0 skipped | Final PostgreSQL run in `/tmp/charm-final-backend-tests.log`. |
| Reasoning, mutation safety and memory regressions | 159 passed, 0 skipped | PostgreSQL run in `/tmp/charm-reasoning-latency-pg-tests.log`; includes batch decisions, quota accounting, stale-turn/account rejection, reconnect deduplication, cache isolation and confirmed-index invalidation. This overlaps the Charm app suite. |
| Home Assistant and cross-system regressions | 152 passed, 0 skipped | PostgreSQL run in `/tmp/charm-ha-final-pg-tests.log`; this overlaps the Charm app suite. |
| Website apps outside Charm | 156 passed, 0 skipped | Separate PostgreSQL run in `/tmp/charm-website-audit-pg-tests.log`: accounts 62, core 59, enquiries 19, blog 9 and partners 7; 14.497 seconds. |
| Native app | 59 distinct unit and 15 UI cases passed | Full 58-unit/15-UI run, then 24 Home Assistant units (one new), then 2 final toolbar UI regressions; zero skips. Final 86/86 code/config/resource fingerprints match the tested Mac source. |
| Browser client | Passed | Transport/lifecycle/transcript checks and offline English/Arabic animation, captions and allowance checks. Served client SHA256 matches local source. |
| Patch whitespace | Passed | `git diff --check` on the reasoning/memory changes. |

The website tests cover account signup/login/verification/recovery, mobile-session
rotation/revocation, admin throttling, quote validation and durable email jobs,
public-content visibility, bilingual routes, sitemap/privacy pages and partner
artwork. Services and projects have coverage in `apps.core.test_public_content`
even though those apps have no separate test modules. Admin page loading is covered,
but custom content-save/upload and bulk-publish workflows do not have equivalent
end-to-end tests. External email delivery, real
user browsers and live infrastructure behavior are not established by mocked
Django tests.

Django's default discovery starts in `website/backend`, so an unlabelled test run
excludes the sibling `charm-agent-ai` package. A Charm-only run excludes the 156
website tests. Both scopes need explicit results; their focused subsets must not
be added again as distinct coverage.

## Backend deployment and isolated model checks

Backend revision `d0a550b7ffe4` is deployed and healthy. The final Charm suite
passed 760 tests and the separate website suite passed 156, with zero skips in
both scopes. Focused subsets above overlap those totals.

The real reasoner was exercised against synthetic account-owned fixture devices:

| Scenario | Measured time | Outcome |
| --- | --- | --- |
| Explicit acceptance of a two-device proposal | 10.242 seconds | One batch interpretation took 1.407 seconds, compared with 12.774 seconds of separate reviews in the earlier 21.484-second run. |
| Generic light request with the saved online-target preference | 6.511 seconds | Selected the sole available light. |
| Contextual suggestion | 3.062 seconds | Proposed useful device changes with zero writes. |

These are isolated model/fixture measurements, not physical-home or native voice
latency measurements. The two-device comparison is one before/after sample, not
a latency guarantee or a representative percentile.

## Live provider and memory checks

Ordinary greeting audio started in 1.874–1.992 seconds after synthetic input speech
ended; the saved-fact acknowledgment took 2.183 seconds and fresh-call recall 1.986
seconds. These are small-sample browser measurements through the actual WebRTC
client and production backend, with a local SSH proxy for authenticated setup.
They are not a phone/network latency guarantee. No separate TTS/audio endpoint was
requested, startup remained quiet, and the final greeting had one answer.

The user fact was saved from its human transcript and indexed in Hindsight. A
separate actual semantic recall returned the fact in three matches (5.706 seconds).
A new voice call correctly recalled it aloud. Test accounts and their memory banks
were removed after queues drained; bank absence was verified.

Backend source: `d0a550b7ffe492112da542d0f118a9dd49cbbd17`, incorporating the tested
performance/receipt release `06c584fd29b203a06936cf024b9ed92f72cef1d4`. The final generic
voice-detail instruction also passed the 139-test voice subset (overlaps the 760).

## Remaining limits

- GPT Live can paraphrase or shorten long answers. The requested roughly 130-word
  story finished with its requested ending but remained shorter than the 95-word
  minimum quality check, even after instruction refinement. That quality check
  failed and is retained in `report-fast-live-detail-limitation.json`; it is not
  counted as a pass. An occasional spoken preface also remains possible.
- Direct Live audio can start before the backend reasoning finishes. Every human
  turn still reaches DeepSeek, while tools, authority and command receipts remain
  server-owned. This transport does not enforce an approved-text-only speech gate.
- Physical iPhone loudspeaker/receiver/Bluetooth volume, acoustic echo cancellation,
  Local Network permission and real home-network latency require device testing.
  Simulator routing/interruption tests do not prove audible speaker volume.
- The release IPA is unsigned and needs Apple signing before installation.
- ElevenLabs remains a disabled future option. Cross-system rules support connected
  Matter and Home Assistant entities; Control4/KNX are not connected by this release.

Evidence is retained in `/tmp/charm-gpt-live-0.2.40-qa`, `/tmp/charm-live-qa` and the
release download directory. Native xcresults remain on the existing build Mac.
