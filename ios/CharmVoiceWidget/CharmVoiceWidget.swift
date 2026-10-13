import ActivityKit
import SwiftUI
import WidgetKit
import UIKit

private let charmRose = Color(uiColor: UIColor { traits in
    traits.userInterfaceStyle == .light
      ? UIColor(red: 0.58, green: 0.30, blue: 0.22, alpha: 1)
      : UIColor(red: 0.93, green: 0.72, blue: 0.63, alpha: 1)
})
@available(iOS 17.0, *)
private struct CharmGlassAction: ViewModifier {
    var circle = true
    @ViewBuilder func body(content: Content) -> some View {
        if #available(iOS 26.0, *) {
            if circle {
                content.buttonStyle(.glass).buttonBorderShape(.circle)
            } else {
                content.buttonStyle(.glass).buttonBorderShape(.capsule)
            }
        } else {
            content.buttonStyle(.bordered).buttonBorderShape(.capsule)
        }
    }
}

private func voiceStatus(phase: String, muted: Bool) -> String {
    if muted && phase != "speaking" && phase != "thinking" { return "Microphone muted" }
    switch phase {
    case "speaking": return "Charm is speaking"
    case "thinking": return "Charm is thinking"
    case "connecting": return "Connecting"
    default: return "Listening"
    }
}

@available(iOS 17.0, *)
private struct VoiceControls: View {
    let sessionId: String
    let muted: Bool
    var compact = false

    private var size: CGFloat { compact ? 36 : 44 }

    var body: some View {
        HStack(spacing: compact ? 4 : 7) {
            Link(destination: URL(string: "charm://chat")!) {
                Image(systemName: "bubble.left")
                    .font(.system(size: compact ? 15 : 17, weight: .medium))
                    .frame(width: size - 12, height: size - 12)
            }
            .modifier(CharmGlassAction())
            .frame(width: size, height: size)
            .accessibilityLabel("Open chat")

            Button(intent: CharmMuteIntent(sessionId: sessionId)) {
                Image(systemName: muted ? "mic.slash.fill" : "mic.fill")
                    .font(.system(size: compact ? 15 : 17, weight: .semibold))
                    .frame(width: size - 12, height: size - 12)
            }
            .modifier(CharmGlassAction())
            .frame(width: size, height: size)
            .accessibilityLabel(muted ? "Unmute microphone" : "Mute microphone")

            Button(intent: CharmEndIntent(sessionId: sessionId)) {
                Image(systemName: "phone.down.fill")
                    .font(.system(size: compact ? 15 : 17, weight: .semibold))
                    .frame(width: size - 12, height: size - 12)
                    .foregroundStyle(charmRose)
            }
            .modifier(CharmGlassAction())
            .frame(width: size, height: size)
            .accessibilityLabel("End conversation")
        }
    }
}

@available(iOS 17.0, *)
struct CharmVoiceLiveActivity: Widget {
    var body: some WidgetConfiguration {
        ActivityConfiguration(for: CharmVoiceAttributes.self) { context in
            VStack(alignment: .leading, spacing: 11) {
                HStack(spacing: 11) {
                    Image(systemName: "waveform")
                        .font(.system(size: 18, weight: .semibold))
                        .frame(width: 38, height: 38)
                        .foregroundStyle(charmRose)
                        .background(.quaternary, in: Circle())
                        .accessibilityHidden(true)
                    VStack(alignment: .leading, spacing: 2) {
                        Text("Charm")
                            .font(.system(.headline, design: .rounded, weight: .semibold))
                        Text(voiceStatus(phase: context.state.phase,
                                         muted: context.state.muted))
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                    }
                    Spacer(minLength: 4)
                    Text(context.state.startedAt, style: .timer)
                        .font(.caption.monospacedDigit())
                        .foregroundStyle(.secondary)
                }
                HStack(spacing: 8) {
                    Text("Voice conversation")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                    Spacer(minLength: 2)
                    VoiceControls(sessionId: context.attributes.sessionId,
                                  muted: context.state.muted)
                        .fixedSize()
                }
            }
            .padding(.horizontal, 15)
            .padding(.vertical, 12)
            .foregroundStyle(.primary)
            .activityBackgroundTint(nil)
            .activitySystemActionForegroundColor(Color.primary)
            .widgetURL(URL(string: "charm://voice"))
        } dynamicIsland: { context in
            DynamicIsland {
                DynamicIslandExpandedRegion(.leading) {
                    Label("Charm", systemImage: "waveform")
                        .font(.headline)
                        .foregroundStyle(charmRose)
                }
                DynamicIslandExpandedRegion(.trailing) {
                    Text(context.state.startedAt, style: .timer)
                        .font(.caption.monospacedDigit())
                }
                DynamicIslandExpandedRegion(.bottom) {
                    HStack {
                        Text(voiceStatus(phase: context.state.phase, muted: context.state.muted))
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                        Spacer(minLength: 8)
                        VoiceControls(sessionId: context.attributes.sessionId,
                                      muted: context.state.muted)
                    }
                    .padding(.top, 8)
                }
            } compactLeading: {
                Image(systemName: "waveform").foregroundStyle(charmRose)
            } compactTrailing: {
                Image(systemName: context.state.muted ? "mic.slash.fill" : "mic.fill")
                    .foregroundStyle(charmRose)
            } minimal: {
                Image(systemName: "waveform").foregroundStyle(charmRose)
            }
            .widgetURL(URL(string: "charm://voice"))
            .keylineTint(charmRose)
        }
    }
}

@available(iOS 17.0, *)
private struct VoiceEntry: TimelineEntry {
    var date: Date
    var sessionId: String?
    var muted: Bool
    var phase: String
    var startedAt: Date?
}

