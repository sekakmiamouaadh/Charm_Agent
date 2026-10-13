import ActivityKit
import Foundation
import SwiftUI
import UIKit
import UserNotifications
import WidgetKit

private final class AutomationNotificationHandler: NSObject, UNUserNotificationCenterDelegate {
    static let shared = AutomationNotificationHandler()
    private var onOpen: (@MainActor (UUID) -> Void)?
    private var pendingOpens = [UUID]()
    private var mayQueueOpen = true

    @MainActor func install(_ handler: @escaping @MainActor (UUID) -> Void) {
        onOpen = handler
        mayQueueOpen = true
        let queued = pendingOpens
        pendingOpens.removeAll()
        for id in queued { handler(id) }
    }

    @MainActor func clearForSignOut() {
        onOpen = nil
        pendingOpens.removeAll()
        mayQueueOpen = false
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter,
                                willPresent notification: UNNotification,
                                withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void) {
        completionHandler([.banner, .list, .sound])
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter,
                                didReceive response: UNNotificationResponse,
                                withCompletionHandler completionHandler: @escaping () -> Void) {
        if let id = UUID(uuidString: response.notification.request.identifier) {
            Task { @MainActor in
                if let onOpen = self.onOpen { onOpen(id) }
                else if self.mayQueueOpen { self.pendingOpens.append(id) }
            }
        }
        completionHandler()
    }
}

enum CharmAppearance: String, CaseIterable {
    case system, light, dark

    var colorScheme: ColorScheme? {
        switch self {
        case .system: nil
        case .light: .light
        case .dark: .dark
        }
    }
}

@MainActor
final class AppModel: ObservableObject {
    let api: CharmAPI

    init(api: CharmAPI = CharmAPI()) {
        self.api = api
        appearance = CharmAppearance(rawValue: UserDefaults.standard.string(
            forKey: "charm.app.appearance") ?? "") ?? .light
        UNUserNotificationCenter.current().delegate = AutomationNotificationHandler.shared
    }
    @Published var signedIn = false
    @Published var checkingSession = true
    @Published var sessionRestoreError: String?
    @Published var appearance: CharmAppearance

    func setAppearance(_ value: CharmAppearance) {
        appearance = value
        UserDefaults.standard.set(value.rawValue, forKey: "charm.app.appearance")
    }

    func toggleAppearance(from colorScheme: ColorScheme) {
        setAppearance(colorScheme == .light ? .dark : .light)
    }
    @Published var arabic = UserDefaults.standard.bool(forKey: "charm.app.arabic") {
        didSet { UserDefaults.standard.set(arabic, forKey: "charm.app.arabic") }
    }
    @Published var busy = false
    @Published var alert: String?
    @Published var automationBanner: String?
    @Published var automationVoicePresentationToken: UUID?
    @Published var verificationEmail: String?
    @Published var accountName = ""
    private var pendingWidgetVoiceStart = false
    private var matterBridgeTask: Task<Void, Never>?
    private var matterRefreshTask: Task<Void, Never>?
    private var automationFeedTask: Task<Void, Never>?
    private var automationVoiceTask: Task<Void, Never>?
    private var automationVoiceSessionOwned = false
    private var automationVoiceGeneration = 0
    private var accountGeneration = 0
    private var handledAutomationEvents = Set<UUID>()
    private var pendingAutomationNotificationReceipts = Set<UUID>()
    private var automationBannerEvents = [UUID]()
    private var automationFeedCursor: String?

    lazy var chat = ChatModel(api: api)
    lazy var voice = VoiceModel(api: api, engine: .openAILive)
    lazy var matter = MatterLightController()
    lazy var homeAssistant = HomeAssistantController(api: api)

    static func isWidgetVoiceStartURL(_ url: URL) -> Bool {
        guard url.scheme == "charm", url.host == "voice" else { return false }
        return URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems?
            .contains { $0.name == "action" && $0.value == "start" } == true
    }

    func handleWidgetURL(_ url: URL) {
        guard Self.isWidgetVoiceStartURL(url) else { return }
        pendingWidgetVoiceStart = true
        if signedIn { Task { await startPendingWidgetVoice() } }
    }

    private func startPendingWidgetVoice() async {
        guard signedIn, pendingWidgetVoiceStart else { return }
        pendingWidgetVoiceStart = false
        await voice.start(arabic: arabic)
    }

