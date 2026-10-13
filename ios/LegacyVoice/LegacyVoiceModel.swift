import ActivityKit
import AVFoundation
import Foundation
import SwiftUI
import WebRTC
import WidgetKit

@MainActor
final class OpenAILiveVoiceModel: ObservableObject {
    @Published var phase: VoicePhase = .ready {
        didSet {
            guard phase != oldValue else { return }
            let current = phase.rawValue
            let sessionGeneration = generation
            guard let scope = diagnosticOwnerScope else { return }
            Task {
                guard generation == sessionGeneration else { return }
                await api.recordDiagnostic("voice", "state_changed", details: ["phase": .text(current)], ownerScope: scope)
            }
        }
    }
    @Published var muted = false
    @Published var mutePending = false
    @Published var level = 0.12
    @Published var transcript: [VoiceLine] = []
    @Published var error: String?
    @Published var remainingSeconds: Int?

    private let api: CharmAPI
    private var diagnosticOwnerScope: Int?
    private lazy var factory = RTCPeerConnectionFactory()
    private var peer: RTCPeerConnection?
    private var microphone: RTCAudioTrack?
    private var events: PeerEvents?
    private var dataChannel: RTCDataChannel?
    private var closePath: String?
    private var arabic = false
    private var generation = 0
    private var ending = false
    private var serverClosed = false
    private var gathering: CheckedContinuation<Void, Never>?
    private var gatheringTimeoutTask: Task<Void, Never>?
    private var serverCloseContinuation: CheckedContinuation<Void, Never>?
    private var serverCloseTimeoutTask: Task<Void, Never>?
    private var routeObserver: NSObjectProtocol?
    private var interruptionObservers: [NSObjectProtocol] = []
    private var ownsAudioActivation = false
    private var durationTask: Task<Void, Never>?
    private var connectionTask: Task<Void, Never>?
    private var disconnectionTask: Task<Void, Never>?
    private var meterTask: Task<Void, Never>?
    private var muteTimeoutTask: Task<Void, Never>?
    private var speechTask: Task<Void, Never>?
    private var pendingMute: (id: String, target: Bool)?
    private var microphoneFailureClosing = false
    private var sessionStarted = false
    private var reasoningReady = false
    private var pendingAnnouncement: String?
    private var thinkingIds = Set<String>()
    private var activity: Activity<CharmVoiceAttributes>?
    private var activityId: String?
    private var eventSequence = 0

    init(api: CharmAPI) {
        self.api = api
        // WebRTC reconfigures AVAudioSession when its audio unit starts. Set
        // the default route on WebRTC's own configuration as well as below.
        let rtcAudio = RTCAudioSessionConfiguration.webRTC()
        rtcAudio.category = AVAudioSession.Category.playAndRecord.rawValue
        rtcAudio.mode = AVAudioSession.Mode.voiceChat.rawValue
        rtcAudio.categoryOptions = [.defaultToSpeaker, .allowBluetoothHFP]
        RTCAudioSessionConfiguration.setWebRTC(rtcAudio)
        CharmVoiceActionBridge.handler = { [weak self] action, id in
            guard let self, id == self.activityId, self.active else { return false }
            if action == "mute" { self.toggleMute() }
            if action == "end" { await self.end() }
            return true
        }
    }

    static func addLiveAudioTrack(_ track: RTCAudioTrack, to connection: RTCPeerConnection) throws {
        track.isEnabled = false // Capture starts only after the server observer is attached.
        let configuration = RTCRtpTransceiverInit()
        configuration.direction = .sendRecv
        configuration.streamIds = ["charm"]
        guard let media = connection.addTransceiver(with: track, init: configuration),
              let output = media.receiver.track as? RTCAudioTrack else {
            throw CharmError.message("Could not prepare live voice audio.")
        }
        // GPT Live's streamed audio uses the same voice-processing path as input.
        output.isEnabled = true
    }

    // Prepare WebRTC after sign-in so the first voice tap does not also have
    // to construct its audio and peer-connection factory.
    func prewarm() {
        _ = factory
    }

