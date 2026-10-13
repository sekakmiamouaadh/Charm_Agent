import Foundation
import SwiftUI

struct ChatLine: Identifiable {
    let id: UUID
    let role: String
    var text: String

    init(id: UUID = UUID(), role: String, text: String) {
        self.id = id
        self.role = role
        self.text = text
    }
}

struct ConversationItem: Identifiable {
    let id: String
    let title: String
    let path: String
}

@MainActor
final class ChatModel: ObservableObject {
    private let api: CharmAPI
    @Published var lines: [ChatLine] = []
    @Published var busy = false
    @Published var loadingConversation = false
    @Published private(set) var scrollFocusUserID: UUID?
    @Published private(set) var revealingReply = false
    @Published private(set) var canStopReply = false
    @Published var canRetry = false
    @Published var error: String?
    @Published var recent: [ConversationItem] = []
    @Published var archived: [ConversationItem] = []
    @Published var historyError: String?
    private var conversation: [String: Any]?
    private var generation = 0
    private var recentRevision = 0
    private var archivedRevision = 0
    private var accountSession = 0
    private var pendingReply = ""
    private var terminalReply: [String: Any]?
    private var revealTask: Task<Void, Never>?
    private var replyTask: Task<Void, Error>?

    init(api: CharmAPI) { self.api = api }

    var replyProcessing: Bool {
        conversation?["reply_status"] as? String == "processing"
    }

    func clear() {
        generation += 1
        replyTask?.cancel()
        replyTask = nil
        canStopReply = false
        cancelReveal()
        lines.removeAll()
        scrollFocusUserID = nil
        conversation = nil
        busy = false
        loadingConversation = false
        canRetry = false
        error = nil
    }

    func resetForSignOut() {
        clear()
        accountSession += 1
        recentRevision += 1
        archivedRevision += 1
        recent.removeAll()
        archived.removeAll()
        historyError = nil
    }

    private func cancelReveal() {
        revealTask?.cancel()
        revealTask = nil
        pendingReply = ""
        terminalReply = nil
        revealingReply = false
    }

    private func beginReveal(current: Int) {
        cancelReveal()
        revealingReply = true
        revealTask = Task { @MainActor [weak self] in
            guard let self else { return }
            while !Task.isCancelled && self.generation == current {
                if !self.pendingReply.isEmpty {
                    // Keep pace with the stream; don't make a completed answer
                    // wait seconds for an artificial per-character animation.
                    let backlog = self.pendingReply.count
                    let count = self.terminalReply == nil
                        ? min(16, max(1, backlog / 24))
                        : min(24, max(4, backlog / 8))
                    let chunk = String(self.pendingReply.prefix(count))
                    self.pendingReply.removeFirst(chunk.count)
                    if self.lines.last?.role == "assistant" {
                        self.lines[self.lines.count - 1].text += chunk
                    }
                } else if let detail = self.terminalReply {
                    self.terminalReply = nil
                    self.load(detail)
                    self.applyReplyState(detail)
                    break
                }
                try? await Task.sleep(for: .milliseconds(12))
            }
            if self.generation == current && !Task.isCancelled {
                self.revealingReply = false
                self.revealTask = nil
            }
        }
    }

    private func finishReveal(with detail: [String: Any]) {
        // Some servers return completed JSON, or the stream can omit its last delta.
        // Show those characters through the same reveal path.
        let fullText = (detail["messages"] as? [[String: Any]])?.last?["text"] as? String ?? ""
        let visibleText = (lines.last?.role == "assistant" ? lines.last?.text : nil) ?? ""
        let receivedText = visibleText + pendingReply
        if fullText.hasPrefix(receivedText) {
            pendingReply += fullText.dropFirst(receivedText.count)
        }
        terminalReply = detail
    }

    private func load(_ detail: [String: Any]) {
        conversation = detail
        let previous = lines
        lines = (detail["messages"] as? [[String: Any]] ?? []).enumerated().compactMap { index, item in
            guard let text = item["text"] as? String else { return nil }
            let role = (item["role"] as? String) == "assistant" ? "assistant" : "user"
            let id = index < previous.count && previous[index].role == role
                ? previous[index].id : UUID()
            return ChatLine(id: id, role: role, text: text)
        }
    }

    private func upsertRecent(from detail: [String: Any]) {
        guard let id = detail["id"] as? String,
              let path = detail["url"] as? String else { return }
        let title = (detail["title"] as? String)?
            .trimmingCharacters(in: .whitespacesAndNewlines)
        recentRevision += 1 // Ignore an older history fetch completing after this save.
        recent.removeAll { $0.id == id }
        recent.insert(ConversationItem(
            id: id,
            title: title?.isEmpty == false ? (title ?? "Conversation") : "Conversation",
            path: path
        ), at: 0)
    }

