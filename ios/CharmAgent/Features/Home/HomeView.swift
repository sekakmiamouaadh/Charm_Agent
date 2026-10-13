import SwiftUI

struct HomeView: View {
    @ObservedObject var model: AppModel
    @Environment(\.colorScheme) private var colorScheme
    @ObservedObject private var chat: ChatModel
    @ObservedObject private var voice: VoiceModel
    @State private var menuOpen = ProcessInfo.processInfo.arguments.contains(
        "--charm-preview-drawer-open"
    )
    @State private var drawerDrag: CGFloat = ProcessInfo.processInfo.arguments.contains(
        "--charm-preview-drawer-partial"
    ) ? 145 : 0
    @State private var trackingDrawer = false
    @State private var showSettings = ProcessInfo.processInfo.arguments.contains(
        "--charm-preview-settings"
    )
    @State private var showChat = ProcessInfo.processInfo.arguments.contains(
        "--charm-preview-thread"
    ) || ProcessInfo.processInfo.arguments.contains("--charm-preview-empty-chat") ||
        ProcessInfo.processInfo.arguments.contains("--charm-preview-network-stream") ||
        ProcessInfo.processInfo.arguments.contains("--charm-preview-chat-scroll")
    @State private var chatDraft = ""
    @FocusState private var messageFocused: Bool
    @Namespace private var voiceDockNamespace
    @State private var chatToDelete: ConversationItem?
    @State private var showArchived = false
    @State private var voiceSessions: [VoiceSessionItem] = []
    @State private var voiceHistoryError: String?

    private var pageBackground: Color {
        CharmPalette.background(light: light)
    }

    private var light: Bool { colorScheme == .light }

    private var syntheticPreview: Bool {
        #if DEBUG
        let args = ProcessInfo.processInfo.arguments
        return args.contains("--charm-preview-home") ||
            args.contains("--charm-preview-settings") ||
            args.contains("--charm-preview-thread") ||
            args.contains("--charm-preview-empty-chat") ||
            args.contains("--charm-preview-network-stream") ||
            args.contains("--charm-preview-chat-scroll") ||
            args.contains("--charm-preview-voice-transition") ||
            args.contains("--charm-preview-live-activity")
        #else
        return false
        #endif
    }

    init(model: AppModel) {
        self.model = model
        self.chat = model.chat
        self.voice = model.voice
    }

