# Controlled voice replies

New clients negotiate `output_mode: controlled_tts_v1` when creating a voice
session. GPT Live transports microphone audio and transcripts. Its remote audio
and assistant transcripts must never be played or displayed by these clients.
The backend dispatches each completed human turn to the account-scoped DeepSeek
reasoner, including remembered corrections, current capabilities and tool results.

The WebRTC offer must negotiate `sendrecv`: production provider QA returned
`a=inactive` for a `sendonly` offer, preventing microphone transmission. Native
clients disable the receiver track before creating the offer and in every track
callback. Browsers disable and stop remote tracks without attaching them to an
audio element. This transport detail does not permit provider-generated speech.

`VoiceSession.turn_revision` and `VoiceReply` identify the current answer. New
input invalidates older undelivered answers. Clients also cancel playback as soon
as a user transcript arrives; they do not wait for a metadata poll. Pending
replies become ready only after the reasoner finishes under the same turn fence.
Metadata polling never calls a model.

The authenticated, CSRF-protected audio POST accepts a reply UUID and segment
index, never client-supplied speech text. It synthesizes only the current owned
ready reply. Exact text is split without truncation into segments bounded by
1,800 UTF-8 bytes. A durable claim permits one provider call per segment, so a
failed or disconnected audio request is not silently retried or recharged. The
client still displays the answer and can begin a new turn. Audio is transient
response data; neither generated audio nor microphone recordings are saved.

Clients acknowledge only after all segments actually finish playing. The server
requires every segment to have rendered and the revision to remain current.
Only acknowledged authoritative speech enters spoken conversation history and
the follow-up confirmation context. A playback acknowledgement is a client
receipt, not independent proof that a person heard the sound.

The synthesis adapter currently uses OpenAI's speech endpoint with configurable
`CHARM_SPEECH_MODEL` and `CHARM_SPEECH_VOICE`. The default snapshot is
`gpt-4o-mini-tts-2025-12-15`, voice `marin`. OpenAI has announced its retirement
for January 6, 2027; replace this adapter before that date. ElevenLabs remains a
future provider, not an enabled setting. Verified native automation alerts use
the existing device speech synthesizer. Legacy clients retain their old explicit
`gpt_live` mode until updated; server deployment alone cannot silence their media.

References:
- https://developers.openai.com/api/docs/guides/voice-server-controls?api=live#control-playback-when-needed
- https://developers.openai.com/api/docs/guides/text-to-speech
- https://developers.openai.com/api/docs/deprecations
