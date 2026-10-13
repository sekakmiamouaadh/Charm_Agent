import ActivityKit
import AVFoundation
import Combine
import Foundation
import LiveKit
import SwiftUI
import WidgetKit

enum VoicePhase: String { case ready, connecting, listening, thinking, speaking, error }

struct VoiceLine: Identifiable {
    let id: String
    let role: String
    var text: String
    var endMs: Int?

    init(id: String = UUID().uuidString, role: String, text: String, endMs: Int? = nil) {
        self.id = id
        self.role = role
        self.text = text
        self.endMs = endMs
    }
}

@MainActor
final class LocalVoiceModel: ObservableObject {
    @Published var phase: VoicePhase = .ready
    @Published var muted = false
    @Published var mutePending = false
    @Published var level = 0.12
    @Published var transcript: [VoiceLine] = []
    @Published var error: String?
    @Published var remainingSeconds: Int?

    private let api: CharmAPI
    private var session: Session?
    private var generation = 0
    private var ending = false
    private var arabic = false
    private var monitorTask: Task<Void, Never>?
    private var speechTask: Task<Void, Never>?
    private var activity: Activity<CharmVoiceAttributes>?
    private var activityId: String?

    init(api: CharmAPI) {
        self.api = api
        CharmVoiceActionBridge.handler = { [weak self] action, id in
            guard let self, id == self.activityId, self.active else { return false }
            if action == "mute" { self.toggleMute() }
            if action == "end" { await self.end() }
            return true
        }
    }

    var active: Bool {
        switch phase {
        case .connecting, .listening, .thinking, .speaking: true
        case .ready, .error: false
        }
    }

    func refreshUsage(arabic: Bool) async {
        // Local LiveKit speech has no GPT-Live time allowance.
        remainingSeconds = nil
    }

    private func setPhase(_ value: VoicePhase) {
        guard phase != value else { return }
        phase = value
        Task { await updateActivity() }
    }

    func start(arabic: Bool) async {
        guard !active, !ending, session == nil else { return }
        generation += 1
        let current = generation
        self.arabic = arabic
        error = nil
        transcript.removeAll()
        muted = false
        mutePending = false
        level = 0.12
        setPhase(.connecting)
        do {
            let allowed = await withCheckedContinuation { continuation in
                AVAudioApplication.requestRecordPermission { value in
                    continuation.resume(returning: value)
                }
            }
            guard current == generation else { return }
            guard allowed else {
                throw CharmError.message("Allow microphone access in iPhone Settings.")
            }
            // Prefer the speaker, while respecting an explicitly chosen external output.
            AudioManager.shared.isSpeakerOutputPreferred = true
            let credentials = try await api.localVoiceToken(arabic: arabic)
            guard current == generation else { return }
            let connected = Session(
                tokenSource: LiteralTokenSource(
                    serverURL: credentials.url,
                    participantToken: credentials.token,
                    roomName: credentials.room
                ),
                options: SessionOptions(preConnectAudio: false)
            )
            session = connected
            await connected.start()
            guard current == generation, session === connected else {
                await connected.end()
                return
            }
            if let failure = connected.error { throw failure }
            monitorTask = Task { [weak self] in
                while !Task.isCancelled {
                    guard let self, self.generation == current else { return }
                    self.sync(connected, generation: current)
                    try? await Task.sleep(for: .milliseconds(120))
                }
            }
            await startActivity(generation: current)
            sync(connected, generation: current)
        } catch {
            guard current == generation else { return }
            self.error = error.localizedDescription
            await end(preserveError: true)
        }
    }

    func announce(_ message: String, arabic: Bool) async {
        guard !message.isEmpty else { return }
        let hadSession = active
        let wasMuted = muted
        if hadSession && !wasMuted {
            toggleMute()
            for _ in 0..<20 where mutePending {
                try? await Task.sleep(for: .milliseconds(100))
            }
            guard muted else { return }
        }
        let synthesizer = AVSpeechSynthesizer()
        let utterance = AVSpeechUtterance(string: String(message.prefix(160)))
        utterance.voice = AVSpeechSynthesisVoice(language: arabic ? "ar-AE" : "en-US")
        utterance.rate = AVSpeechUtteranceDefaultSpeechRate
        if !hadSession {
            try? AVAudioSession.sharedInstance().setCategory(.playback, mode: .default,
                                                             options: [.duckOthers])
            try? AVAudioSession.sharedInstance().setActive(true)
        }
        synthesizer.speak(utterance)
        for _ in 0..<300 {
            guard !Task.isCancelled else {
                synthesizer.stopSpeaking(at: .immediate)
                return
            }
            if !synthesizer.isSpeaking { break }
            try? await Task.sleep(for: .milliseconds(100))
        }
        if synthesizer.isSpeaking { synthesizer.stopSpeaking(at: .immediate) }
        if hadSession {
            if !wasMuted && active && muted { toggleMute() }
        } else {
            await start(arabic: arabic)
        }
    }