@available(iOS 17.0, *)
private struct VoiceProvider: TimelineProvider {
    func placeholder(in context: Context) -> VoiceEntry {
        VoiceEntry(date: Date(), sessionId: nil, muted: false,
                   phase: "ready", startedAt: nil)
    }

    func getSnapshot(in context: Context, completion: @escaping (VoiceEntry) -> Void) {
        completion(current())
    }

    func getTimeline(in context: Context, completion: @escaping (Timeline<VoiceEntry>) -> Void) {
        completion(Timeline(entries: [current()], policy: .never))
    }

    private func current() -> VoiceEntry {
        let active = Activity<CharmVoiceAttributes>.activities.first {
            $0.activityState == .active
        }
        return VoiceEntry(date: Date(), sessionId: active?.attributes.sessionId,
                          muted: active?.content.state.muted ?? false,
                          phase: active?.content.state.phase ?? "ready",
                          startedAt: active?.content.state.startedAt)
    }
}

@available(iOS 17.0, *)
private struct VoiceWidgetView: View {
    let entry: VoiceEntry
    @Environment(\.widgetFamily) private var family

    private var status: String {
        guard entry.sessionId != nil else { return "Ready to talk" }
        return voiceStatus(phase: entry.phase, muted: entry.muted)
    }

    @ViewBuilder
    var body: some View {
        switch family {
        case .accessoryCircular:
            if let id = entry.sessionId {
                Button(intent: CharmMuteIntent(sessionId: id)) {
                    ZStack {
                        AccessoryWidgetBackground()
                        Image(systemName: entry.muted ? "mic.slash.fill" : "mic.fill")
                            .font(.title2)
                    }
                }
                .buttonStyle(.plain)
                .accessibilityLabel(entry.muted ? "Unmute microphone" : "Mute microphone")
            } else {
                Link(destination: URL(string: "charm://voice?action=start")!) {
                    ZStack {
                        AccessoryWidgetBackground()
                        Image(systemName: "waveform").font(.title2)
                    }
                }
                .accessibilityLabel("Start voice conversation")
            }
        case .accessoryRectangular:
            HStack(spacing: 5) {
                VStack(alignment: .leading, spacing: 2) {
                    Label("Charm", systemImage: "waveform")
                        .font(.headline)
                    Text(status).font(.caption).lineLimit(1)
                }
                Spacer(minLength: 2)
                if let id = entry.sessionId {
                    Button(intent: CharmMuteIntent(sessionId: id)) {
                        Image(systemName: entry.muted ? "mic.slash.fill" : "mic.fill")
                            .font(.system(size: 15, weight: .semibold))
                            .frame(width: 28, height: 32)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel(entry.muted ? "Unmute microphone" : "Mute microphone")
                    Button(intent: CharmEndIntent(sessionId: id)) {
                        Image(systemName: "phone.down.fill")
                            .font(.system(size: 15, weight: .semibold))
                            .frame(width: 28, height: 32)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("End voice conversation")
                } else {
                    Link(destination: URL(string: "charm://voice?action=start")!) {
                        Image(systemName: "mic.fill")
                            .font(.system(size: 15, weight: .semibold))
                            .frame(width: 28, height: 32)
                    }
                    .accessibilityLabel("Start voice conversation")
                }
            }
            .widgetURL(URL(string: "charm://voice"))
        case .accessoryInline:
            Label(entry.sessionId == nil ? "Charm ready" : status,
                  systemImage: "waveform")
                .widgetURL(URL(string: "charm://voice"))
        default:
            systemWidget
        }
    }

    private var systemWidget: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                Image(systemName: "waveform")
                    .font(.system(size: 15, weight: .semibold))
                    .foregroundStyle(charmRose)
                    .frame(width: 32, height: 32)
                    .background(.quaternary, in: Circle())
                Text("Charm")
                    .font(.system(.headline, design: .rounded, weight: .semibold))
                Spacer(minLength: 0)
            }
            Text(status)
                .font(.subheadline)
                .foregroundStyle(.secondary)
                .lineLimit(1)
            if let startedAt = entry.startedAt {
                Text(startedAt, style: .timer)
                    .font(.caption.monospacedDigit())
                    .foregroundStyle(.secondary)
            }
            Spacer(minLength: 0)
            if let id = entry.sessionId {
                VoiceControls(sessionId: id, muted: entry.muted,
                              compact: family == .systemSmall)
            } else {
                Link(destination: URL(string: "charm://voice?action=start")!) {
                    Label("Start voice", systemImage: "mic.fill")
                        .font(.caption)
                }
                .modifier(CharmGlassAction(circle: false))
                .accessibilityLabel("Start voice conversation")
            }
        }
        .padding(16)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .containerBackground(Color(uiColor: .secondarySystemBackground), for: .widget)
        .foregroundStyle(.primary)
        .widgetURL(URL(string: "charm://voice"))
    }
}

@available(iOS 17.0, *)
struct CharmVoiceHomeWidget: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: "CharmVoiceHome", provider: VoiceProvider()) { entry in
            VoiceWidgetView(entry: entry)
        }
        .configurationDisplayName("Charm voice")
        .description("Start a voice conversation, mute or unmute your microphone, or end the call.")
        .supportedFamilies([.systemSmall, .systemMedium, .systemLarge,
                            .accessoryCircular, .accessoryRectangular, .accessoryInline])
    }
}

@main
@available(iOS 17.0, *)
struct CharmWidgets: WidgetBundle {
    var body: some Widget {
        CharmVoiceHomeWidget()
        CharmVoiceLiveActivity()
    }
}
