import AVFoundation
import WebRTC
import XCTest
@testable import CharmAgent

@MainActor
final class VoiceModelTests: XCTestCase {
    func testReplacingSpeechTimerDoesNotEndSpeakingEarly() async throws {
        let voice = LocalVoiceModel(api: CharmAPI(origin: URL(string: "http://charm.test")!))
        voice.phase = .listening
        voice.appendTranscript(role: "assistant", value: ["delta": "Hello"])
        await Task.yield()
        voice.appendTranscript(role: "assistant", value: ["delta": " there"])
        try await Task.sleep(for: .milliseconds(100))
        XCTAssertEqual(voice.phase, .speaking,
                       "Cancellation of an older timer must not change the current speaking state")
        try await Task.sleep(for: .milliseconds(1750))
        XCTAssertEqual(voice.phase, .listening)
    }
}

@MainActor
final class LiveVoiceTransportTests: XCTestCase {
    func testConcurrentAssistantTranscriptDoesNotFragmentHumanCaptions() {
        let voice = OpenAILiveVoiceModel(api: CharmAPI(origin: URL(string: "http://charm.test")!))
        for (index, text) in ["Can", " you switch", " it", " off"].enumerated() {
            voice.appendTranscript(role: "user", value: ["delta": text,
                "start_ms": index * 550, "end_ms": index * 550 + 400])
            voice.appendTranscript(role: "assistant", value: ["delta": text,
                "start_ms": index * 550, "end_ms": index * 550 + 400])
        }
        XCTAssertEqual(voice.transcript.filter { $0.role == "user" }.map(\.text), ["Can you switch it off"])
        voice.appendTranscript(role: "user", value: ["delta": "No, leave it on",
            "start_ms": 5000, "end_ms": 5800])
        XCTAssertEqual(voice.transcript.filter { $0.role == "user" }.map(\.text),
                       ["Can you switch it off", "No, leave it on"])
    }