    var body: some View {
        GeometryReader { geometry in
            let drawerWidth = min(310, geometry.size.width * 0.78)
            let reveal = min(max((menuOpen ? drawerWidth : 0) + drawerDrag, 0), drawerWidth)
            let progress = reveal / drawerWidth
            ZStack(alignment: .leading) {
                pageBackground.ignoresSafeArea()
                sidebar
                    .frame(width: drawerWidth)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(pageBackground)

                home
                    .background(pageBackground)
                    .clipShape(RoundedRectangle(cornerRadius: progress * 30))
                    .shadow(color: .black.opacity(trackingDrawer ? 0 : progress * 0.10),
                            radius: trackingDrawer ? 0 : 18, x: -4)
                    .overlay {
                        Color.clear
                            .contentShape(RoundedRectangle(cornerRadius: progress * 30))
                            .allowsHitTesting(menuOpen)
                            .onTapGesture {
                                withAnimation(.interactiveSpring(response: 0.32,
                                                                 dampingFraction: 0.86)) {
                                    menuOpen = false
                                }
                            }
                    }
                    .offset(x: reveal)
                    .simultaneousGesture(
                        DragGesture(minimumDistance: 8)
                            .onChanged { value in
                                if !trackingDrawer {
                                    guard abs(value.translation.width) >
                                            abs(value.translation.height) * 1.15,
                                          menuOpen || value.startLocation.x < 44,
                                          menuOpen || value.translation.width > 0 else { return }
                                    trackingDrawer = true
                                }
                                drawerDrag = value.translation.width
                            }
                            .onEnded { value in
                                guard trackingDrawer else { return }
                                let projected = (menuOpen ? drawerWidth : 0) +
                                    value.predictedEndTranslation.width
                                withAnimation(.interactiveSpring(response: 0.32,
                                                                 dampingFraction: 0.86)) {
                                    menuOpen = projected > drawerWidth * 0.5
                                    drawerDrag = 0
                                }
                                trackingDrawer = false
                            }
                    )
            }
        }
        .fullScreenCover(isPresented: $showSettings) {
            SettingsView(model: model)
                .onAppear {
                    // Present first, then reset the covered drawer.
                    menuOpen = false
                    drawerDrag = 0
                    trackingDrawer = false
                }
        }
        .task {
            if !syntheticPreview {
                if showChat { await refreshChatHistory() }
                else { await refreshVoiceHistory() }
            }
        }
        .onChange(of: menuOpen) { _, opened in
            if opened && !syntheticPreview {
                Task {
                    if showChat { await refreshChatHistory() }
                    else { await refreshVoiceHistory() }
                }
            }
        }
        .onChange(of: showChat) { _, chatMode in
            guard !syntheticPreview else { return }
            Task {
                if chatMode { await refreshChatHistory() }
                else { await refreshVoiceHistory() }
            }
        }
        .onChange(of: model.automationVoicePresentationToken) { _, token in
            guard token != nil, !syntheticPreview else { return }
            messageFocused = false
            showSettings = false
            withAnimation(.smooth(duration: 0.32)) {
                menuOpen = false
                drawerDrag = 0
                showChat = false
            }
        }
        .onOpenURL { url in
            guard url.scheme == "charm" else { return }
            if url.host == "chat" {
                showSettings = false
                withAnimation(.smooth(duration: 0.32)) {
                    menuOpen = false
                    showChat = true
                }
            } else if url.host == "voice" {
                model.handleWidgetURL(url)
                showSettings = false
                withAnimation(.smooth(duration: 0.32)) {
                    menuOpen = false
                    showChat = false
                }
            }
        }
        .confirmationDialog(
            model.arabic ? "حذف المحادثة؟" : "Delete conversation?",
            isPresented: Binding(
                get: { chatToDelete != nil },
                set: { if !$0 { chatToDelete = nil } }
            ),
            titleVisibility: .visible
        ) {
            Button(model.arabic ? "حذف" : "Delete", role: .destructive) {
                guard let item = chatToDelete else { return }
                chatToDelete = nil
                Task { await chat.delete(item) }
            }
            Button(model.arabic ? "إلغاء" : "Cancel", role: .cancel) {
                chatToDelete = nil
            }
        } message: {
            Text(model.arabic ? "سيتم حذف هذه المحادثة نهائيًا." :
                    "This conversation will be permanently deleted.")
        }
        .alert(model.arabic ? "المحادثات" : "Chats", isPresented: Binding(
            get: { chat.historyError != nil },
            set: { if !$0 { chat.historyError = nil } }
        )) {
            Button(model.arabic ? "حسنًا" : "OK", role: .cancel) {
                chat.historyError = nil
            }
        } message: {
            Text(chat.historyError ?? "")
        }
    }