    func refreshRecent(arabic: Bool) async {
        recentRevision += 1
        let current = recentRevision
        do {
            let items = try await api.conversations(arabic: arabic)
            guard current == recentRevision else { return }
            recent = items.compactMap { item in
                guard let id = item["id"] as? String,
                      let path = item["url"] as? String else { return nil }
                let title = (item["title"] as? String)?
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                return ConversationItem(
                    id: id,
                    title: title?.isEmpty == false ? (title ?? "Conversation") : "Conversation",
                    path: path
                )
            }
            historyError = nil
        } catch {
            guard current == recentRevision else { return }
            historyError = error.localizedDescription
        }
    }

    func refreshArchived(arabic: Bool) async {
        archivedRevision += 1
        let current = archivedRevision
        do {
            let items = try await api.conversations(arabic: arabic, archived: true)
            guard current == archivedRevision else { return }
            archived = items.compactMap { item in
                guard let id = item["id"] as? String,
                      let path = item["url"] as? String else { return nil }
                return ConversationItem(id: id,
                    title: (item["title"] as? String) ?? "Conversation", path: path)
            }
            historyError = nil
        } catch {
            guard current == archivedRevision else { return }
            historyError = error.localizedDescription
        }
    }

    func setArchived(_ value: Bool, item: ConversationItem) async {
        if busy && (conversation?["id"] as? String) == item.id {
            historyError = "Wait for Charm to finish this reply first."
            return
        }
        let session = accountSession
        do {
            try await api.archiveConversation(path: item.path, archived: value)
            guard session == accountSession else { return }
            recentRevision += 1
            archivedRevision += 1
            recent.removeAll { $0.id == item.id }
            archived.removeAll { $0.id == item.id }
            if value { archived.insert(item, at: 0) }
            else { recent.insert(item, at: 0) }
            historyError = nil
        } catch {
            guard session == accountSession else { return }
            historyError = error.localizedDescription
        }
    }

    func delete(_ item: ConversationItem) async {
        if busy && (conversation?["id"] as? String) == item.id {
            historyError = "Wait for Charm to finish this reply before deleting the chat."
            return
        }
        recentRevision += 1
        archivedRevision += 1
        let session = accountSession
        do {
            try await api.deleteConversation(path: item.path)
            guard session == accountSession else { return }
            recentRevision += 1
            recent.removeAll { $0.id == item.id }
            archived.removeAll { $0.id == item.id }
            if (conversation?["id"] as? String) == item.id { clear() }
            historyError = nil
        } catch {
            guard session == accountSession else { return }
            historyError = error.localizedDescription
        }
    }

    private func applyReplyState(_ detail: [String: Any]) {
        let status = detail["reply_status"] as? String ?? "ready"
        switch status {
        case "complete":
            canRetry = false
            error = nil
        case "failed":
            canRetry = lines.last?.role == "user"
            error = (detail["reply_error"] as? String).flatMap {
                $0.isEmpty ? nil : $0
            } ?? "Charm could not finish the reply. You can retry."
        case "not_connected":
            canRetry = lines.last?.role == "user"
            error = "Chat is not connected to the AI service. Please try again later."
        case "processing":
            canRetry = lines.last?.role == "user"
            error = "Charm is still finishing this reply. Check its status in a moment."
        default:
            canRetry = lines.last?.role == "user"
            error = nil
        }
    }

    func open(_ item: ConversationItem) async {
        guard !busy else { return }
        generation += 1
        cancelReveal()
        let current = generation
        busy = true
        loadingConversation = true
        defer {
            if current == generation {
                busy = false
                loadingConversation = false
            }
        }
        lines.removeAll()
        scrollFocusUserID = nil
        conversation = nil
        canRetry = false
        error = nil
        do {
            let detail = try await api.conversation(path: item.path)
            guard current == generation else { return }
            load(detail)
            applyReplyState(detail)
        } catch {
            guard current == generation else { return }
            self.error = error.localizedDescription
        }
    }

    /// Returns whether the user's message was saved, even if the AI reply fails.
    func send(_ text: String, arabic: Bool) async -> Bool {
        let text = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !busy, !text.isEmpty else { return false }
        guard text.count <= 5000 else {
            error = arabic ? "اكتب رسالة لا تتجاوز ٥٬٠٠٠ حرف."
                           : "Keep the message under 5,000 characters."
            return false
        }
        busy = true
        error = nil
        let current = generation
        var saved = false
        defer { if current == generation { busy = false } }
        do {
            let detail = try await api.saveMessage(
                text, path: conversation?["messages_url"] as? String, arabic: arabic
            )
            saved = true
            guard current == generation else { return true }
            load(detail)
            scrollFocusUserID = lines.last?.role == "user" ? lines.last?.id : nil
            applyReplyState(detail)
            upsertRecent(from: detail)
            try await runReply(current: current)
        } catch {
            guard current == generation else { return saved }
            cancelReveal()
            if lines.last?.role == "assistant" && lines.last?.text.isEmpty == true {
                lines.removeLast()
            }
            canRetry = saved && (conversation?["reply_status"] as? String != "complete")
            self.error = error.localizedDescription
        }
        return saved
    }