    func testActualWebRTCNegotiatesDuplexWithGPTLiveReceiverEnabled() async throws {
        let factory = RTCPeerConnectionFactory()
        let configuration = RTCConfiguration()
        configuration.sdpSemantics = .unifiedPlan
        let constraints = RTCMediaConstraints(mandatoryConstraints: nil, optionalConstraints: nil)
        let connection = try XCTUnwrap(factory.peerConnection(with: configuration, constraints: constraints, delegate: nil))
        defer { connection.close() }
        let track = factory.audioTrack(with: factory.audioSource(with: constraints), trackId: "test-live-input")
        try OpenAILiveVoiceModel.addLiveAudioTrack(track, to: connection)
        XCTAssertFalse(track.isEnabled, "Microphone capture must wait for backend readiness")
        let receiverTrack = try XCTUnwrap(connection.transceivers.first?.receiver.track)
        XCTAssertTrue(receiverTrack.isEnabled, "GPT Live output must be enabled before SDP negotiation")
        let offer: RTCSessionDescription = try await withCheckedThrowingContinuation { continuation in
            connection.offer(for: RTCMediaConstraints(mandatoryConstraints: nil,
                                                     optionalConstraints: nil)) { value, error in
                if let error { continuation.resume(throwing: error) }
                else if let value { continuation.resume(returning: value) }
                else { continuation.resume(throwing: CharmError.message("Missing test SDP")) }
            }
        }
        XCTAssertTrue(offer.sdp.contains("a=sendrecv"))
        XCTAssertFalse(offer.sdp.contains("a=sendonly"))
        XCTAssertFalse(offer.sdp.contains("a=recvonly"))
        let remote = try XCTUnwrap(factory.peerConnection(with: configuration, constraints: constraints, delegate: nil))
        defer { remote.close() }
        let remoteTrack = factory.audioTrack(with: factory.audioSource(with: constraints), trackId: "provider-output")
        remote.add(remoteTrack, streamIds: ["provider"])
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            connection.setLocalDescription(offer) { error in
                if let error { continuation.resume(throwing: error) } else { continuation.resume() }
            }
        }
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            remote.setRemoteDescription(offer) { error in
                if let error { continuation.resume(throwing: error) } else { continuation.resume() }
            }
        }
        let answer: RTCSessionDescription = try await withCheckedThrowingContinuation { continuation in
            remote.answer(for: constraints) { value, error in
                if let error { continuation.resume(throwing: error) }
                else if let value { continuation.resume(returning: value) }
                else { continuation.resume(throwing: CharmError.message("Missing test SDP answer")) }
            }
        }
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            connection.setRemoteDescription(answer) { error in
                if let error { continuation.resume(throwing: error) } else { continuation.resume() }
            }
        }
        // The SDK can return a fresh Objective-C wrapper on each property read.
        let negotiatedTrack = try XCTUnwrap(connection.transceivers.first?.receiver.track)
        XCTAssertEqual(negotiatedTrack.trackId, receiverTrack.trackId)
        XCTAssertTrue(negotiatedTrack.isEnabled, "Negotiation must preserve GPT Live streamed speech")
        XCTAssertTrue(receiverTrack.isEnabled)
        XCTAssertEqual(connection.transceivers.first?.direction, .sendRecv)
    }

    func testAudioInterruptionEndsEachActivePhaseAndPreservesReconnectMessage() async {
        let phases: [VoicePhase] = [.connecting, .listening, .thinking, .speaking]
        for phase in phases {
            let voice = OpenAILiveVoiceModel(api: CharmAPI(origin: URL(string: "http://charm.test")!))
            voice.phase = phase
            voice.muted = true
            voice.mutePending = true
            await voice.audioInterrupted()
            XCTAssertEqual(voice.phase, .error)
            XCTAssertFalse(voice.active)
            XCTAssertFalse(voice.muted)
            XCTAssertFalse(voice.mutePending)
            XCTAssertTrue(voice.error?.contains("reconnect") == true)
        }
    }

    func testMediaServicesResetEndsLiveSessionWithoutAutomaticResume() async {
        let voice = OpenAILiveVoiceModel(api: CharmAPI(origin: URL(string: "http://charm.test")!))
        voice.phase = .speaking
        await voice.audioInterrupted(mediaServicesReset: true)
        XCTAssertEqual(voice.phase, .error)
        XCTAssertFalse(voice.active)
        XCTAssertTrue(voice.error?.contains("reconnect") == true)
        await Task.yield()
        XCTAssertEqual(voice.phase, .error, "Interrupted capture must require a new user-initiated session")
    }

    func testAudioInterruptionIgnoresIdleOrAlreadyClosedSessions() async {
        let voice = OpenAILiveVoiceModel(api: CharmAPI(origin: URL(string: "http://charm.test")!))
        await voice.audioInterrupted()
        XCTAssertEqual(voice.phase, .ready)
        XCTAssertNil(voice.error)
        voice.phase = .error
        voice.error = "Keep the existing failure."
        await voice.audioInterrupted(mediaServicesReset: true)
        XCTAssertEqual(voice.phase, .error)
        XCTAssertEqual(voice.error, "Keep the existing failure.")
    }
}

@MainActor
final class ControlledVoiceSpeechTests: XCTestCase {
    private let replies = "/design-preview/charm/voice/sessions/abcdefab-cdef-4abc-8def-abcdefabcdef/replies/"

    private func reply(_ revision: Int = 1, count: Int = 1, id: UUID = UUID()) -> ControlledVoiceReply {
        let base = replies + id.uuidString.lowercased() + "/"
        return ControlledVoiceReply(id: id, turnRevision: revision, status: "ready", text: "The exact approved answer.",
            segments: (0..<count).map { .init(index: $0, audioURL: base + "audio/?segment=\($0)") },
            ackURL: base + "ack/", delivered: false, errorCode: nil, message: nil)
    }

    private func envelope(_ reply: ControlledVoiceReply? = nil, revision: Int = 1,
                          endMs: Int? = 1000, eventId: String? = "input-1") -> ControlledVoiceEnvelope {
        .init(outputMode: "controlled_tts_v1", turnRevision: revision, closed: false,
              inputEndMs: endMs, inputEventId: eventId, reply: reply)
    }

    private func wait(_ condition: @escaping @MainActor () async -> Bool,
                      file: StaticString = #filePath, line: UInt = #line) async {
        for _ in 0..<150 {
            if await condition() { return }
            try? await Task.sleep(for: .milliseconds(10))
        }
        XCTFail("Timed out waiting for approved playback state", file: file, line: line)
    }