    func discardOrphanedVoiceActivities() async {
        guard !voice.active else { return }
        let activities = Activity<CharmVoiceAttributes>.activities
        guard !activities.isEmpty else { return }
        for activity in activities {
            await activity.end(nil, dismissalPolicy: .immediate)
        }
        WidgetCenter.shared.reloadTimelines(ofKind: "CharmVoiceHome")
    }

    func restoreSession() async {
        guard checkingSession, !signedIn else { return }
        do {
            if let email = try await api.restoreSession() {
                accountGeneration += 1
                accountName = email
                matter.selectAccount(email)
                homeAssistant.selectAccount(email)
                signedIn = true
                Task { _ = try? await api.diagnosticsStatus() }
                startMatterBridge()
                startAutomationFeed()
                prepareAutomationNotifications()
                voice.prewarm()
                await startPendingWidgetVoice()
                await voice.refreshUsage(arabic: arabic)
            }
            sessionRestoreError = nil
        } catch {
            // A network outage is not a sign-out. Keep the saved session so
            // the user can retry without entering their password again.
            sessionRestoreError = error.localizedDescription
        }
        checkingSession = false
    }

    func retrySessionRestore() {
        guard !checkingSession else { return }
        sessionRestoreError = nil
        checkingSession = true
        Task { await restoreSession() }
    }

    func signIn(email: String, password: String) async {
        guard !busy else { return }
        busy = true
        defer { busy = false }
        do {
            await api.selectServer(.charmAccount)
            try await api.login(email: email, password: password)
            clearAccountNotifications()
            accountGeneration += 1
            signedIn = true
            Task { _ = try? await api.diagnosticsStatus() }
            sessionRestoreError = nil
            accountName = email.trimmingCharacters(in: .whitespacesAndNewlines)
            matter.selectAccount(accountName)
            homeAssistant.selectAccount(accountName)
            startMatterBridge()
            startAutomationFeed()
            prepareAutomationNotifications()
            voice.prewarm()
            verificationEmail = nil
            await startPendingWidgetVoice()
            await voice.refreshUsage(arabic: arabic)
        } catch {
            alert = error.localizedDescription
        }
    }

    func signUp(first: String, last: String, email: String,
                password: String, confirmation: String) async {
        guard !busy else { return }
        busy = true
        defer { busy = false }
        do {
            await api.selectServer(.charmAccount)
            try await api.signUp(first: first, last: last, email: email,
                                 password: password, confirmation: confirmation)
            verificationEmail = email
        } catch {
            alert = error.localizedDescription
        }
    }

    func signOut() {
        guard !busy else { return }
        busy = true
        // Hide private state before waiting for voice or network shutdown.
        chat.resetForSignOut()
        voice.prepareForSignOut()
        pendingWidgetVoiceStart = false
        matterBridgeTask?.cancel()
        matterBridgeTask = nil
        matterRefreshTask?.cancel()
        matterRefreshTask = nil
        automationFeedTask?.cancel()
        automationFeedTask = nil
        automationVoiceTask?.cancel()
        automationVoiceTask = nil
        automationVoiceSessionOwned = false
        automationVoiceGeneration += 1
        accountGeneration += 1
        clearAccountNotifications()
        handledAutomationEvents.removeAll()
        pendingAutomationNotificationReceipts.removeAll()
        automationBannerEvents.removeAll()
        automationFeedCursor = nil
        signedIn = false
        matter.selectAccount(nil)
        homeAssistant.selectAccount(nil)
        accountName = ""
        verificationEmail = nil
        alert = nil
        automationBanner = nil
        automationVoicePresentationToken = nil
        Task {
            defer { busy = false }
            // Revocation retries the Keychain delete. Report only its final
            // result, so a temporary Keychain error does not show a false alert.
            try? await api.forgetSavedSession()
            await voice.end()
            do {
                try await api.logout()
            } catch CharmError.serverSignOutUnconfirmed {
                alert = arabic
                    ? "تم تسجيل الخروج من هذا الجهاز، لكن تعذر تأكيد إغلاق جلسة الخادم. قد تبقى نشطة حتى تنتهي صلاحيتها."
                    : "Signed out on this device. Server sign-out could not be confirmed; that session may remain active until it expires."
            } catch {
                alert = error.localizedDescription
            }
        }
    }

