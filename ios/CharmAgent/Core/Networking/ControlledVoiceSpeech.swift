import AVFoundation
import Foundation

struct ControlledVoiceEnvelope: Codable, Sendable {
    let outputMode: String
    let turnRevision: Int
    let closed: Bool
    let inputEndMs: Int?
    let inputEventId: String?
    let reply: ControlledVoiceReply?

    enum CodingKeys: String, CodingKey {
        case outputMode = "output_mode", turnRevision = "turn_revision", closed, reply
        case inputEndMs = "input_end_ms", inputEventId = "input_event_id"
    }
}

struct ControlledVoiceReply: Codable, Sendable {
    struct Segment: Codable, Sendable {
        let index: Int
        let audioURL: String
        enum CodingKeys: String, CodingKey { case index, audioURL = "audio_url" }
    }
    let id: UUID
    let turnRevision: Int
    let status: String
    let text: String
    let segments: [Segment]
    let ackURL: String
    let delivered: Bool
    let errorCode: String?
    let message: String?

    enum CodingKeys: String, CodingKey {
        case id, status, text, segments, delivered, message
        case turnRevision = "turn_revision", ackURL = "ack_url", errorCode = "error_code"
    }
}

/// All URLs must belong to this exact session, including the locale prefix.
struct ControlledVoicePaths: Sendable {
    let replies: String
    var ready: String { String(replies.dropLast("replies/".count)) + "ready/" }

    init(replies: String) throws {
        let pattern = "^(/ar)?/design-preview/charm/voice/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/replies/$"
        guard replies.range(of: pattern, options: .regularExpression) != nil else {
            throw CharmError.message("The approved voice session address was invalid.")
        }
        self.replies = replies
    }

    func validate(_ reply: ControlledVoiceReply) throws {
        let base = replies + reply.id.uuidString.lowercased() + "/"
        guard reply.ackURL == base + "ack/", !reply.segments.isEmpty,
              reply.segments.count <= 32, !reply.text.isEmpty,
              reply.text.utf8.count <= 16000,
              reply.segments.enumerated().allSatisfy({ index, segment in
                  segment.index == index && segment.audioURL == base + "audio/?segment=\(index)"
              }) else {
            throw CharmError.message("The approved voice reply was invalid.")
        }
    }
}

protocol ControlledVoiceService: Sendable {
    func voiceReplies(path: String) async throws -> ControlledVoiceEnvelope
    func voiceReplyAudio(path: String) async throws -> Data
    func acknowledgeVoiceReply(path: String, revision: Int) async throws
}

@MainActor
protocol ControlledVoicePlaying: AnyObject {
    func play(_ audio: Data) async throws
    func stop()
}

/// Completion means the audio player finished, never just that data was downloaded.
@MainActor
final class ControlledVoiceAudioPlayer: NSObject, ControlledVoicePlaying, AVAudioPlayerDelegate {
    private var player: AVAudioPlayer?
    private var continuation: CheckedContinuation<Void, Error>?

    func play(_ audio: Data) async throws {
        stop()
        try Task.checkCancellation()
        let next = try AVAudioPlayer(data: audio)
        guard next.duration.isFinite, next.duration > 0, next.duration <= 180,
              next.prepareToPlay() else {
            throw CharmError.message("Could not prepare the approved voice reply.")
        }
        player = next
        next.delegate = self
        try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { continuation in
                self.continuation = continuation
                if !next.play() { finish(CharmError.message("Could not play the approved voice reply.")) }
            }
        } onCancel: {
            Task { @MainActor [weak self, weak next] in
                guard let self, self.player === next else { return }
                self.stop()
            }
        }
    }

    func stop() { finish(CancellationError()) }

    private func finish(_ error: Error? = nil) {
        let pending = continuation
        continuation = nil
        player?.delegate = nil
        player?.stop()
        player = nil
        if let error { pending?.resume(throwing: error) }
        else { pending?.resume() }
    }

    nonisolated func audioPlayerDidFinishPlaying(_ player: AVAudioPlayer, successfully flag: Bool) {
        Task { @MainActor [weak self] in
            guard let self, self.player === player else { return }
            self.finish(flag ? nil : CharmError.message("The approved voice reply was interrupted."))
        }
    }

    nonisolated func audioPlayerDecodeErrorDidOccur(_ player: AVAudioPlayer, error: Error?) {
        Task { @MainActor [weak self] in
            guard let self, self.player === player else { return }
            self.finish(CharmError.message("Could not decode the approved voice reply."))
        }
    }
}