    func testPendingNeverSpeaksAndSegmentsAckOnlyAfterWholePlaybackWithoutReplay() async throws {
        let service = VoiceFixtureService(envelope())
        let player = VoiceFixturePlayer()
        let speech = ControlledVoiceSpeech(service: service, player: player, interval: .seconds(3600))
        defer { speech.stop() }
        try await speech.start(repliesPath: replies, initialRevision: 0)
        XCTAssertEqual(player.plays, 0)
        let count1 = await service.audioCount()
        XCTAssertEqual(count1, 0)
        let answer = reply(count: 2)
        await service.set(envelope(answer))
        await speech.pollOnce()
        await wait { player.plays == 1 }
        let count2 = await service.ackCount()
        XCTAssertEqual(count2, 0)
        let count3 = await service.audioCount()
        XCTAssertEqual(count3, 1)
        player.complete()
        await wait { player.plays == 2 }
        let count4 = await service.ackCount()
        XCTAssertEqual(count4, 0)
        player.complete()
        await wait { await service.ackCount() == 1 }
        await speech.pollOnce()
        XCTAssertEqual(player.plays, 2)
        let count5 = await service.audioCount()
        XCTAssertEqual(count5, 2)
    }

    func testInputCancelsFetchAndRejectsLateAudioEvenBeforeSidebandCatchesUp() async throws {
        let service = VoiceFixtureService(envelope())
        let player = VoiceFixturePlayer()
        let speech = ControlledVoiceSpeech(service: service, player: player, interval: .seconds(3600))
        defer { speech.stop() }
        try await speech.start(repliesPath: replies, initialRevision: 0)
        await service.suspendAudio()
        await service.set(envelope(reply()))
        await speech.pollOnce()
        await wait { await service.audioCount() == 1 }
        speech.input(endMs: 2000, eventId: "input-2")
        await service.resumeAudio()
        await speech.pollOnce()
        try await Task.sleep(for: .milliseconds(30))
        XCTAssertEqual(player.plays, 0)
        let count6 = await service.ackCount()
        XCTAssertEqual(count6, 0)
        let count7 = await service.audioCount()
        XCTAssertEqual(count7, 1)
    }

    func testFreshMetadataAfterFetchPreventsAnOlderRevisionFromPlaying() async throws {
        let service = VoiceFixtureService(envelope())
        let player = VoiceFixturePlayer()
        let speech = ControlledVoiceSpeech(service: service, player: player, interval: .seconds(3600))
        defer { speech.stop() }
        try await speech.start(repliesPath: replies, initialRevision: 0)
        await service.suspendAudio()
        await service.set(envelope(reply()))
        await speech.pollOnce()
        await wait { await service.audioCount() == 1 }
        await service.set(envelope(revision: 2, endMs: 2000))
        await service.resumeAudio()
        await wait { await service.metadataCount() >= 3 }
        XCTAssertEqual(player.plays, 0)
        let count8 = await service.ackCount()
        XCTAssertEqual(count8, 0)
    }

    func testInputMarkersMustMatchAndMissingMarkersFailClosed() async throws {
        let service = VoiceFixtureService(envelope())
        let player = VoiceFixturePlayer()
        let speech = ControlledVoiceSpeech(service: service, player: player, interval: .seconds(3600))
        defer { speech.stop() }
        try await speech.start(repliesPath: replies, initialRevision: 0)
        speech.input(endMs: 2000, eventId: "input-2")
        let answer = reply()
        await service.set(envelope(answer, endMs: 1999))
        await speech.pollOnce()
        let count9 = await service.audioCount()
        XCTAssertEqual(count9, 0)
        await service.set(envelope(answer, endMs: 2000, eventId: "input-2"))
        await speech.pollOnce()
        await wait { player.plays == 1 }
        speech.input(endMs: nil, eventId: nil)
        await service.set(envelope(reply(2), revision: 2, endMs: 3000))
        await speech.pollOnce()
        XCTAssertEqual(player.plays, 1)
        let count10 = await service.ackCount()
        XCTAssertEqual(count10, 0)
    }