    private func startMatterBridge() {
        matterBridgeTask?.cancel()
        matterRefreshTask?.cancel()
        matterBridgeTask = Task { [weak self] in
            guard let generation = self?.accountGeneration else { return }
            while let self, self.signedIn, self.accountGeneration == generation,
                  !Task.isCancelled {
                if UIApplication.shared.applicationState == .active,
                   !self.matter.lights.isEmpty {
                    do {
                        try self.matter.start(account: self.accountName)
                        let commands = try await self.api.syncMatterLights(self.matter.lights)
                        guard self.signedIn, self.accountGeneration == generation,
                              !Task.isCancelled else { break }
                        for command in commands {
                            guard self.signedIn, self.accountGeneration == generation,
                                  !Task.isCancelled else { break }
                            guard self.matter.lights.contains(where: {
                                $0.id == command.nodeID && $0.endpoint == command.endpoint
                            }) else {
                                await self.reportMatterCommand(command, succeeded: false,
                                    error: "This Matter endpoint is not paired on this iPhone.")
                                continue
                            }
                            do {
                                let outcome: MatterCommandOutcome
                                if command.action == "power" {
                                    outcome = try await self.matter.setPower(id: command.nodeID,
                                                                             endpoint: command.endpoint,
                                                                             on: command.value == 1)
                                } else {
                                    outcome = try await self.matter.setBrightness(id: command.nodeID,
                                                                                  endpoint: command.endpoint,
                                                                                  percent: command.value)
                                }
                                guard self.signedIn,
                                      self.accountGeneration == generation,
                                      !Task.isCancelled else { break }
                                let reported = self.matter.lights.first(where: {
                                    $0.id == command.nodeID && $0.endpoint == command.endpoint
                                })
                                let confirmed = reported.map { light in
                                    if command.action == "power" {
                                        return light.reportedAt.map { $0 > outcome.startedAt } == true
                                            && light.isOn == (command.value == 1)
                                    }
                                    return light.brightnessReportedAt.map {
                                        $0 > outcome.startedAt
                                    } == true && light.brightness.map {
                                        abs($0 - command.value) <= 1
                                    } == true
                                } ?? false
                                await self.reportMatterCommand(command, succeeded: true,
                                    confirmed: confirmed, startedAt: outcome.startedAt,
                                    light: confirmed ? reported : nil)
                                if !confirmed {
                                    // Confirm after the acceptance receipt without delaying the
                                    // next bridge poll or the spoken pending result.
                                    Task { [weak self] in
                                        guard let self, self.signedIn,
                                              self.accountGeneration == generation else { return }
                                        await self.matter.refresh(id: command.nodeID)
                                    }
                                }
                            } catch {
                                guard self.signedIn,
                                      self.accountGeneration == generation,
                                      !Task.isCancelled else { break }
                                await self.reportMatterCommand(command, succeeded: false,
                                    error: error.localizedDescription)
                            }
                        }
                    } catch {
                        // Keep local Matter controls available during an API outage.
                    }
                }
                // Check more often while the user is asking Charm to control
                // a device; keep the slower idle cadence for battery life.
                let interval: Duration = self.voice.active || self.chat.busy
                    ? .milliseconds(750) : .seconds(2)
                do { try await Task.sleep(for: interval) }
                catch { break }
            }
        }
        matterRefreshTask = Task { [weak self] in
            guard let generation = self?.accountGeneration else { return }
            while let self, self.signedIn, self.accountGeneration == generation,
                  !Task.isCancelled {
                if UIApplication.shared.applicationState == .active,
                   !self.matter.lights.isEmpty {
                    do {
                        try self.matter.start(account: self.accountName)
                        for nodeID in Set(self.matter.lights.map(\.id)) where !Task.isCancelled {
                            if self.matter.lights.contains(where: {
                                $0.id == nodeID && ($0.reportedAt.map {
                                    Date().timeIntervalSince($0) >= 15
                                } ?? true)
                            }) {
                                await self.matter.refresh(id: nodeID)
                            }
                        }
                    } catch {
                        self.matter.status = error.localizedDescription
                    }
                }
                do { try await Task.sleep(for: .seconds(15)) }
                catch { break }
            }
        }
    }

