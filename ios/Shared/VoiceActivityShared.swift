import ActivityKit
import AppIntents
import Foundation
import WidgetKit

@available(iOS 17.0, *)
struct CharmVoiceAttributes: ActivityAttributes {
    struct ContentState: Codable, Hashable {
        var muted: Bool
        var phase: String
        var startedAt: Date
    }

    var sessionId: String
}

// LiveActivityIntent executes in the app process. The active WebRTC session
// remains the single authority for changing the microphone or ending.
@MainActor
@available(iOS 17.0, *)
enum CharmVoiceActionBridge {
    static var handler: (@MainActor (String, String) async -> Bool)?

    static func retireStaleSession(_ sessionId: String) async {
        for activity in Activity<CharmVoiceAttributes>.activities
        where activity.attributes.sessionId == sessionId {
            await activity.end(nil, dismissalPolicy: .immediate)
        }
        WidgetCenter.shared.reloadTimelines(ofKind: "CharmVoiceHome")
    }
}

@available(iOS 17.0, *)
struct CharmMuteIntent: LiveActivityIntent {
    static var title: LocalizedStringResource = "Mute or unmute Charm"
    static var openAppWhenRun: Bool = false

    @Parameter(title: "Session") var sessionId: String
    init() {}
    init(sessionId: String) { self.sessionId = sessionId }

    func perform() async throws -> some IntentResult {
        let handled = await CharmVoiceActionBridge.handler?("mute", sessionId) ?? false
        if !handled { await CharmVoiceActionBridge.retireStaleSession(sessionId) }
        return .result()
    }
}

@available(iOS 17.0, *)
struct CharmEndIntent: LiveActivityIntent {
    static var title: LocalizedStringResource = "End Charm conversation"
    static var openAppWhenRun: Bool = false

    @Parameter(title: "Session") var sessionId: String
    init() {}
    init(sessionId: String) { self.sessionId = sessionId }

    func perform() async throws -> some IntentResult {
        let handled = await CharmVoiceActionBridge.handler?("end", sessionId) ?? false
        if !handled { await CharmVoiceActionBridge.retireStaleSession(sessionId) }
        return .result()
    }
}