    func testAudioFailureShowsExactTextAndDoesNotRetryPaidRequest() async throws {
        let service = VoiceFixtureService(envelope())
        let player = VoiceFixturePlayer()
        let speech = ControlledVoiceSpeech(service: service, player: player, interval: .seconds(3600))
        defer { speech.stop() }
        var shown: [String] = []
        var errors: [String] = []
        speech.onText = { _, text in shown.append(text) }
        speech.onError = { errors.append($0) }
        try await speech.start(repliesPath: replies, initialRevision: 0)
        await service.failAudio()
        let answer = reply()
        await service.set(envelope(answer))
        await speech.pollOnce()
        await wait { !errors.isEmpty }
        await speech.pollOnce()
        XCTAssertEqual(shown, [answer.text])
        let count11 = await service.audioCount()
        XCTAssertEqual(count11, 1)
        XCTAssertEqual(player.plays, 0)
        let count12 = await service.ackCount()
        XCTAssertEqual(count12, 0)
    }

    func testStopAndNewSessionNeverAckInterruptedPlaybackOrReplayOldReply() async throws {
        let service = VoiceFixtureService(envelope())
        let player = VoiceFixturePlayer()
        let speech = ControlledVoiceSpeech(service: service, player: player, interval: .seconds(3600))
        defer { speech.stop() }
        try await speech.start(repliesPath: replies, initialRevision: 0)
        await service.set(envelope(reply()))
        await speech.pollOnce()
        await wait { player.plays == 1 }
        speech.stop()
        await service.set(envelope(revision: 0))
        try await speech.start(repliesPath: replies, initialRevision: 0)
        player.complete()
        try await Task.sleep(for: .milliseconds(30))
        let count13 = await service.ackCount()
        XCTAssertEqual(count13, 0)
        XCTAssertEqual(player.plays, 1)
    }

    func testOlderErrorCaptionDoesNotReplaceNewerLocalInput() async throws {
        let service = VoiceFixtureService(envelope())
        let player = VoiceFixturePlayer()
        let speech = ControlledVoiceSpeech(service: service, player: player, interval: .seconds(3600))
        defer { speech.stop() }
        var shown: [String] = []
        var errors: [String] = []
        speech.onText = { _, text in shown.append(text) }
        speech.onError = { errors.append($0) }
        try await speech.start(repliesPath: replies, initialRevision: 0)
        speech.input(endMs: 2000, eventId: "new-input")
        let answer = reply()
        let failed = ControlledVoiceReply(id: answer.id, turnRevision: 1, status: "error", text: "Could not verify that request.",
            segments: [], ackURL: answer.ackURL, delivered: false, errorCode: "reasoning_failed", message: "Please try again.")
        await service.set(envelope(failed, endMs: 1000, eventId: "old-input"))
        await speech.pollOnce()
        XCTAssertEqual(shown, [])
        XCTAssertEqual(errors, [])
        await service.set(envelope(failed, endMs: 2000, eventId: "new-input"))
        await speech.pollOnce()
        XCTAssertEqual(shown, [failed.text])
        XCTAssertEqual(errors, [failed.message!])
        XCTAssertEqual(player.plays, 0)
    }

    func testOutOfOrderInputFragmentCannotRelaxFreshnessFence() async throws {
        let service = VoiceFixtureService(envelope())
        let player = VoiceFixturePlayer()
        let speech = ControlledVoiceSpeech(service: service, player: player, interval: .seconds(3600))
        defer { speech.stop() }
        try await speech.start(repliesPath: replies, initialRevision: 0)
        speech.input(endMs: 3000, eventId: "latest-fragment")
        speech.input(endMs: 2000, eventId: "late-old-fragment")
        let answer = reply()
        await service.set(envelope(answer, endMs: 2000, eventId: "late-old-fragment"))
        await speech.pollOnce()
        let rejectedCount = await service.audioCount()
        XCTAssertEqual(rejectedCount, 0)
        await service.set(envelope(answer, endMs: 3000, eventId: "latest-fragment"))
        await speech.pollOnce()
        await wait { player.plays == 1 }
    }