    private func sync(_ connected: Session, generation current: Int) {
        guard current == generation, session === connected, !ending else { return }
        if let failure = connected.error {
            error = failure.localizedDescription
            Task { await end(preserveError: true) }
            return
        }
        if let failure = connected.agent.error {
            error = failure.localizedDescription
            Task { await end(preserveError: true) }
            return
        }
        // The room can disconnect after start() succeeded; do not leave the UI stuck.
        if !connected.isConnected {
            error = "Voice connection was interrupted. Please try again."
            Task { await end(preserveError: true) }
            return
        }
        let lines = connected.messages.compactMap { message -> VoiceLine? in
            let role: String
            let text: String
            switch message.content {
            case .agentTranscript(let value):
                role = "assistant"; text = value
            case .userTranscript(let value):
                role = "user"; text = value
            case .userInput:
                return nil
            }
            return VoiceLine(id: message.id, role: role, text: String(text.suffix(12000)))
        }
        let recent = Array(lines.suffix(24))
        if recent.map(\.id) != transcript.map(\.id) ||
            recent.map(\.text) != transcript.map(\.text) {
            transcript = recent
        }
        switch connected.agent.agentState {
        case .listening: setPhase(.listening)
        case .thinking: setPhase(.thinking)
        case .speaking: setPhase(.speaking)
        case .idle, .initializing, .none: setPhase(.connecting)
        }
        let measured = Double(connected.room.localParticipant.audioLevel)
        let target = muted || mutePending ? 0.08 :
            min(1, max(0.08, sqrt(max(0, min(1, measured))) * 2.6))
        level += (target - level) * (target > level ? 0.55 : 0.18)
    }

    // Kept for existing transcript behavior and its regression test.
    func appendTranscript(role: String, value: [String: Any]) {
        guard let text = value["delta"] as? String, !text.isEmpty else { return }
        let delta = String(text.prefix(8192))
        let start = value["start_ms"] as? Int
        let end = value["end_ms"] as? Int
        if let last = transcript.last, last.role == role,
           !(start != nil && last.endMs != nil && start! - last.endMs! > 1800) {
            transcript[transcript.count - 1].text += delta
            transcript[transcript.count - 1].endMs = end
        } else {
            transcript.append(VoiceLine(role: role, text: delta, endMs: end))
            if transcript.count > 24 { transcript.removeFirst() }
        }
        if role == "assistant" {
            setPhase(.speaking)
            speechTask?.cancel()
            let current = generation
            speechTask = Task {
                do { try await Task.sleep(for: .milliseconds(1700)) }
                catch { return }
                if !Task.isCancelled, generation == current, active { setPhase(.listening) }
            }
        }
    }

    func toggleMute() {
        guard active, phase != .connecting, !mutePending, let connected = session else { return }
        let target = !muted
        let current = generation
        mutePending = true
        Task {
            do {
                try await connected.room.localParticipant.setMicrophone(enabled: !target)
                guard current == generation, session === connected else { return }
                muted = target
                mutePending = false
                await updateActivity()
            } catch {
                guard current == generation else { return }
                self.error = arabic
                    ? "تعذر تأكيد حالة الميكروفون. أُوقِف الصوت؛ أعد الاتصال."
                    : "Could not confirm microphone state. Voice stopped; reconnect to try again."
                await end(preserveError: true)
            }
        }
    }

    func prepareForSignOut() {
        generation += 1
        mutePending = active || session != nil || ending
        if let connected = session {
            Task { try? await connected.room.localParticipant.setMicrophone(enabled: false) }
        }
        transcript.removeAll()
        error = nil
        remainingSeconds = nil
    }

    func end(preserveError: Bool = false) async {
        guard !ending, (active || session != nil) else { return }
        ending = true
        defer { ending = false }
        generation += 1
        monitorTask?.cancel()
        monitorTask = nil
        speechTask?.cancel()
        speechTask = nil
        mutePending = true
        let closing = session
        session = nil
        if let closing { await closing.end() }
        await endActivity()
        muted = false
        mutePending = false
        level = 0.12
        setPhase(preserveError ? .error : .ready)
    }