    var active: Bool {
        switch phase {
        case .connecting, .listening, .thinking, .speaking: true
        case .ready, .error: false
        }
    }

    func refreshUsage(arabic: Bool) async {
        if let usage = try? await api.voiceUsage(arabic: arabic),
           let allowance = usage["allowance"] as? [String: Any] {
            remainingSeconds = allowance["remaining_seconds"] as? Int
        }
    }

    private func setPhase(_ value: VoicePhase) {
        guard phase != value else { return }
        phase = value
        Task { await updateActivity() }
    }

    func start(arabic: Bool, announcement: String? = nil) async {
        guard !active, !ending else { return }
        pendingAnnouncement = announcement
        generation += 1
        let current = generation
        error = nil
        transcript.removeAll()
        thinkingIds.removeAll()
        muted = false
        mutePending = false
        pendingMute = nil
        microphoneFailureClosing = false
        sessionStarted = false
        reasoningReady = false
        level = 0.12
        serverClosed = false
        self.arabic = arabic
        setPhase(.connecting)
        do {
            let scope = await api.diagnosticOwnerScope()
            guard current == generation else { return }
            diagnosticOwnerScope = scope
            await api.recordDiagnostic("voice", "state_changed", details: ["phase": .text("connecting")], ownerScope: scope)
            guard current == generation else { return }
            let permission = await withCheckedContinuation { continuation in
                AVAudioApplication.requestRecordPermission { value in
                    continuation.resume(returning: value)
                }
            }
            guard current == generation else { return }
            guard permission else {
                throw CharmError.message("Allow microphone access in iPhone Settings.")
            }
            try activateAudioSession()
            observeAudioRoute()
            preferSpeakerIfUsingReceiver()

            let configuration = RTCConfiguration()
            configuration.iceServers = []
            configuration.sdpSemantics = .unifiedPlan
            let constraints = RTCMediaConstraints(
                mandatoryConstraints: nil, optionalConstraints: nil
            )
            let eventBridge = PeerEvents()
            eventBridge.owner = self
            guard let connection = factory.peerConnection(
                with: configuration, constraints: constraints, delegate: eventBridge
            ) else {
                throw CharmError.message("Could not create the voice connection.")
            }
            events = eventBridge
            peer = connection
            let source = factory.audioSource(with: constraints)
            let track = factory.audioTrack(with: source, trackId: "charm-microphone")
            microphone = track
            try Self.addLiveAudioTrack(track, to: connection)
            let channelConfiguration = RTCDataChannelConfiguration()
            guard let channel = connection.dataChannel(
                forLabel: "oai-events", configuration: channelConfiguration
            ) else {
                throw CharmError.message("Could not open the voice channel.")
            }
            dataChannel = channel
            channel.delegate = eventBridge

            let offer = try await withCheckedThrowingContinuation {
                (continuation: CheckedContinuation<RTCSessionDescription, Error>) in
                connection.offer(for: RTCMediaConstraints(
                    mandatoryConstraints: nil,
                    optionalConstraints: nil
                )) { value, error in
                    if let error { continuation.resume(throwing: error) }
                    else if let value { continuation.resume(returning: value) }
                    else { continuation.resume(throwing: CharmError.message("Empty audio offer.")) }
                }
            }
            guard current == generation else { return }
            try await withCheckedThrowingContinuation {
                (continuation: CheckedContinuation<Void, Error>) in
                connection.setLocalDescription(offer) { error in
                    if let error { continuation.resume(throwing: error) }
                    else { continuation.resume() }
                }
            }
            guard current == generation else { return }
            if connection.iceGatheringState != .complete {
                await withCheckedContinuation { continuation in
                    gathering = continuation
                    gatheringTimeoutTask = Task { [weak self] in
                        try? await Task.sleep(for: .seconds(10))
                        guard !Task.isCancelled else { return }
                        self?.finishGathering()
                    }
                }
            }
            guard current == generation else { return }
            guard connection.iceGatheringState == .complete else {
                throw CharmError.message("Timed out preparing the voice connection. Check your network and try again.")
            }
            guard let sdp = connection.localDescription?.sdp, !sdp.isEmpty else {
                throw CharmError.message("The audio offer was empty.")
            }
            let response = try await api.openVoice(sdp: sdp, arabic: arabic)
            guard current == generation else {
                if let path = response["close_url"] as? String {
                    await api.closeVoice(path: path)
                }
                return
            }
            closePath = response["close_url"] as? String
            guard response["output_mode"] as? String == "gpt_live",
                  let readyPath = response["ready_url"] as? String,
                  let transport = response["transport"] as? [String: Any],
                  transport["type"] as? String == "webrtc",
                  let answer = transport["sdp"] as? String else {
                throw CharmError.message("The voice answer was invalid.")
            }
            closePath = response["close_url"] as? String
            if let allowance = response["allowance"] as? [String: Any] {
                remainingSeconds = allowance["remaining_seconds"] as? Int
            }
            try await withCheckedThrowingContinuation {
                (continuation: CheckedContinuation<Void, Error>) in
                connection.setRemoteDescription(
                    RTCSessionDescription(type: .answer, sdp: answer)
                ) { error in
                    if let error { continuation.resume(throwing: error) }
                    else { continuation.resume() }
                }
            }
            guard current == generation else { return }
            try await api.waitForVoiceReasoning(path: readyPath)
            guard current == generation else { return }
            reasoningReady = true
            if sessionStarted { finishSessionStart() }
            preferSpeakerIfUsingReceiver()
            startAudioMeter(connection: connection, generation: current)
            connectionTask = Task {
                try? await Task.sleep(for: .seconds(20))
                guard current == generation, phase == .connecting else { return }
                error = "Voice connection timed out. Please try again."
                await end(preserveError: true)
            }
            if let seconds = response["max_duration_seconds"] as? Int, seconds > 0 {
                durationTask = Task {
                    try? await Task.sleep(for: .seconds(seconds))
                    if current == generation { await end() }
                }
            }
            await startActivity(generation: current)
        } catch {
            guard current == generation else { return }
            self.error = error.localizedDescription
            setPhase(.error)
            await end(preserveError: true)
            stopObservingAudioRoute()
            deactivateAudioSession()
        }
    }

