# Voice conversation update — 0.2.36 (37)

Verified on AWS Mac with Xcode 27.0 and the iPhone 17 Pro simulator (iOS 27.0), 2026-10-12.

- All 32 native unit tests passed, including the Home Assistant authentication recovery tests.
- `SidebarProfileTests.testSavedChatOpensFromWholeRowAndReturnsToVoice` passed through actual navigation and asserted the new ready text.
- The native session-start handler no longer appends a greeting instruction. Explicit verified automation announcements remain supported.
- The web transport startup regression also verifies that a duplicate `session.started` event invokes readiness once and sends no introduction.

The ready screen says “Start voice when you’re ready.” A connected idle call says “I’m listening.” The app must be updated to this version to remove the old client-generated greeting. Backend prompt, memory and scheduler changes are a separate server release.

Simulator tests establish navigation, state and compilation; they do not establish real microphone quality, audible conversational naturalness or physical-device latency.

Evidence retained on the Mac: `~/Charm/voice-natural-units.xcresult` and `~/Charm/voice-natural-ui.xcresult`.