    func testActualPlayerCompletesOnlyAfterAudioFinishesAndStopCancels() async throws {
        let session = AVAudioSession.sharedInstance()
        try session.setCategory(.playback)
        try session.setActive(true)
        defer { try? session.setActive(false) }
        let player = ControlledVoiceAudioPlayer()
        var finished = false
        let playing = Task { try await player.play(silentWAV(milliseconds: 200)); finished = true }
        try await Task.sleep(for: .milliseconds(30))
        XCTAssertFalse(finished)
        try await playing.value
        XCTAssertTrue(finished)
        let interrupted = Task { try await player.play(silentWAV(milliseconds: 1000)) }
        try await Task.sleep(for: .milliseconds(30))
        player.stop()
        do { try await interrupted.value; XCTFail("Interrupted audio must not report completed playback") }
        catch { XCTAssertTrue(error is CancellationError) }
    }

    private func silentWAV(milliseconds: Int) -> Data {
        let byteCount = 16 * milliseconds // 8kHz, mono PCM16.
        var data = Data("RIFF".utf8)
        func append32(_ value: Int) { var value = UInt32(value).littleEndian; withUnsafeBytes(of: &value) { data.append(contentsOf: $0) } }
        func append16(_ value: Int) { var value = UInt16(value).littleEndian; withUnsafeBytes(of: &value) { data.append(contentsOf: $0) } }
        append32(36 + byteCount)
        data.append(contentsOf: "WAVEfmt ".utf8)
        append32(16); append16(1); append16(1); append32(8000); append32(16000); append16(2); append16(16)
        data.append(contentsOf: "data".utf8)
        append32(byteCount)
        data.append(Data(repeating: 0, count: byteCount))
        return data
    }

    func testReplyURLsCannotEscapeSessionOrChangeSegmentOrder() throws {
        let paths = try ControlledVoicePaths(replies: replies)
        let answer = reply(count: 2)
        XCTAssertNoThrow(try paths.validate(answer))
        let escaped = ControlledVoiceReply(id: answer.id, turnRevision: 1, status: "ready", text: answer.text,
            segments: [.init(index: 0, audioURL: "https://example.com/audio")], ackURL: answer.ackURL,
            delivered: false, errorCode: nil, message: nil)
        XCTAssertThrowsError(try paths.validate(escaped))
        XCTAssertThrowsError(try ControlledVoicePaths(replies: "//example.com" + replies))
    }
}

private actor VoiceFixtureService: ControlledVoiceService {
    private var value: ControlledVoiceEnvelope
    private var metadataCalls = 0
    private var audioCalls = 0
    private var ackCalls = 0
    private var suspended = false
    private var failing = false
    private var continuation: CheckedContinuation<Data, Never>?
    init(_ value: ControlledVoiceEnvelope) { self.value = value }
    func set(_ value: ControlledVoiceEnvelope) { self.value = value }
    func audioCount() -> Int { audioCalls }
    func ackCount() -> Int { ackCalls }
    func metadataCount() -> Int { metadataCalls }
    func suspendAudio() { suspended = true }
    func failAudio() { failing = true }
    func resumeAudio() {
        suspended = false
        continuation?.resume(returning: Data([1, 2, 3]))
        continuation = nil
    }
    func voiceReplies(path: String) async throws -> ControlledVoiceEnvelope {
        metadataCalls += 1
        return value
    }
    func voiceReplyAudio(path: String) async throws -> Data {
        audioCalls += 1
        if failing { throw CharmError.message("Fixture synthesis failed") }
        if suspended { return await withCheckedContinuation { continuation = $0 } }
        return Data([1, 2, 3])
    }
    func acknowledgeVoiceReply(path: String, revision: Int) async throws { ackCalls += 1 }
}

@MainActor
private final class VoiceFixturePlayer: ControlledVoicePlaying {
    private var continuation: CheckedContinuation<Void, Error>?
    private(set) var plays = 0
    func play(_ audio: Data) async throws {
        plays += 1
        try await withCheckedThrowingContinuation { continuation = $0 }
    }
    func stop() {
        continuation?.resume(throwing: CancellationError())
        continuation = nil
    }
    func complete() {
        continuation?.resume()
        continuation = nil
    }
}