    fileprivate func finishGathering() {
        gatheringTimeoutTask?.cancel()
        gatheringTimeoutTask = nil
        gathering?.resume()
        gathering = nil
    }

    fileprivate func iceGatheringChanged(_ connection: RTCPeerConnection,
                                         state: RTCIceGatheringState) {
        guard peer === connection, state == .complete else { return }
        finishGathering()
    }

    fileprivate func iceConnectionChanged(_ connection: RTCPeerConnection,
                                          state: RTCIceConnectionState) {
        guard peer === connection else { return }
        if state == .connected || state == .completed {
            disconnectionTask?.cancel()
            disconnectionTask = nil
            preferSpeakerIfUsingReceiver()
        } else if state == .disconnected {
            guard active, !ending, !serverClosed else { return }
            disconnectionTask?.cancel()
            let current = generation
            disconnectionTask = Task {
                try? await Task.sleep(for: .seconds(6))
                guard !Task.isCancelled, generation == current,
                      peer === connection,
                      connection.iceConnectionState == .disconnected else { return }
                error = "Voice connection was interrupted. Please try again."
                await end(preserveError: true)
            }
        } else if state == .failed || state == .closed {
            guard active, !ending, !serverClosed else { return }
            let current = generation
            error = "Connection lost. Please try again."
            Task { if generation == current { await end(preserveError: true) } }
        }
    }

    fileprivate func channelChanged(_ channel: RTCDataChannel) {
        guard dataChannel === channel, channel.readyState == .closed,
              active, !ending, !serverClosed else { return }
        let current = generation
        error = "Voice connection closed. Please try again."
        Task { if generation == current { await end(preserveError: true) } }
    }