    func retry() async {
        guard !busy, canRetry else { return }
        busy = true
        error = nil
        let current = generation
        defer { if current == generation { busy = false } }
        do {
            if replyProcessing {
                guard let path = conversation?["url"] as? String else {
                    throw CharmError.message("Conversation address was unavailable.")
                }
                let detail = try await api.conversation(path: path)
                guard current == generation else { return }
                load(detail)
                applyReplyState(detail)
                return
            }
            try await runReply(current: current)
        } catch {
            guard current == generation else { return }
            cancelReveal()
            if lines.last?.role == "assistant" && lines.last?.text.isEmpty == true {
                lines.removeLast()
            }
            self.error = error.localizedDescription
        }
    }

    private func runReply(current: Int) async throws {
        let task = Task { try await reply(current: current) }
        replyTask = task
        canStopReply = true
        defer {
            if current == generation {
                replyTask = nil
                canStopReply = false
            }
        }
        try await task.value
    }

    func stopReply() {
        guard canStopReply else { return }
        generation += 1
        replyTask?.cancel()
        replyTask = nil
        canStopReply = false
        if lines.last?.role == "assistant" {
            lines[lines.count - 1].text += pendingReply
            if lines.last?.text.isEmpty == true { lines.removeLast() }
        }
        cancelReveal()
        busy = false
        canRetry = true
        error = "Response stopped. You can retry if needed."
    }

    private func reply(current: Int) async throws {
        guard let path = conversation?["reply_url"] as? String else {
            throw CharmError.message("Conversation address was unavailable.")
        }
        guard let detailPath = conversation?["url"] as? String else {
            throw CharmError.message("Conversation address was unavailable.")
        }
        if lines.last?.role == "assistant" { lines.removeLast() }
        lines.append(ChatLine(role: "assistant", text: ""))
        beginReveal(current: current)
        var receivedTerminalEvent = false
        do {
            try await api.streamReply(path: path) { [weak self] type, event in
                guard let self, self.generation == current else { return }
                switch type {
                case "text":
                    if let delta = event["delta"] as? String {
                        self.pendingReply += delta
                    }
                case "complete", "failed":
                    if let detail = event["detail"] as? [String: Any] {
                        receivedTerminalEvent = true
                        if type == "complete" {
                            self.finishReveal(with: detail)
                        } else {
                            self.cancelReveal()
                            self.load(detail)
                            self.applyReplyState(detail)
                        }
                    }
                default:
                    break
                }
            }
        } catch {
            if Task.isCancelled || current != generation { throw CancellationError() }
            cancelReveal()
            // Mobile networks can drop after the server has already saved the reply.
            // Read the authoritative state before offering a duplicate retry.
            if current == generation,
               let detail = try? await api.conversation(path: detailPath) {
                guard current == generation else { return }
                load(detail)
                applyReplyState(detail)
                let status = detail["reply_status"] as? String
                if status == "complete" || status == "failed" ||
                    status == "not_connected" || status == "processing" {
                    return
                }
            }
            throw error
        }
        guard receivedTerminalEvent else {
            cancelReveal()
            if current == generation,
               let detail = try? await api.conversation(path: detailPath) {
                guard current == generation else { return }
                load(detail)
                applyReplyState(detail)
                let status = detail["reply_status"] as? String
                if status == "complete" || status == "failed" ||
                    status == "not_connected" || status == "processing" {
                    return
                }
            }
            throw CharmError.message("The reply was interrupted. Try again.")
        }
        // Keep the composer busy until the final characters have appeared.
        await revealTask?.value
    }

    #if DEBUG
    func previewAppendMessage(_ text: String) {
        let line = ChatLine(role: "user", text: text)
        lines.append(line)
        scrollFocusUserID = line.id
    }

    func previewNetworkStream() async {
        guard !busy else { return }
        generation += 1
        cancelReveal()
        let current = generation
        let path = "/design-preview/charm/conversations/00000000-0000-0000-0000-000000000001/"
        conversation = ["reply_url": path + "reply/", "url": path]
        lines = [ChatLine(role: "user", text: "Test a live reply")]
        busy = true
        defer { if current == generation { busy = false } }
        do {
            try await runReply(current: current)
        } catch {
            if current == generation { self.error = error.localizedDescription }
        }
    }
    #endif
}
