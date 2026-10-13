import ActivityKit
import SwiftUI

@main
struct CharmAgentApp: App {
    @StateObject private var model: AppModel

    private var previewSystems: Bool {
        #if DEBUG
        ProcessInfo.processInfo.arguments.contains("--charm-preview-systems")
        #else
        false
        #endif
    }

    init() {
        #if DEBUG
        let appModel: AppModel
        if ProcessInfo.processInfo.arguments.contains("--charm-preview-home-assistant-network") {
            appModel = AppModel(api: CharmAPI(origin: URL(string: "http://127.0.0.1:19084")!))
        } else if ProcessInfo.processInfo.arguments.contains("--charm-preview-network-stream") {
            appModel = AppModel(api: CharmAPI(
                origin: URL(string: "http://127.0.0.1:19083")!
            ))
        } else {
            appModel = AppModel()
        }
        #else
        let appModel = AppModel()
        #endif
        #if DEBUG
        if ProcessInfo.processInfo.arguments.contains("--charm-preview-home") ||
           ProcessInfo.processInfo.arguments.contains("--charm-preview-settings") ||
           ProcessInfo.processInfo.arguments.contains("--charm-preview-systems") ||
           ProcessInfo.processInfo.arguments.contains("--charm-preview-home-assistant-network") ||
           ProcessInfo.processInfo.arguments.contains("--charm-preview-thread") ||
           ProcessInfo.processInfo.arguments.contains("--charm-preview-empty-chat") ||
           ProcessInfo.processInfo.arguments.contains("--charm-preview-network-stream") ||
           ProcessInfo.processInfo.arguments.contains("--charm-preview-chat-scroll") ||
           ProcessInfo.processInfo.arguments.contains("--charm-preview-live-activity") {
            appModel.signedIn = true
            appModel.checkingSession = false
            appModel.accountName = "preview@charmtechnology.net"
        }
        if ProcessInfo.processInfo.arguments.contains("--charm-preview-home-assistant-network") {
            // This fixture exercises the actual login and mobile controller
            // registration contract before exposing the authenticated app.
            appModel.signedIn = false
            appModel.checkingSession = true
            appModel.accountName = ""
        }
        if ProcessInfo.processInfo.arguments.contains("--charm-preview-auth") {
            appModel.checkingSession = false
        }
        if ProcessInfo.processInfo.arguments.contains("--charm-preview-history") {
            appModel.chat.recent = [ConversationItem(
                id: "preview-chat", title: "Evening lights", path: "/preview-chat/"
            )]
        }
        if ProcessInfo.processInfo.arguments.contains("--charm-preview-thread") {
            appModel.chat.lines = [
                ChatLine(role: "user", text: "Help me plan a warmer evening lighting scene."),
                ChatLine(role: "assistant", text: "Start with soft, warm lamps near seating. Dim overhead lights and leave a little light on the paths you use. Once your home system is connected, we can turn that into a scene.")
            ]
        }
        if ProcessInfo.processInfo.arguments.contains("--charm-preview-chat-scroll") {
            appModel.chat.lines = (1...8).flatMap { index in
                [ChatLine(role: "user", text: "Earlier question \(index)"),
                 ChatLine(role: "assistant", text: "Earlier answer \(index) with a few lines of context about this home and its rooms.")]
            }
        }
        if ProcessInfo.processInfo.arguments.contains("--charm-preview-dark") {
            appModel.appearance = .dark
        }
        if ProcessInfo.processInfo.arguments.contains("--charm-preview-light") {
            appModel.appearance = .light
        }
        if ProcessInfo.processInfo.arguments.contains("--charm-preview-arabic") {
            appModel.arabic = true
        }
        if ProcessInfo.processInfo.arguments.contains("--charm-preview-english") {
            appModel.arabic = false
        }
        if ProcessInfo.processInfo.arguments.contains("--charm-preview-voice-transition") {
            appModel.signedIn = true
            appModel.checkingSession = false
            Task { @MainActor in
                try? await Task.sleep(for: .seconds(1))
                appModel.voice.phase = .listening
            }
        }
        if ProcessInfo.processInfo.arguments.contains("--charm-preview-live-activity") {
            Task { @MainActor in
                try? await Task.sleep(for: .seconds(1))
                _ = try? Activity<CharmVoiceAttributes>.request(
                    attributes: CharmVoiceAttributes(sessionId: "preview-live-activity"),
                    content: ActivityContent(
                        state: .init(muted: false, phase: "listening", startedAt: Date()),
                        staleDate: nil
                    ),
                    pushType: nil
                )
            }
        }
        #endif
        _model = StateObject(wrappedValue: appModel)
    }