    private func observeAudioRoute() {
        stopObservingAudioRoute()
        let current = generation
        routeObserver = NotificationCenter.default.addObserver(
            forName: AVAudioSession.routeChangeNotification,
            object: nil,
            queue: nil
        ) { [weak self] _ in
            Task { @MainActor [weak self] in
                guard let self, current == self.generation, self.active, !self.ending else { return }
                self.preferSpeakerIfUsingReceiver()
            }
        }
        for name in [AVAudioSession.interruptionNotification, AVAudioSession.mediaServicesWereResetNotification] {
            interruptionObservers.append(NotificationCenter.default.addObserver(forName: name, object: nil, queue: nil) { [weak self] notification in
                let reset = notification.name == AVAudioSession.mediaServicesWereResetNotification
                let began = (notification.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt) == AVAudioSession.InterruptionType.began.rawValue
                guard reset || began else { return }
                Task { @MainActor [weak self] in
                    guard let self, current == self.generation else { return }
                    await self.audioInterrupted(mediaServicesReset: reset)
                }
            })
        }
    }

    private func stopObservingAudioRoute() {
        if let routeObserver {
            NotificationCenter.default.removeObserver(routeObserver)
            self.routeObserver = nil
        }
        interruptionObservers.forEach { NotificationCenter.default.removeObserver($0) }
        interruptionObservers.removeAll()
    }

    func audioInterrupted(mediaServicesReset: Bool = false) async {
        guard active, !ending else { return }
        let current = generation
        microphone?.isEnabled = false
        if let scope = diagnosticOwnerScope {
            Task { await api.recordDiagnostic("audio", "interrupted", code: "audio_interruption", ownerScope: scope) }
        }
        error = arabic ? "توقفت المحادثة بسبب مقاطعة الصوت. اضغط ابدأ التحدث لإعادة الاتصال."
                       : "Voice was interrupted. Tap Start voice to reconnect."
        await end(preserveError: true)
        if mediaServicesReset, !active, generation == current + 1 { factory = RTCPeerConnectionFactory() }
    }

    private func activateAudioSession() throws {
        let audio = RTCAudioSession.sharedInstance()
        audio.lockForConfiguration()
        defer { audio.unlockForConfiguration() }
        try audio.setCategory(.playAndRecord,
                              mode: .voiceChat,
                              options: [.defaultToSpeaker, .allowBluetoothHFP])
        try audio.setActive(true)
        ownsAudioActivation = true
    }

    private func deactivateAudioSession() {
        guard ownsAudioActivation else { return }
        ownsAudioActivation = false
        let audio = RTCAudioSession.sharedInstance()
        audio.lockForConfiguration()
        defer { audio.unlockForConfiguration() }
        try? audio.setActive(false)
    }

    fileprivate func preferSpeakerIfUsingReceiver() {
        let audio = RTCAudioSession.sharedInstance()
        audio.lockForConfiguration()
        defer { audio.unlockForConfiguration() }
        let port = audio.currentRoute.outputs.first?.portType
        let output: String
        switch port {
        case .builtInSpeaker: output = "speaker"
        case .builtInReceiver: output = "receiver"
        case .bluetoothHFP, .bluetoothA2DP, .bluetoothLE: output = "bluetooth"
        case .headphones, .headsetMic: output = "headphones"
        default: output = "other"
        }
        if let scope = diagnosticOwnerScope {
            let current = generation
            Task {
                guard generation == current else { return }
                await api.recordDiagnostic("audio", "state_changed", details: ["output": .text(output)], ownerScope: scope)
            }
        }
        guard audio.currentRoute.outputs.contains(where: { $0.portType == .builtInReceiver }) else {
            return // Preserve a selected Bluetooth or wired audio route.
        }
        try? audio.overrideOutputAudioPort(.speaker)
    }