    private func startActivity(generation current: Int) async {
        guard ActivityAuthorizationInfo().areActivitiesEnabled else { return }
        for old in Activity<CharmVoiceAttributes>.activities {
            await old.end(nil, dismissalPolicy: .immediate)
        }
        guard current == generation, active, !ending else { return }
        let id = UUID().uuidString
        do {
            let created = try Activity.request(
                attributes: CharmVoiceAttributes(sessionId: id),
                content: ActivityContent(
                    state: .init(muted: muted, phase: phase.rawValue, startedAt: Date()),
                    staleDate: nil
                ),
                pushType: nil
            )
            activity = created
            activityId = id
            WidgetCenter.shared.reloadTimelines(ofKind: "CharmVoiceHome")
        } catch {
            activityId = nil
        }
    }

    private func updateActivity() async {
        guard let activity else { return }
        await activity.update(ActivityContent(
            state: .init(
                muted: muted, phase: phase.rawValue,
                startedAt: activity.content.state.startedAt
            ),
            staleDate: nil
        ))
        WidgetCenter.shared.reloadTimelines(ofKind: "CharmVoiceHome")
    }

    private func endActivity() async {
        activityId = nil
        let current = activity
        activity = nil
        await current?.end(nil, dismissalPolicy: .immediate)
        WidgetCenter.shared.reloadTimelines(ofKind: "CharmVoiceHome")
    }
}

enum VoiceEngine: String, CaseIterable {
    case localDeepSeek = "local-deepseek"
    case openAILive = "openai-live"

    static var defaultEngine: VoiceEngine {
        .openAILive
    }
}

@MainActor
final class VoiceModel: ObservableObject {
    @Published private(set) var engine: VoiceEngine
    private let api: CharmAPI
    private var local: LocalVoiceModel?
    private var openAI: OpenAILiveVoiceModel?
    private var observation: AnyCancellable?

    init(api: CharmAPI, engine: VoiceEngine = .defaultEngine) {
        self.api = api
        self.engine = engine
        install(engine)
    }

    private func install(_ selected: VoiceEngine) {
        switch selected {
        case .localDeepSeek:
            let value = LocalVoiceModel(api: api)
            local = value
            observation = value.objectWillChange.sink { [weak self] _ in
                self?.objectWillChange.send()
            }
        case .openAILive:
            let value = OpenAILiveVoiceModel(api: api)
            openAI = value
            observation = value.objectWillChange.sink { [weak self] _ in
                self?.objectWillChange.send()
            }
        }
    }

    var phase: VoicePhase {
        get { local?.phase ?? openAI?.phase ?? .ready }
        set {
            objectWillChange.send()
            if let local { local.phase = newValue }
            else { openAI?.phase = newValue }
        }
    }
    var active: Bool { local?.active ?? openAI?.active ?? false }
    var muted: Bool { local?.muted ?? openAI?.muted ?? false }
    var mutePending: Bool { local?.mutePending ?? openAI?.mutePending ?? false }
    var level: Double { local?.level ?? openAI?.level ?? 0.12 }
    var transcript: [VoiceLine] { local?.transcript ?? openAI?.transcript ?? [] }
    var error: String? { local?.error ?? openAI?.error }
    var remainingSeconds: Int? { local?.remainingSeconds ?? openAI?.remainingSeconds }

    func select(_ selected: VoiceEngine, arabic: Bool) async {
        guard selected != engine else { return }
        await end()
        observation = nil
        local = nil
        openAI = nil
        engine = selected
        install(selected)
        await refreshUsage(arabic: arabic)
    }

    func refreshUsage(arabic: Bool) async {
        if let local { await local.refreshUsage(arabic: arabic) }
        else { await openAI?.refreshUsage(arabic: arabic) }
    }
    func prewarm() {
        openAI?.prewarm()
    }
    func start(arabic: Bool) async {
        if let local { await local.start(arabic: arabic) }
        else { await openAI?.start(arabic: arabic) }
    }
    func announce(_ message: String, arabic: Bool) async {
        if let local {
            await local.announce(message, arabic: arabic)
        } else {
            await openAI?.announce(message, arabic: arabic)
        }
    }
    func end(preserveError: Bool = false) async {
        if let local { await local.end(preserveError: preserveError) }
        else { await openAI?.end(preserveError: preserveError) }
    }
    func toggleMute() {
        if let local { local.toggleMute() }
        else { openAI?.toggleMute() }
    }
    func prepareForSignOut() {
        if let local { local.prepareForSignOut() }
        else { openAI?.prepareForSignOut() }
    }
}