    var body: some Scene {
        WindowGroup {
            CharmRootView(model: model, previewSystems: previewSystems)
        }
    }
}

private struct CharmRootView: View {
    @ObservedObject var model: AppModel
    @Environment(\.scenePhase) private var scenePhase
    let previewSystems: Bool

    var body: some View {
        Group {
            if previewSystems {
                NavigationStack { SystemsSettingsView(model: model) }
            } else if model.signedIn {
                HomeView(model: model)
            } else if model.checkingSession {
                ProgressView(model.arabic ? "جارٍ التحقق من جلستك…" : "Checking your session…")
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else if let error = model.sessionRestoreError {
                VStack(spacing: 18) {
                    Text(model.arabic ? "تعذر التحقق من جلستك" : "Could not check your session")
                        .font(.title2.weight(.semibold))
                    Text(error)
                        .multilineTextAlignment(.center)
                        .foregroundStyle(.secondary)
                    Button(model.arabic ? "حاول مجدداً" : "Try again") {
                        model.retrySessionRestore()
                    }
                        .buttonStyle(.borderedProminent)
                    Button(model.arabic ? "تسجيل الدخول بدلاً من ذلك" : "Sign in instead") {
                        model.sessionRestoreError = nil
                    }
                }
                .padding(32)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                AuthView(model: model)
            }
        }
        .overlay(alignment: .top) {
            if model.signedIn, let notice = model.automationBanner {
                HStack(spacing: 12) {
                    Image(systemName: "bell.fill")
                    Text(notice).font(.subheadline.weight(.medium))
                    Spacer(minLength: 0)
                    Button {
                        model.dismissAutomationBanner()
                    } label: {
                        Image(systemName: "xmark")
                    }
                    .accessibilityLabel("Dismiss alert")
                }
                .padding(16)
                .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 20))
                .shadow(radius: 10, y: 4)
                .padding(.horizontal, 20)
                .padding(.top, 8)
                .transition(.move(edge: .top).combined(with: .opacity))
            }
        }
        .animation(.smooth(duration: 0.25), value: model.automationBanner)
        .task {
            #if DEBUG
            if ProcessInfo.processInfo.arguments.contains("--charm-preview-home-assistant-network") {
                guard model.checkingSession && !model.signedIn else { return }
                do {
                    let email = ProcessInfo.processInfo.environment["CHARM_HA_FIXTURE_ACCOUNT"] ?? "fixture@charm.invalid"
                    try await model.api.login(email: email, password: "fixture-app-password")
                    if ProcessInfo.processInfo.arguments.contains("--charm-preview-home-assistant-mismatched-installation") {
                        // Reproduce a reinstall: a controller credential remains
                        // while the installation identifier has changed.
                        UserDefaults.standard.set(UUID().uuidString, forKey: "charm.matter.installation-id")
                    }
                    model.accountName = email
                    model.homeAssistant.selectAccount(email)
                    model.signedIn = true
                } catch {
                    model.sessionRestoreError = error.localizedDescription
                }
                model.checkingSession = false
                return
            }
            #endif
            if !previewSystems { await model.discardOrphanedVoiceActivities() }
            if model.checkingSession && !model.signedIn && !previewSystems {
                await model.restoreSession()
            }
        }
        .onOpenURL { model.handleWidgetURL($0) }
        .onChange(of: scenePhase) { old, new in
            if old != .active && new == .active {
                model.resumeMatterAfterBackground()
                model.homeAssistant.resumeAfterBackground()
            }
        }
        .preferredColorScheme(model.appearance.colorScheme)
        .tint(Color.primary)
        .alert("Charm", isPresented: Binding(
            get: { model.alert != nil },
            set: { if !$0 { model.alert = nil } }
        )) {
            Button("OK", role: .cancel) { model.alert = nil }
        } message: {
            Text(model.alert ?? "")
        }
    }
}