    private func startAutomationFeed() {
        automationFeedTask?.cancel()
        automationFeedTask = Task { [weak self] in
            guard let generation = self?.accountGeneration else { return }
            while let self, self.signedIn, self.accountGeneration == generation,
                  !Task.isCancelled {
                if UIApplication.shared.applicationState == .active {
                    if !self.pendingAutomationNotificationReceipts.isEmpty {
                        let ids = Array(self.pendingAutomationNotificationReceipts)
                        let sent = (try? await self.api.reportAutomationEventReceipt(
                            ids, stage: "notification_scheduled")) != nil
                        guard self.accountGeneration == generation,
                              !Task.isCancelled else { break }
                        if sent {
                            ids.forEach { self.pendingAutomationNotificationReceipts.remove($0) }
                        }
                    }
                    let page = try? await self.api.pendingAutomationEvents(
                        cursor: self.automationFeedCursor)
                    guard self.accountGeneration == generation,
                          !Task.isCancelled else { break }
                    if let page {
                        let (events, nextCursor) = page
                        self.automationFeedCursor = nextCursor
                        let fresh = events.filter { !self.handledAutomationEvents.contains($0.id) }
                        if !fresh.isEmpty, self.signedIn, !Task.isCancelled {
                            // The API page is capped at three, so advancing
                            // its cursor cannot silently skip unseen alerts.
                            let selected = fresh
                            let announcement = selected.map(\.title).joined(separator: ". ")
                            self.automationBanner = announcement
                            self.automationBannerEvents = selected.map(\.id)
                            for event in selected {
                                guard self.accountGeneration == generation,
                                      !Task.isCancelled else { break }
                                if !event.notificationScheduled,
                                   await self.showSystemAutomationAlert(event) {
                                    guard self.accountGeneration == generation,
                                          !Task.isCancelled else { break }
                                    self.pendingAutomationNotificationReceipts.insert(event.id)
                                }
                                guard self.accountGeneration == generation,
                                      !Task.isCancelled else { break }
                                // The in-app banner was presented, even if
                                // system notifications are unavailable.
                                self.handledAutomationEvents.insert(event.id)
                            }
                            guard self.accountGeneration == generation,
                                  !Task.isCancelled else { break }
                            if !self.pendingAutomationNotificationReceipts.isEmpty {
                                let ids = Array(self.pendingAutomationNotificationReceipts)
                                let sent = (try? await self.api.reportAutomationEventReceipt(
                                    ids, stage: "notification_scheduled")) != nil
                                guard self.accountGeneration == generation,
                                      !Task.isCancelled else { break }
                                if sent {
                                    ids.forEach { self.pendingAutomationNotificationReceipts.remove($0) }
                                }
                            }
                            if self.signedIn, !Task.isCancelled {
                                // Voice providers cap an announcement at 160
                                // characters. Say how many other alerts exist
                                // instead of silently cutting off their text.
                                let first = String(selected[0].title.prefix(100))
                                let spoken = selected.count == 1
                                    ? "\(first). Open Charm for the full alert."
                                    : "\(first). And \(selected.count - 1) more alerts in Charm."
                                await self.speakAutomationAlert(spoken,
                                                               expectedGeneration: generation)
                            }
                            try? await Task.sleep(for: .seconds(8))
                            guard self.accountGeneration == generation,
                                  !Task.isCancelled else { break }
                            if self.automationBanner == announcement {
                                self.automationBanner = nil
                                self.automationBannerEvents.removeAll()
                            }
                        }
                    }
                }
                do { try await Task.sleep(for: .seconds(2)) }
                catch { break }
            }
        }
    }

    private func speakAutomationAlert(_ announcement: String,
                                      expectedGeneration: Int) async {
        guard signedIn, accountGeneration == expectedGeneration else { return }
        let alreadyActive = voice.active
        let wasAutomationSession = automationVoiceSessionOwned && alreadyActive
        automationVoicePresentationToken = UUID()
        await voice.announce(announcement, arabic: arabic)
        // A conversation the user started belongs to the user; alerts must not
        // close it. Only a session opened for this alert gets an idle timer.
        guard (!alreadyActive || wasAutomationSession), signedIn, voice.active,
              accountGeneration == expectedGeneration else { return }
        automationVoiceTask?.cancel()
        automationVoiceSessionOwned = true
        automationVoiceGeneration += 1
        let generation = automationVoiceGeneration
        automationVoiceTask = Task { [weak self] in
            guard let self else { return }
            defer {
                if self.automationVoiceGeneration == generation {
                    self.automationVoiceSessionOwned = false
                    self.automationVoiceTask = nil
                }
            }
            let startedAt = Date()
            var lastActivity = startedAt
            var sawAlertSpeech = self.voice.engine == .localDeepSeek
            var lastTranscript = self.voice.transcript.map { "\($0.id):\($0.text)" }
            while self.signedIn && self.voice.active && !Task.isCancelled &&
                    self.automationVoiceGeneration == generation {
                let phase = self.voice.phase
                let transcript = self.voice.transcript
                let fingerprint = transcript.map { "\($0.id):\($0.text)" }
                if fingerprint != lastTranscript || phase == .speaking || phase == .thinking {
                    lastActivity = Date()
                    lastTranscript = fingerprint
                }
                if phase == .speaking || transcript.contains(where: { $0.role == "assistant" }) {
                    sawAlertSpeech = true
                }
                // Wait for the spoken alert to finish, then give the user a
                // fresh 15 seconds to answer. Each turn resets that window.
                if sawAlertSpeech && phase == .listening &&
                    Date().timeIntervalSince(lastActivity) >= 15 {
                    await self.voice.end()
                    break
                }
                // A failed or silent voice provider must not leave an
                // unattended microphone session open indefinitely.
                if !sawAlertSpeech && Date().timeIntervalSince(startedAt) >= 60 {
                    await self.voice.end()
                    break
                }
                do { try await Task.sleep(for: .milliseconds(300)) }
                catch { break }
            }
        }
    }