    private var home: some View {
        VStack(spacing: 0) {
            HStack {
                Button {
                    withAnimation(.interactiveSpring(response: 0.32,
                                                     dampingFraction: 0.86)) {
                        menuOpen = true
                    }
                } label: {
                    Image(systemName: "line.3.horizontal")
                        .font(.system(size: 19, weight: .medium))
                        .frame(width: 30, height: 30)
                }
                .modifier(GlassAction())
                .accessibilityLabel(model.arabic ? "فتح القائمة" : "Open menu")

                Spacer()

                Button {
                    model.toggleAppearance(from: colorScheme)
                } label: {
                    Image(systemName: light ? "moon" : "sun.max")
                        .font(.system(size: 19, weight: .medium))
                        .frame(width: 30, height: 30)
                }
                .modifier(GlassAction())
                .accessibilityLabel(model.arabic ? "تغيير المظهر" : "Change appearance")
            }
            .padding(.horizontal, 22)
            .padding(.top, 16)

            ZStack {
                if showChat {
                    ChatView(model: model)
                        .transition(.opacity)
                } else {
                    VoiceStageView(voice: model.voice, light: light,
                                   arabic: model.arabic,
                                   paused: trackingDrawer || menuOpen || showSettings)
                        .transition(.opacity.combined(with: .scale(scale: 0.94)))
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)

            bottomDock
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    private var bottomDock: some View {
        VStack(spacing: 8) {
            if showChat && chatDraft.count > 5000 {
                HStack {
                    Text(model.arabic ? "اكتب رسالة لا تتجاوز ٥٬٠٠٠ حرف." :
                            "Keep the message under 5,000 characters.")
                    Spacer()
                    Text("\(chatDraft.count)/5000")
                }
                .font(.caption)
                .foregroundStyle(.red)
            }

            HStack(alignment: .bottom, spacing: 10) {
                if showChat {
                    Button {
                        messageFocused = false
                        withAnimation(.smooth(duration: 0.38)) { showChat = false }
                    } label: {
                        Image(systemName: "waveform")
                            .font(.system(size: 17, weight: .medium))
                            .frame(width: 29, height: 29)
                    }
                    .modifier(GlassAction(prominent: true, light: light))
                    .matchedGeometryEffect(id: "voice-control", in: voiceDockNamespace,
                                           properties: .frame)
                    .accessibilityLabel(model.arabic ? "العودة إلى الصوت" : "Return to voice")

                    TextField(model.arabic ? "راسل تشارم" : "Message Charm",
                              text: $chatDraft, axis: .vertical)
                        .font(.system(size: 16))
                        .lineLimit(1...5)
                        .focused($messageFocused)
                        .accessibilityIdentifier("message-composer")
                        .textFieldStyle(.plain)
                        .submitLabel(.send)
                        .onSubmit(sendMessage)
                        .padding(.horizontal, 17)
                        .padding(.vertical, 12)
                        .background(CharmPalette.bubble(light: light),
                                    in: RoundedRectangle(cornerRadius: 23))
                        .transition(.opacity.combined(with: .move(edge: .trailing)))

                    Button {
                        if chat.canStopReply { chat.stopReply() }
                        else { sendMessage() }
                    } label: {
                        Image(systemName: chat.canStopReply ? "stop.fill" : "arrow.up")
                            .font(.system(size: chat.canStopReply ? 13 : 17, weight: .semibold))
                            .frame(width: 29, height: 29)
                    }
                    .modifier(GlassAction(prominent: true, light: light))
                    .accessibilityLabel(chat.canStopReply
                                        ? (model.arabic ? "إيقاف الرد" : "Stop response")
                                        : (model.arabic ? "إرسال الرسالة" : "Send message"))
                    .disabled(!chat.canStopReply &&
                              (chatDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ||
                               chatDraft.count > 5000 || chat.busy))
                    .transition(.opacity)
                } else {
                    Button {
                        if voice.active { voice.toggleMute() }
                        else { Task { await voice.start(arabic: model.arabic) } }
                    } label: {
                        Label(voice.active
                              ? (voice.mutePending
                                 ? (model.arabic ? "جارٍ التحديث…" : "Updating…")
                                 : voice.muted
                                   ? (model.arabic ? "فتح الميكروفون" : "Unmute")
                                   : (model.arabic ? "كتم الميكروفون" : "Mute"))
                              : (model.arabic ? "ابدأ التحدث" : "Start voice"),
                              systemImage: voice.active && voice.muted
                                  ? "mic.slash" : "mic")
                            .font(.system(size: 15, weight: .semibold))
                            .frame(maxWidth: .infinity)
                            .frame(height: 42)
                    }
                    .modifier(GlassAction(prominent: true, light: light))
                    .matchedGeometryEffect(id: "voice-control", in: voiceDockNamespace,
                                           properties: .frame)
                    .disabled(voice.mutePending || voice.phase == .connecting)

                    Button {
                        withAnimation(.smooth(duration: 0.38)) { showChat = true }
                    } label: {
                        Image(systemName: "bubble.left")
                            .font(.system(size: 18))
                            .frame(width: 42, height: 42)
                    }
                    .modifier(GlassAction())
                    .accessibilityLabel(model.arabic ? "المحادثة" : "Conversation")

                    if voice.active {
                        Button {
                            Task {
                                await voice.end()
                                await refreshVoiceHistory()
                            }
                        } label: {
                            Image(systemName: "xmark")
                                .font(.system(size: 18))
                                .frame(width: 42, height: 42)
                        }
                        .modifier(GlassAction())
                        .accessibilityLabel(model.arabic ? "إنهاء المحادثة الصوتية" :
                                               "End voice conversation")
                    }
                }
            }
        }
        .padding(.horizontal, 22)
        .padding(.bottom, 20)
    }

    private func sendMessage() {
        let text = chatDraft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty, text.count <= 5000 else { return }
        chatDraft = ""
        messageFocused = false
        #if DEBUG
        if ProcessInfo.processInfo.arguments.contains("--charm-preview-chat-scroll") {
            chat.previewAppendMessage(text)
            return
        }
        #endif
        Task {
            let saved = await chat.send(text, arabic: model.arabic)
            if !saved && chatDraft.isEmpty {
                chatDraft = text
                messageFocused = true
            }
        }
    }

    private var sidebar: some View {
        VStack(alignment: .leading, spacing: 0) {
            if showChat {
            Text(model.arabic ? "المحادثات" : "Chats")
                .font(.system(size: 23, weight: .semibold))
                .padding(.top, 32)
                .padding(.bottom, 28)

            Button {
                chat.clear()
                chatDraft = ""
                withAnimation(.smooth(duration: 0.32)) {
                    showChat = true
                    menuOpen = false
                }
            } label: {
                Label(model.arabic ? "محادثة جديدة" : "New chat",
                      systemImage: "square.and.pencil")
                    .frame(maxWidth: .infinity, minHeight: 48, alignment: .leading)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)

            if !chat.recent.isEmpty {
                Text(model.arabic ? "الأخيرة" : "RECENT")
                    .font(.system(size: 10, weight: .semibold))
                    .tracking(model.arabic ? 0 : 1.6)
                    .foregroundStyle(.secondary)
                    .padding(.top, 30)
                    .padding(.bottom, 10)

                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 2) {
                        ForEach(chat.recent) { item in
                            HStack(spacing: 2) {
                                Button {
                                    chat.clear()
                                    chatDraft = ""
                                    withAnimation(.smooth(duration: 0.32)) {
                                        showChat = true
                                        menuOpen = false
                                    }
                                    if !syntheticPreview { Task { await chat.open(item) } }
                                } label: {
                                    Text(item.title)
                                        .font(.system(size: 14))
                                        .lineLimit(1)
                                        .frame(maxWidth: .infinity, minHeight: 44,
                                               alignment: .leading)
                                        .contentShape(Rectangle())
                                }
                                .buttonStyle(.plain)
                                .accessibilityIdentifier("recent-chat-\(item.id)")

                                Menu {
                                    Button {
                                        Task { await chat.setArchived(true, item: item) }
                                    } label: {
                                        Label(model.arabic ? "أرشفة" : "Archive",
                                              systemImage: "archivebox")
                                    }
                                    Button(role: .destructive) {
                                        chatToDelete = item
                                    } label: {
                                        Label(model.arabic ? "حذف" : "Delete",
                                              systemImage: "trash")
                                    }
                                } label: {
                                    Image(systemName: "ellipsis")
                                        .font(.system(size: 15))
                                        .foregroundStyle(.secondary)
                                        .frame(width: 36, height: 42)
                                        .contentShape(Rectangle())
                                }
                                .accessibilityLabel(model.arabic ? "خيارات المحادثة" : "Chat options")
                            }
                        }
                    }
                }
            }

            Button {
                showArchived.toggle()
                if showArchived && !syntheticPreview {
                    Task { await chat.refreshArchived(arabic: model.arabic) }
                }
            } label: {
                Label(model.arabic ? "المحادثات المؤرشفة" : "Archived chats",
                      systemImage: "archivebox")
                    .frame(maxWidth: .infinity, minHeight: 48, alignment: .leading)
            }
            .buttonStyle(.plain)

            if showArchived {
                ForEach(chat.archived) { item in
                    HStack {
                        Button(item.title) {
                            chat.clear()
                            showChat = true
                            menuOpen = false
                            Task { await chat.open(item) }
                        }
                        .lineLimit(1)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        Menu {
                            Button(model.arabic ? "استعادة" : "Restore") {
                                Task { await chat.setArchived(false, item: item) }
                            }
                            Button(model.arabic ? "حذف" : "Delete", role: .destructive) {
                                chatToDelete = item
                            }
                        } label: { Image(systemName: "ellipsis") }
                    }
                    .frame(minHeight: 42)
                }
            }

            } else {
                Text(model.arabic ? "الجلسات الصوتية" : "Voice sessions")
                    .font(.system(size: 23, weight: .semibold))
                    .padding(.top, 32)
                    .padding(.bottom, 28)
                if let voiceHistoryError {
                    Text(voiceHistoryError)
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                } else if voiceSessions.isEmpty {
                    Text(model.arabic ? "لا توجد جلسات صوتية بعد" : "No voice sessions yet")
                        .font(.subheadline)
                        .foregroundStyle(.secondary)
                } else {
                    ScrollView {
                        LazyVStack(spacing: 4) {
                            ForEach(voiceSessions) { item in
                                HStack(spacing: 8) {
                                    Image(systemName: "waveform")
                                        .foregroundStyle(.secondary)
                                    VStack(alignment: .leading, spacing: 3) {
                                        Text(usageDate(item.startedAt))
                                            .font(.system(size: 13))
                                        Text(item.statusTitle(arabic: model.arabic))
                                            .font(.caption2)
                                            .foregroundStyle(.secondary)
                                    }
                                    Spacer(minLength: 4)
                                    Text(usageMinutes(item.durationSeconds))
                                        .font(.caption.monospacedDigit())
                                }
                                .frame(minHeight: 52)
                            }
                        }
                    }
                }
            }

            Spacer()

            Button {
                showSettings = true
            } label: {
                HStack(spacing: 12) {
                    Text(String(model.accountName.prefix(1)).uppercased())
                        .font(.subheadline.weight(.semibold))
                        .frame(width: 40, height: 40)
                        .background(Color(uiColor: .tertiarySystemFill), in: Circle())
                    VStack(alignment: .leading, spacing: 2) {
                        Text(model.accountName.isEmpty ?
                             (model.arabic ? "الحساب" : "Account") : model.accountName)
                            .font(.subheadline.weight(.medium))
                            .lineLimit(1)
                        Text(model.arabic ? "الحساب" : "Account")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                    Spacer()
                    Image(systemName: "chevron.right")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                .frame(maxWidth: .infinity, minHeight: 64)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityIdentifier("profile-settings-button")
            .padding(.bottom, 24)
        }
        .padding(.horizontal, 24)
        .foregroundStyle(.primary)
    }

    private func refreshChatHistory() async {
        await chat.refreshRecent(arabic: model.arabic)
        await chat.refreshArchived(arabic: model.arabic)
    }

    private func refreshVoiceHistory() async {
        do {
            let result = try await model.api.voiceHistory(arabic: model.arabic)
            voiceSessions = (result["sessions"] as? [[String: Any]] ?? [])
                .compactMap(VoiceSessionItem.init)
            voiceHistoryError = nil
        } catch {
            voiceHistoryError = error.localizedDescription
        }
    }

}