    private func startAudioMeter(connection: RTCPeerConnection, generation current: Int) {
        meterTask?.cancel()
        meterTask = Task { [weak self, weak connection] in
            while !Task.isCancelled {
                guard let self, let connection, current == self.generation else { return }
                let report = await withCheckedContinuation { continuation in
                    connection.statistics(completionHandler: { result in
                        continuation.resume(returning: result)
                    })
                }
                guard !Task.isCancelled, current == self.generation else { return }
                // WebRTC's local audio source reports an RMS level from 0 to 1.
                // The meter is display-only: audio never leaves this track or
                // gets recorded by the app.
                let measured = report.statistics.values.compactMap { item -> Double? in
                    guard item.type == "media-source",
                          (item.values["kind"] as? String) != "video" else { return nil }
                    return (item.values["audioLevel"] as? NSNumber)?.doubleValue
                }.max()
                let target = self.muted || self.mutePending ? 0.08
                    : measured.map { min(1, max(0.08, sqrt(max(0, min(1, $0))) * 2.6)) }
                        ?? 0.12
                self.level += (target - self.level) * (target > self.level ? 0.55 : 0.18)
                try? await Task.sleep(for: .milliseconds(140))
            }
        }
    }

    fileprivate func received(_ data: Data, on channel: RTCDataChannel) {
        guard dataChannel === channel else { return }
        guard let value = (try? JSONSerialization.jsonObject(with: data))
                as? [String: Any],
              let type = value["type"] as? String else { return }
        if type == "session.closed" {
            serverClosed = true
            finishServerClose()
            if !ending && !microphoneFailureClosing {
                let current = generation
                Task { if generation == current { await end() } }
            }
            return
        }
        guard !ending, !microphoneFailureClosing else { return }
        switch type {
        case "session.started":
            guard !sessionStarted else { return }
            sessionStarted = true
            if reasoningReady { finishSessionStart() }
        case "session.input_transcript.delta":
            error = nil
            appendTranscript(role: "user", value: value)
        case "session.output_transcript.delta":
            error = nil
            appendTranscript(role: "assistant", value: value)
        case "session.input_audio.muted", "session.input_audio.unmuted":
            let acknowledged = type == "session.input_audio.muted"
            if let pendingMute,
               pendingMute.target == acknowledged,
               value["client_event_id"] as? String == pendingMute.id {
                muteTimeoutTask?.cancel()
                muteTimeoutTask = nil
                self.pendingMute = nil
                mutePending = false
                muted = acknowledged
                microphone?.isEnabled = !acknowledged
                error = nil
                Task { await updateActivity() }
            }
        case "session.delegation.created":
            if let delegation = value["delegation"] as? [String: Any],
               delegation["target"] as? String == "responses",
               let id = delegation["id"] as? String {
                thinkingIds.insert(id)
            }
        case "response.event":
            if let nested = value["event"] as? [String: Any],
               let id = (value["delegation_id"] as? String) ??
                   ((nested["response"] as? [String: Any])?["id"] as? String) {
                let kind = nested["type"] as? String
                if kind == "response.created" || kind == "response.in_progress" {
                    thinkingIds.insert(id)
                } else if ["response.completed", "response.failed",
                           "response.incomplete", "response.cancelled"].contains(kind ?? "") {
                    thinkingIds.remove(id)
                }
            }
        case "error":
            let failedId = (value["error"] as? [String: Any])?["client_event_id"] as? String
            if let pendingMute, failedId == pendingMute.id {
                stopAfterUnconfirmedMicrophoneChange()
            } else {
                // A command or moderation error need not close the Live session.
                // Session closure and transport failure are handled separately.
                error = "Voice had a temporary issue. Please try speaking again."
            }
            return
        default:
            break
        }
        if active, phase != .speaking, phase != .connecting {
            setPhase(thinkingIds.isEmpty ? .listening : .thinking)
        }
    }

    private func finishSessionStart() {
        guard sessionStarted, reasoningReady, !ending else { return }
        microphone?.isEnabled = !muted
        connectionTask?.cancel()
        connectionTask = nil
        error = nil
        setPhase(.listening)
        preferSpeakerIfUsingReceiver()
        if let announcement = pendingAnnouncement {
            pendingAnnouncement = nil
            announceInSession(announcement, opening: true)
        }
    }

