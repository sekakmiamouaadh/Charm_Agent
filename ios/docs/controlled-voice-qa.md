# Controlled voice release — 0.2.39 (40)

Validated on 2026-10-12 with Xcode 27.0, the iPhone 17 Pro iOS 27.0 simulator,
and isolated ordinary accounts on the production Charm backend.

Every complete human voice turn now reaches the account-scoped DeepSeek reasoner.
GPT Live transports input and transcripts; its independently generated audio and
captions cannot enter the approved reply player. The app synthesizes only the
current completed backend answer and acknowledges it after all audio finishes.
Session, revision and input fences cancel outdated replies and prevent paid retries.

## Verification

- Backend release: 726 tests passed, no skips. The subsequent web transport-only
  correction is in backend revision `67602e6ee8a3`.
- Native: 57 distinct simulator checks passed. The full run passed 56; the new
  SDK negotiation check initially compared Objective-C wrapper identity. Its
  corrected track-ID/current-mute assertions passed in a targeted rerun. The
  runtime implementation was unchanged between those runs.
- The real SDK creates a duplex offer with microphone capture initially disabled
  and the provider receiver already muted. Negotiation preserves the receiver's
  disabled state. A send-only offer was rejected as inactive by the live provider
  during diagnosis, so duplex negotiation is required even though provider output
  is discarded.
- Native checks cover authentication, cancellation during shared credential renewal,
  current-session URL ownership, stale replies, audio completion, and whole-reply
  acknowledgement. UI checks cover Home Assistant setup in light/dark/Arabic and
  sidebar navigation.
- Two real WebRTC calls using the production browser client completed four turns:
  greeting, a complete 130-word story, saving a fictional test phrase, and recalling
  that phrase in a fresh call. Each turn produced exactly one final backend answer,
  decoded synthesized audio, and one completed-playback receipt. Neither call had
  an unsolicited introduction; no provider audio was attached to playback.
- Offline browser checks passed for controlled playback, cancellation, allowance,
  English/Arabic captions, repeated calls and animation cleanup.
- Separately, a real reasoner accepted a natural-language confirmation of a proposed
  two-device action and issued exactly two commands to fictional fixture devices.
  It distinguished observed state from unconfirmed completion.

## Limits of the evidence

The real-call harness relays authenticated requests through SSH, adding overhead:
speech began 13.9–20.9 seconds after the synthetic utterances ended. Model generation
for those conversational turns took 1.3–2.6 seconds. The separate two-command
reasoning/approval check took 21.6 seconds, largely due to plan review. These results
establish delivery and reasoning correctness, not a low-latency physical-phone claim.

No actual home device was operated. Simulator and decoded-audio checks do not prove
physical iPhone microphone quality, acoustic echo cancellation or household network
latency. The release IPA is unsigned and requires signing before installation.
Existing installed clients keep their old voice behavior until updated. ElevenLabs
remains a disabled future option; it is not connected in this release.

Native evidence on the rented Mac:
`~/Charm/controlled-voice-transport-0.2.39/` and
`~/Charm/controlled-voice-transport-fence-0.2.39/`.
