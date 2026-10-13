# Charm iOS 0.2.41 (42) — diagnostics and command reliability

Validation date: 12 October 2026. GPT Live remains the default direct WebRTC voice
transport. DeepSeek reasoning and account-owned Hindsight context remain enabled.

## Changes

- Add Settings → Debug mode with an authenticated account event feed. Typed events
  cover network timing/errors, provider/tool stages, command receipts, automation
  runs, memory indexing/recall, and native voice/audio states. Capture expires after
  seven days; retention is at most seven days and 5,000 events per account.
  Credentials, transcripts, raw recordings, private reasoning and device payloads
  are excluded. Phone buffers are bounded and cleared on account changes or opt-out.
  Uploads use bounded backoff and stop on permanent HTTP errors.
- Supply a bounded account-owned household snapshot before reasoning, removing
  repeated discovery when the complete relevant facts are available. A fresh
  independent semantic review can attest whole-request coverage for immediate
  direct controls. Those requests finish from factual execution receipts without
  an extra generated answer. Partial requests, questions, schedules and uncertain
  interpretations retain the existing reasoning path.
- Combine voice transcript fragments and wait for the full quiet-settle interval
  before paid reasoning starts. A rejected early-start experiment split one real
  utterance into repeated partial runs; it was rolled back and removed. Device
  mutations retain current-turn, account authority and execution-latch checks.
  Voice instructions request silent command execution and
  concise results without humming, progress filler or unsolicited extra advice.
- Recover unstarted Home Assistant commands after a lost poll without re-running
  an admitted service call. Isolate individual command failures. Persist service
  acceptance before optional state reads, then upgrade receipts with fresh exact
  target feedback. Recognize documented media-player powered-on states.
- Keep valid recurring automation watches armed across temporary connector outages.
  A failed mixed-system action plan rolls back its queued actions and records a
  visible failure. Missed actions are not replayed. Existing disabled watches are
  not automatically reactivated.

## Backend validation

The final Charm backend suite passed **812/812 tests** across 49 modules with zero
skips. PostgreSQL migration drift and whitespace checks passed. This count includes
the focused command safety, speech-fragment, diagnostic isolation, lost-poll and
automation recovery regressions. The separate website suite was not repeated for
this Charm-only change; its previous 156-test result belongs to 0.2.40.

The 812-test run used backend commit
`3e2e7e061a87993e1fda4a72b4729c218c8049e1`. A subsequent speech-policy-only
correction (`27a5156`) removed permission for longer-task progress updates and
passed all 93 focused Live transport and confirmation tests. It leaves the tested
planner, executor, memory and speech-fragment handling unchanged.
The additive diagnostics migration is `0021_diagnosticsetting_diagnosticevent`.

## Actual voice and memory verification

Two real GPT Live WebRTC calls against the deployed backend used a separate
synthetic account and offline speech saying a fixed test phrase. Both human
utterances were saved intact; exactly two voice reasoning runs completed without
failure and all four associated provider reservations settled. The fresh call
recalled the phrase. Independent Hindsight semantic recall returned two matching
results in 3.513 seconds, confirming indexing and semantic retrieval separately
from recent conversation history. Both calls opened silently and produced audible
WebRTC output without separate text-to-speech or physical-home actions.

That run caught spoken acknowledgments before backend completion, including a
progress preface. First audible speech therefore was not a measurement of
verified-answer latency. The following policy-only correction removed the
conflicting permission for progress updates. The final deployed retest returned
the complete phrase and independently found three Hindsight matches, but failed
the strict speech-order assertion: GPT Live said "Okay" before backend completion.
The final useful answer followed completion. This remains a known voice issue;
the test is recorded as failed, not relabeled as a success. Prompt instructions
alone do not enforce a hard media playback gate. The separate semantic lookup took
8.252 seconds on this retest, showing that external memory latency also varies.

Completed test fixtures were disabled and their own synthetic Hindsight banks
verified absent. Transcripts, diagnostics and all billing rows were preserved,
including unresolved provider-usage holds from the rejected early-start experiment.
The real account's memories were not modified by cleanup.

## Native validation

All **79 distinct native cases passed**: 70 unit tests and nine Home Assistant /
debug UI cases. The full second run passed 78 cases; the debug test tapped the
center of the accessibility container instead of its actual switch. The repaired
focused run passed and verified the server received `[true, false, true, false]`
for the English and Arabic toggles. Both event-feed screenshots were retained.
No runtime change was needed for this test-target correction.

A final focused presentation rerun also passed after making the toggle visibly
green and formatting the expiration date for English and Arabic. The actual
server toggle sequence was verified again; both screenshots were inspected.

The tests cover controller authentication, account-change fencing, debug expiry
and re-enable, terminal upload failures, early acceptance followed by feedback,
state delivery during metadata refresh, connection recovery and three layout
variants. One AVAudioSession main-thread activation/deactivation warning remains
in the unit-test run; the run is not claimed to be warning-free.

## Measured command latency

Fixed synthetic account-owned Home Assistant targets were exercised through the
real chat route and billed model, with a mock bridge and no physical-home access.
The baseline was `d0a550b7ffe4`; the performance candidate was `f1ff6b55c3fc`.
Final follow-ups update diagnostics allowlists and restore full voice transcript
settling; the measured chat planner, reviewer and executor are unchanged.
Both runs used the same six requests, 200,000-token account cap and 1,200-token
per-step output cap. Provider variability and this small sample limit conclusions.

| Measurement | Before | Candidate | Interpretation |
| --- | --- | --- | --- |
| Single-control final reply, median of three | 5.599 s | 4.289 s | 1.31× faster |
| Single-control verified receipt, median of three | 4.344 s | 4.175 s | 1.04× faster |
| First two-target final reply | 12.999 s | 5.636 s | 2.31× faster; baseline TV was accepted but unverified |
| Single-control provider rounds | 4 | 2 | One planner and one fresh semantic review remain |
| Single-control prompt tokens, median | 27,695 | 11,381 | 59% fewer prompt tokens |

All six candidate requests verified exactly the requested states, with no extra
mutations or fixture errors. Baseline requests five and six hit the fixed account
quota and are excluded from speed comparisons. These results do **not** establish
5× overall speed, physical device latency or native voice latency.

An unauthenticated Oracle-to-provider transport probe found approximately 61 ms
per request available from connection reuse, much less than the roughly 1.3 s to
the first model delta. No speculative transport rewrite was included.

## Limits

Diagnostics are bounded and best effort: contention, process crashes or phone
termination can omit events. This is not native crash-stack collection or audio
recording. Phone events require this app version and an authenticated network path.
The feed expires automatically and can be disabled in Settings.

GPT Live phrasing remains provider-generated; instructions and smoke checks cannot
guarantee every future response has no filler. Physical iPhone speaker volume,
Bluetooth acoustics and the user's LAN/router remain outside simulator proof.
Home Assistant acceptance and matching state reports are separate from physical
completion. State upload retains its existing timeout until an abandoned-batch
fence can protect automation edge ordering. Direct Control4/KNX connectors are
not implemented; cross-system execution currently covers Matter and Home Assistant.