    private func prepareAutomationNotifications() {
        let center = UNUserNotificationCenter.current()
        AutomationNotificationHandler.shared.install { [weak self] id in
            guard let self, self.signedIn else { return }
            Task { try? await self.api.reportAutomationEventReceipt([id], stage: "acknowledged") }
        }
        center.requestAuthorization(options: [.alert, .sound]) { _, _ in }
    }

    private func clearAccountNotifications() {
        AutomationNotificationHandler.shared.clearForSignOut()
        // The center is scoped to Charm. Clear private alerts from the prior
        // account before another account can use the same iPhone.
        let center = UNUserNotificationCenter.current()
        center.removeAllPendingNotificationRequests()
        center.removeAllDeliveredNotifications()
    }

    func dismissAutomationBanner() {
        let ids = automationBannerEvents
        automationBanner = nil
        automationBannerEvents.removeAll()
        guard signedIn, !ids.isEmpty else { return }
        Task { try? await api.reportAutomationEventReceipt(ids, stage: "acknowledged") }
    }

    private func showSystemAutomationAlert(_ event: CharmAutomationEvent) async -> Bool {
        guard signedIn else { return false }
        let generation = accountGeneration
        let content = UNMutableNotificationContent()
        content.title = "Charm"
        content.body = event.title
        content.sound = .default
        let request = UNNotificationRequest(identifier: event.id.uuidString, content: content,
                                            trigger: UNTimeIntervalNotificationTrigger(
                                                timeInterval: 1, repeats: false))
        let scheduled = await withCheckedContinuation { continuation in
            UNUserNotificationCenter.current().add(request) { error in
                continuation.resume(returning: error == nil)
            }
        }
        if !signedIn || generation != accountGeneration {
            let center = UNUserNotificationCenter.current()
            center.removePendingNotificationRequests(withIdentifiers: [event.id.uuidString])
            center.removeDeliveredNotifications(withIdentifiers: [event.id.uuidString])
            return false
        }
        return scheduled
    }

    private func reportMatterCommand(_ command: MatterAgentCommand,
                                     succeeded: Bool, confirmed: Bool = false,
                                     startedAt: Date? = nil,
                                     error: String = "",
                                     light: MatterLight? = nil) async {
        for attempt in 0..<3 {
            do {
                let receipt = try await api.reportMatterCommand(command, succeeded: succeeded,
                                                                confirmed: confirmed,
                                                                startedAt: startedAt,
                                                                error: error, light: light)
                if receipt == "expired" {
                    matter.status = "The request expired. Check the device's current state."
                } else if receipt == "failed" {
                    matter.status = "The device did not complete that request."
                } else if receipt == "accepted" {
                    matter.status = "Request accepted; waiting for a device report."
                }
                return
            } catch {
                if attempt == 2 {
                    matter.status = "Charm could not deliver the command receipt. Check the device's current state."
                } else {
                    try? await Task.sleep(for: .milliseconds(300 * (attempt + 1)))
                }
            }
        }
    }

    func resumeMatterAfterBackground() {
        guard signedIn, !matter.lights.isEmpty else { return }
        matterBridgeTask?.cancel()
        matterBridgeTask = nil
        matterRefreshTask?.cancel()
        matterRefreshTask = nil
        Task { [weak self] in
            guard let self, self.signedIn else { return }
            do {
                try self.matter.reconnect()
            } catch {
                self.matter.status = error.localizedDescription
            }
            if self.signedIn { self.startMatterBridge() }
        }
    }
}