/// Owns the only main-reply playback path. Live audio and output captions cannot enter it.
@MainActor
final class ControlledVoiceSpeech {
    private let service: any ControlledVoiceService
    private let player: any ControlledVoicePlaying
    private let interval: Duration
    private var paths: ControlledVoicePaths?
    private var pollTask: Task<Void, Never>?
    private var deliveryTask: Task<Void, Never>?
    private var generation = 0
    private var inputEpoch = 0
    private var revision = 0
    private var highestInputEndMs: Int?
    private var latestInputEndMs: Int?
    private var latestInputEventId: String?
    private var hasLocalInput = false
    private var announcementActive = false
    private var attempted = Set<UUID>()
    private var displayed = Set<UUID>()
    private var activeReply: UUID?
    private var latest: ControlledVoiceEnvelope?

    var onPhase: ((VoicePhase) -> Void)?
    var onText: ((UUID, String) -> Void)?
    var onError: ((String) -> Void)?
    var onClosed: (() -> Void)?

    init(service: any ControlledVoiceService, player: any ControlledVoicePlaying,
         interval: Duration = .milliseconds(350)) {
        self.service = service
        self.player = player
        self.interval = interval
    }

    /// Read an authoritative baseline before microphone capture can begin.
    func start(repliesPath: String, initialRevision: Int) async throws {
        stop()
        let current = generation
        let paths = try ControlledVoicePaths(replies: repliesPath)
        self.paths = paths
        revision = initialRevision
        let baseline = try await service.voiceReplies(path: paths.replies)
        guard current == generation else { throw CancellationError() }
        try validateMode(baseline)
        guard !baseline.closed else { throw CharmError.message("The voice session already ended.") }
        apply(baseline)
        pollTask = Task { [weak self] in
            while !Task.isCancelled {
                guard let self, current == self.generation else { return }
                try? await Task.sleep(for: self.interval)
                guard !Task.isCancelled else { return }
                await self.pollOnce()
            }
        }
    }

    func input(endMs: Int?, eventId: String?) {
        hasLocalInput = true
        announcementActive = false
        let validEvent = eventId.flatMap { !$0.isEmpty && $0.count <= 128 ? $0 : nil }
        if let endMs, endMs >= 0 {
            if highestInputEndMs == nil || endMs >= highestInputEndMs! {
                highestInputEndMs = endMs
                latestInputEventId = validEvent
            }
            latestInputEndMs = highestInputEndMs
        } else {
            latestInputEndMs = nil
            latestInputEventId = validEvent
        }
        inputEpoch += 1
        cancelDelivery()
        onPhase?(.thinking)
    }

    /// A verified alert takes the audio route without allowing an older reply to resume.
    func interruptForAnnouncement() {
        inputEpoch += 1
        announcementActive = true
        if let reply = latest?.reply { attempted.insert(reply.id) }
        cancelDelivery()
    }

    func finishAnnouncement() { announcementActive = false }

    func stop() {
        generation += 1
        pollTask?.cancel()
        pollTask = nil
        cancelDelivery()
        paths = nil
        latest = nil
        highestInputEndMs = nil
        latestInputEndMs = nil
        latestInputEventId = nil
        hasLocalInput = false
        announcementActive = false
        attempted.removeAll()
        displayed.removeAll()
        inputEpoch = 0
        revision = 0
    }

    private func cancelDelivery() {
        deliveryTask?.cancel()
        deliveryTask = nil
        activeReply = nil
        player.stop()
    }

    private func validateMode(_ value: ControlledVoiceEnvelope) throws {
        guard value.outputMode == "controlled_tts_v1", value.turnRevision >= 0 else {
            throw CharmError.message("Approved voice playback is unavailable. Please update the server.")
        }
    }

    private func matchesInput(_ value: ControlledVoiceEnvelope) -> Bool {
        guard hasLocalInput else { return true }
        if let latestInputEndMs, let serverEnd = value.inputEndMs {
            return serverEnd >= latestInputEndMs
        }
        if let latestInputEventId { return value.inputEventId == latestInputEventId }
        return false // Missing markers cannot prove that speech belongs to the current input.
    }

    func pollOnce() async {
        guard let paths else { return }
        let current = generation
        do {
            let value = try await service.voiceReplies(path: paths.replies)
            guard current == generation, !Task.isCancelled else { return }
            try validateMode(value)
            apply(value)
        } catch {
            guard current == generation, !Task.isCancelled else { return }
            cancelDelivery()
            onError?("Could not check the approved reply. Please speak again.")
        }
    }

