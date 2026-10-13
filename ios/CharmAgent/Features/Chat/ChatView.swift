import SwiftUI

struct ChatView: View {
    @ObservedObject var model: AppModel
    @Environment(\.colorScheme) private var colorScheme
    @ObservedObject private var chat: ChatModel
    @State private var lastAutoScroll = Date.distantPast
    @State private var focusedTurnID: UUID?
    @State private var scrollTarget: UUID?
    @State private var followReply = true

    init(model: AppModel) {
        self.model = model
        self.chat = model.chat
    }

    var body: some View {
        GeometryReader { viewport in
            ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 24) {
                    #if DEBUG
                    if ProcessInfo.processInfo.arguments.contains("--charm-preview-network-stream") {
                        Button("Start network stream test") {
                            Task { await chat.previewNetworkStream() }
                        }
                        .accessibilityIdentifier("start-network-stream-test")
                    }
                    #endif
                    if chat.lines.isEmpty {
                        emptyState
                            .frame(maxWidth: .infinity)
                            .frame(minHeight: 430)
                    }
                    ForEach(chat.lines) { line in
                        HStack(alignment: .top) {
                            if line.role == "user" { Spacer(minLength: 42) }
                            if line.role != "user" {
                                Circle()
                                    .fill(Color(red: 0.72, green: 0.43, blue: 0.36))
                                    .frame(width: 7, height: 7)
                                    .padding(.top, 8)
                            }
                            Text(line.text.isEmpty ? label("Thinking…", "جارٍ التفكير…") :
                                 line.text + (chat.revealingReply &&
                                              line.id == chat.lines.last?.id ? "▍" : ""))
                                .font(.system(size: 16))
                                .foregroundStyle(line.text.isEmpty ? .secondary : .primary)
                                .textSelection(.enabled)
                                .accessibilityIdentifier(line.role == "assistant"
                                                         ? "assistant-reply" : "user-message")
                                .padding(.horizontal, line.role == "user" ? 16 : 4)
                                .padding(.vertical, line.role == "user" ? 11 : 0)
                                .background {
                                    if line.role == "user" {
                                        RoundedRectangle(cornerRadius: 19)
                                            .fill(CharmPalette.bubble(light: colorScheme == .light))
                                    }
                                }
                            if line.role != "user" { Spacer(minLength: 30) }
                        }
                        .id(line.id)
                        .background {
                            if line.role == "assistant" && line.id == chat.lines.last?.id {
                                GeometryReader { geometry in
                                    Color.clear.preference(
                                        key: AssistantBottomPreference.self,
                                        value: geometry.frame(in: .named("chatViewport")).maxY
                                    )
                                }
                            }
                        }
                    }
                    if let error = chat.error {
                        Text(error)
                            .font(.footnote)
                            .foregroundStyle(.red)
                    }
                    if chat.canRetry && !chat.busy {
                        Button(chat.replyProcessing
                               ? label("Check reply", "التحقق من الرد")
                               : label("Retry reply", "إعادة محاولة الرد")) {
                            Task { await chat.retry() }
                        }
                        .font(.subheadline.weight(.medium))
                        .modifier(GlassAction())
                    }
                }
                .scrollTargetLayout()
                .padding(.horizontal, 24)
                .padding(.top, 25)
                .padding(.bottom, 24)
            }
            .scrollIndicators(.hidden)
            .scrollPosition(id: $scrollTarget, anchor: .top)
            .scrollDismissesKeyboard(.interactively)
            .coordinateSpace(name: "chatViewport")
            .simultaneousGesture(DragGesture(minimumDistance: 8).onChanged { _ in
                followReply = false
            })
            .onChange(of: chat.scrollFocusUserID) { _, id in
                focusedTurnID = id
                followReply = true
                guard let id else { return }
                withAnimation(.smooth(duration: 0.42)) {
                    scrollTarget = id
                }
            }
            .onChange(of: chat.lines.count) { _, _ in
                guard let last = chat.lines.last else {
                    focusedTurnID = nil
                    return
                }
                guard chat.scrollFocusUserID == nil else { return }
                withAnimation(.smooth(duration: 0.34)) {
                    proxy.scrollTo(last.id, anchor: .bottom)
                }
            }
            .onPreferenceChange(AssistantBottomPreference.self) { bottom in
                guard focusedTurnID != nil, followReply, chat.revealingReply,
                      bottom > viewport.size.height - 32,
                      let last = chat.lines.last, last.role == "assistant" else { return }
                let now = Date()
                guard now.timeIntervalSince(lastAutoScroll) >= 0.08 else { return }
                lastAutoScroll = now
                proxy.scrollTo(last.id, anchor: .bottom)
            }
            .onChange(of: chat.revealingReply) { _, revealing in
                if !revealing && focusedTurnID == nil, let last = chat.lines.last {
                    proxy.scrollTo(last.id, anchor: .bottom)
                }
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
    }

    private var emptyState: some View {
        VStack(spacing: 0) {
            if chat.loadingConversation {
                ProgressView()
                    .controlSize(.large)
                Text(label("Opening conversation…", "جارٍ فتح المحادثة…"))
                    .font(.system(size: 14))
                    .foregroundStyle(.secondary)
                    .padding(.top, 16)
            } else {
                Text(label("What’s on your mind?", "ما الذي يدور في بالك؟"))
                    .font(.system(size: 25, weight: .medium, design: .rounded))
                Text(label("Send a message to Charm.", "أرسل رسالة إلى تشارم."))
                    .font(.system(size: 14))
                    .foregroundStyle(.secondary)
                    .padding(.top, 9)
            }
        }
    }

    private func label(_ english: String, _ arabic: String) -> String {
        model.arabic ? arabic : english
    }
}


private struct AssistantBottomPreference: PreferenceKey {
    static var defaultValue: CGFloat = 0

    static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) {
        value = max(value, nextValue())
    }
}