    func appendTranscript(role: String, value: [String: Any]) {
        guard let text = value["delta"] as? String, !text.isEmpty else { return }
        let delta = String(text.prefix(8192))
        let start = value["start_ms"] as? Int
        let end = value["end_ms"] as? Int
        // Input and output deltas arrive concurrently; an assistant echo is
        // not the end of the independent human caption stream.
        let candidate = role == "user" ? transcript.lastIndex { $0.role == "user" }
                                      : transcript.indices.last
        if let index = candidate, transcript[index].role == role,
           !(start != nil && transcript[index].endMs != nil && start! - transcript[index].endMs! >= 1800) {
            transcript[index].text += delta
            transcript[index].endMs = end
            if transcript[index].text.count > 12000 {
                transcript[index].text = String(transcript[index].text.suffix(12000))
            }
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
                if !Task.isCancelled, generation == current, active {
                    setPhase(thinkingIds.isEmpty ? .listening : .thinking)
                }
            }
        }
    }

    @discardableResult
    private func sendEvent(_ type: String, fields: [String: Any] = [:]) -> String? {
        guard let channel = dataChannel, channel.readyState == .open else { return nil }
        eventSequence += 1
        var value = fields
        value["type"] = type
        let id = "charm_native_\(eventSequence)"
        value["event_id"] = id
        guard let data = try? JSONSerialization.data(withJSONObject: value),
              channel.sendData(RTCDataBuffer(data: data, isBinary: false)) else { return nil }
        return id
    }

    func announce(_ message: String, arabic: Bool) async {
        guard !message.isEmpty else { return }
        if !active {
            await start(arabic: arabic, announcement: message)
        } else if sessionStarted && reasoningReady {
            announceInSession(message, opening: false)
        } else {
            pendingAnnouncement = message
        }
    }

    private func announceInSession(_ message: String, opening: Bool) {
        let bounded = String(message.prefix(160))
        let content: String
        if opening {
            content = arabic
                ? "قل هذا التنبيه للمستخدم بصوتك، ثم استمع لرده: \"\(bounded)\""
                : "Speak this alert to the user first, then listen for a response: \"\(bounded)\""
        } else {
            content = bounded
        }
        sendEvent(opening ? "session.instructions.append" : "session.commentary.append", fields: [
            "delegation_id": NSNull(),
            "content": content
        ])
    }

    private func stopAfterUnconfirmedMicrophoneChange() {
        // An acknowledgment can be lost after the server already changed state.
        // Keep capture off and close the session rather than guessing its state.
        microphone?.isEnabled = false
        muted = true
        microphoneFailureClosing = true
        pendingMute = nil // A late acknowledgment must never re-enable capture.
        mutePending = true // Block another tap until the session is closed.
        muteTimeoutTask?.cancel()
        muteTimeoutTask = nil
        error = arabic
            ? "تعذر تأكيد حالة الميكروفون. توقّف الصوت؛ اضغط ابدأ التحدث لإعادة الاتصال."
            : "Could not confirm the microphone state. Voice stopped; tap Start voice to reconnect."
        let current = generation
        Task { if current == generation { await end(preserveError: true) } }
    }

    func toggleMute() {
        guard active, phase != .connecting, !mutePending else { return }
        let target = !muted
        // Stop local capture until the server confirms either command.
        microphone?.isEnabled = false
        guard let id = sendEvent(target ? "session.input_audio.mute"
                                         : "session.input_audio.unmute") else {
            stopAfterUnconfirmedMicrophoneChange()
            return
        }
        pendingMute = (id, target)
        mutePending = true
        muteTimeoutTask = Task {
            try? await Task.sleep(for: .seconds(6))
            guard !Task.isCancelled, pendingMute?.id == id else { return }
            stopAfterUnconfirmedMicrophoneChange()
        }
    }

    func prepareForSignOut() {
        generation += 1 // Reject any in-flight connection setup or transcript task.
        microphone?.isEnabled = false
        microphoneFailureClosing = true
        pendingMute = nil
        // An idle voice session has nothing to finish. Leaving this pending
        // disables Start voice after the next sign-in.
        mutePending = active || peer != nil || ending
        muteTimeoutTask?.cancel()
        muteTimeoutTask = nil
        transcript.removeAll()
        error = nil
        remainingSeconds = nil
    }

    private func finishServerClose() {
        serverCloseTimeoutTask?.cancel()
        serverCloseTimeoutTask = nil
        let continuation = serverCloseContinuation
        serverCloseContinuation = nil
        continuation?.resume()
    }

    func end(preserveError: Bool = false) async {
        guard !ending, (active || peer != nil) else { return }
        ending = true
        defer { ending = false }
        generation += 1
        microphone?.isEnabled = false
        pendingMute = nil
        mutePending = true
        finishGathering()
        stopObservingAudioRoute()
        connectionTask?.cancel()
        connectionTask = nil
        disconnectionTask?.cancel()
        disconnectionTask = nil
        meterTask?.cancel()
        meterTask = nil
        muteTimeoutTask?.cancel()
        muteTimeoutTask = nil
        durationTask?.cancel()
        durationTask = nil
        speechTask?.cancel()
        speechTask = nil
        if !serverClosed {
            await withCheckedContinuation { continuation in
                serverCloseContinuation = continuation
                if sendEvent("session.close") == nil {
                    finishServerClose()
                } else {
                    // Keep receiving until the server closes, but never hang shutdown.
                    serverCloseTimeoutTask = Task {
                        try? await Task.sleep(for: .seconds(3))
                        guard !Task.isCancelled else { return }
                        finishServerClose()
                    }
                }
            }
        }
        await endActivity()
        let closing = closePath
        closePath = nil
        dataChannel?.delegate = nil
        dataChannel?.close()
        dataChannel = nil
        mutePending = false
        microphone = nil
        peer?.close()
        peer = nil
        events = nil
        muted = false
        sessionStarted = false
        reasoningReady = false
        level = 0.12
        thinkingIds.removeAll()
        deactivateAudioSession()
        setPhase(preserveError ? .error : .ready)
        if let closing { await api.closeVoice(path: closing) }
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

private final class PeerEvents: NSObject, RTCPeerConnectionDelegate, RTCDataChannelDelegate {
    weak var owner: OpenAILiveVoiceModel?

    func peerConnection(_ peerConnection: RTCPeerConnection, didChange stateChanged: RTCSignalingState) {}
    func peerConnection(_ peerConnection: RTCPeerConnection, didAdd stream: RTCMediaStream) {}
    func peerConnection(_ peerConnection: RTCPeerConnection, didRemove stream: RTCMediaStream) {}
    func peerConnectionShouldNegotiate(_ peerConnection: RTCPeerConnection) {}
    func peerConnection(_ peerConnection: RTCPeerConnection, didChange newState: RTCIceConnectionState) {
        Task { @MainActor [weak owner] in
            owner?.iceConnectionChanged(peerConnection, state: newState)
        }
    }
    func peerConnection(_ peerConnection: RTCPeerConnection, didChange newState: RTCIceGatheringState) {
        Task { @MainActor [weak owner] in
            owner?.iceGatheringChanged(peerConnection, state: newState)
        }
    }
    func peerConnection(_ peerConnection: RTCPeerConnection, didGenerate candidate: RTCIceCandidate) {}
    func peerConnection(_ peerConnection: RTCPeerConnection, didRemove candidates: [RTCIceCandidate]) {}
    func peerConnection(_ peerConnection: RTCPeerConnection, didOpen dataChannel: RTCDataChannel) {}
    func dataChannelDidChangeState(_ dataChannel: RTCDataChannel) {
        Task { @MainActor [weak owner] in owner?.channelChanged(dataChannel) }
    }
    func dataChannel(_ dataChannel: RTCDataChannel, didReceiveMessageWith buffer: RTCDataBuffer) {
        guard !buffer.isBinary else { return }
        Task { @MainActor [weak owner] in
            owner?.received(buffer.data, on: dataChannel)
        }
    }
}