    private func apply(_ value: ControlledVoiceEnvelope) {
        guard value.turnRevision >= revision else { return }
        if value.closed {
            stop()
            onClosed?()
            return
        }
        if value.turnRevision > revision {
            revision = value.turnRevision
            cancelDelivery()
        }
        latest = value
        guard let reply = value.reply, reply.turnRevision == revision, !announcementActive else { return }
        if ["error", "cancelled"].contains(reply.status) {
            guard matchesInput(value) else { return }
            cancelDelivery()
            if displayed.insert(reply.id).inserted {
                if !reply.text.isEmpty { onText?(reply.id, reply.text) }
                if reply.status == "error" {
                    onError?(reply.message ?? "The reply could not be spoken. Please try again.")
                }
            }
            onPhase?(.listening)
            return
        }
        guard reply.status == "ready", matchesInput(value) else {
            if activeReply == nil { onPhase?(.thinking) }
            return
        }
        if displayed.insert(reply.id).inserted { onText?(reply.id, reply.text) }
        guard !reply.delivered, !attempted.contains(reply.id), let paths else {
            if activeReply == nil { onPhase?(.listening) }
            return
        }
        attempted.insert(reply.id) // No paid retry, replay, or fallback after an uncertain request.
        activeReply = reply.id
        let current = generation
        let epoch = inputEpoch
        deliveryTask = Task { [weak self] in
            guard let self else { return }
            await self.deliver(reply, paths: paths, generation: current, epoch: epoch)
        }
    }

    private func isCurrent(_ reply: ControlledVoiceReply, generation current: Int,
                           epoch: Int, metadata: ControlledVoiceEnvelope) -> Bool {
        current == generation && epoch == inputEpoch && !Task.isCancelled &&
        metadata.outputMode == "controlled_tts_v1" && !metadata.closed &&
        metadata.turnRevision == reply.turnRevision && revision == reply.turnRevision &&
        metadata.reply?.id == reply.id && metadata.reply?.status == "ready" &&
        metadata.reply?.delivered == false && matchesInput(metadata)
    }

    private func deliver(_ reply: ControlledVoiceReply, paths: ControlledVoicePaths,
                         generation current: Int, epoch: Int) async {
        defer {
            if current == generation, epoch == inputEpoch, activeReply == reply.id {
                activeReply = nil
                deliveryTask = nil
                onPhase?(.listening)
            }
        }
        do {
            try paths.validate(reply)
            for segment in reply.segments {
                try Task.checkCancellation()
                let audio = try await service.voiceReplyAudio(path: segment.audioURL)
                try Task.checkCancellation()
                // Server-side sideband input may have advanced while synthesis was in flight.
                let fresh = try await service.voiceReplies(path: paths.replies)
                guard isCurrent(reply, generation: current, epoch: epoch, metadata: fresh) else {
                    if current == generation, !Task.isCancelled { apply(fresh) }
                    return
                }
                onPhase?(.speaking)
                try await player.play(audio)
            }
            let fresh = try await service.voiceReplies(path: paths.replies)
            guard isCurrent(reply, generation: current, epoch: epoch, metadata: fresh) else { return }
            try await service.acknowledgeVoiceReply(path: reply.ackURL, revision: reply.turnRevision)
            guard current == generation, epoch == inputEpoch, !Task.isCancelled else { return }
            activeReply = nil
            deliveryTask = nil
            onPhase?(.listening)
        } catch {
            guard current == generation, epoch == inputEpoch, !Task.isCancelled else { return }
            activeReply = nil
            deliveryTask = nil
            player.stop()
            onPhase?(.listening)
            onError?("The reply is shown above, but voice playback failed. Please speak again.")
        }
    }
}

/// Verified automation alerts are spoken locally; they never prompt GPT Live to speak.
@MainActor
final class VoiceAnnouncementSpeaker: NSObject, AVSpeechSynthesizerDelegate {
    private let synthesizer = AVSpeechSynthesizer()
    private var utterance: AVSpeechUtterance?
    private var completion: (() -> Void)?

    override init() {
        super.init()
        synthesizer.delegate = self
    }

    func speak(_ text: String, arabic: Bool, completion: @escaping () -> Void) {
        stop()
        let next = AVSpeechUtterance(string: String(text.prefix(160)))
        next.voice = AVSpeechSynthesisVoice(language: arabic ? "ar-SA" : "en-US")
        utterance = next
        self.completion = completion
        synthesizer.speak(next)
    }

    func stop() {
        utterance = nil
        completion = nil
        synthesizer.stopSpeaking(at: .immediate)
    }

    nonisolated func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer,
                                      didFinish utterance: AVSpeechUtterance) {
        Task { @MainActor [weak self] in
            guard let self, self.utterance === utterance else { return }
            let completion = self.completion
            self.utterance = nil
            self.completion = nil
            completion?()
        }
    }
}
