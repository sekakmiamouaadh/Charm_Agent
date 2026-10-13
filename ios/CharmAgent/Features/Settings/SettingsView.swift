import SwiftUI

struct SettingsView: View {
    @ObservedObject var model: AppModel
    @Environment(\.dismiss) private var dismiss
    @Environment(\.colorScheme) private var colorScheme

    private var light: Bool { colorScheme == .light }

    private var displayName: String {
        let value = model.accountName.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !value.isEmpty else { return label("Your account", "حسابك") }
        return String(value.split(separator: "@", maxSplits: 1).first ?? Substring(value))
    }

    private var voicePrivacyMessage: String {
        label(
            "Live audio is sent to OpenAI GPT-Live 1. DeepSeek reasons on every turn and runs home tools. Charm does not store a recording.",
            "يُرسَل الصوت المباشر إلى OpenAI GPT-Live 1، ويتولى DeepSeek التفكير في كل طلب وأدوات المنزل. لا يحتفظ Charm بتسجيل."
        )
    }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 0) {
                    profileHeader

                    sectionTitle(label("PREFERENCES", "التفضيلات"))
                    VStack(spacing: 0) {
                        Menu {
                            ForEach(CharmAppearance.allCases, id: \.self) { option in
                                Button {
                                    model.setAppearance(option)
                                } label: {
                                    if model.appearance == option {
                                        Label(appearanceTitle(option), systemImage: "checkmark")
                                    } else {
                                        Text(appearanceTitle(option))
                                    }
                                }
                            }
                        } label: {
                            HStack(spacing: 15) {
                                rowIcon("moon")
                                Text(label("Appearance", "المظهر"))
                                    .font(.system(size: 16))
                                Spacer(minLength: 8)
                                Text(appearanceTitle(model.appearance))
                                    .font(.system(size: 14))
                                    .foregroundStyle(.secondary)
                                Image(systemName: "chevron.up.chevron.down")
                                    .font(.system(size: 11, weight: .medium))
                                    .foregroundStyle(.secondary)
                            }
                            .padding(.horizontal, 17)
                            .frame(minHeight: 62)
                            .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .accessibilityIdentifier("appearance-menu")

                        rowSeparator

                        settingsLink(label("Language", "اللغة"),
                                     symbol: "globe",
                                     detail: model.arabic ? "العربية" : "English") {
                            LanguageSettingsView(arabic: $model.arabic)
                        }

                        rowSeparator

                        settingsLink(label("Voice provider", "مزود الصوت"),
                                     symbol: "waveform",
                                     detail: "GPT Live") {
                            VoiceProviderSettingsView(arabic: model.arabic)
                        }
                        .accessibilityIdentifier("settings-voice-provider-link")
                    }
                    .background(groupBackground)

                    sectionTitle(label("HOME", "المنزل"))
                    VStack(spacing: 0) {
                        settingsLink(label("Systems", "الأنظمة"),
                                     symbol: "house",
                                     detail: label("Devices", "الأجهزة")) {
                            SystemsSettingsView(model: model)
                        }
                        .accessibilityIdentifier("settings-systems-link")
                    }
                    .background(groupBackground)

                    Text(label("Connect Home Assistant or pair Matter devices. Control4 and KNX connections are coming later.",
                               "اربط Home Assistant أو أجهزة Matter. ستتوفر اتصالات Control4 وKNX لاحقًا."))
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                        .padding(.top, 13)
                        .padding(.horizontal, 5)

                    sectionTitle(label("ACCOUNT", "الحساب"))
                    VStack(spacing: 0) {
                        settingsLink(label("Subscription", "الاشتراك"),
                                     symbol: "creditcard",
                                     detail: label("Preview access", "وصول تجريبي")) {
                            SubscriptionView(arabic: model.arabic)
                        }
                        rowSeparator
                        settingsLink(label("Usage", "الاستخدام"),
                                     symbol: "chart.bar",
                                     detail: label("Voice & chat", "الصوت والمحادثة")) {
                            AccountUsageView(api: model.api, arabic: model.arabic)
                        }
                        rowSeparator
                        settingsLink(label("Voice sessions", "الجلسات الصوتية"),
                                     symbol: "waveform",
                                     detail: "") {
                            VoiceHistoryView(api: model.api, arabic: model.arabic)
                        }
                    }
                    .background(groupBackground)

                    sectionTitle(label("SESSION", "الجلسة"))
                    settingsLink(label("Debug mode", "وضع التشخيص"),
                                 symbol: "ladybug", detail: "") {
                        CharmDebugSettingsView(api: model.api, arabic: model.arabic)
                    }
                    .accessibilityIdentifier("settings-debug-link")
                    .background(groupBackground)
                    rowSeparator
                    Button {
                        model.signOut()
                        dismiss()
                    } label: {
                        HStack(spacing: 15) {
                            rowIcon("rectangle.portrait.and.arrow.right")
                            Text(label("Sign out", "تسجيل الخروج"))
                                .font(.system(size: 16))
                            Spacer()
                        }
                        .padding(.horizontal, 17)
                        .frame(minHeight: 62)
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .background(groupBackground)

                    Text(voicePrivacyMessage)
                    .font(.system(size: 12))
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.horizontal, 5)
                    .padding(.top, 27)
                    .padding(.bottom, 20)

                    Text("\(label("Version", "الإصدار")) \(Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "–") (\(Bundle.main.infoDictionary?["CFBundleVersion"] as? String ?? "–"))")
                        .font(.system(size: 11))
                        .foregroundStyle(.tertiary)
                        .frame(maxWidth: .infinity)
                        .padding(.bottom, 36)
                        .accessibilityIdentifier("app-version")
                }
                .frame(maxWidth: 520)
                .padding(.horizontal, 24)
                .frame(maxWidth: .infinity)
            }
            .background(CharmPalette.background(light: light).ignoresSafeArea())
            .navigationTitle(label("Account", "الحساب"))
            .navigationBarTitleDisplayMode(.inline)
            .toolbarBackground(.hidden, for: .navigationBar)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button { dismiss() } label: {
                        Image(systemName: "xmark")
                            .font(.system(size: 15, weight: .medium))
                    }
                    .accessibilityLabel(label("Close account", "إغلاق الحساب"))
                }
            }
        }
        .preferredColorScheme(model.appearance.colorScheme)
    }

    private var profileHeader: some View {
        VStack(spacing: 9) {
            Text(String(displayName.prefix(1)).uppercased())
                .font(.system(size: 26, weight: .medium))
                .frame(width: 72, height: 72)
                .background(CharmPalette.bubble(light: light), in: Circle())
                .accessibilityHidden(true)
            Text(displayName)
                .font(.system(size: 23, weight: .semibold))
                .lineLimit(1)
            if model.accountName.contains("@") {
                Text(model.accountName)
                    .font(.system(size: 14))
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .minimumScaleFactor(0.8)
            }
        }
        .frame(maxWidth: .infinity)
        .padding(.top, 36)
        .padding(.bottom, 12)
        .accessibilityElement(children: .combine)
    }

    private var groupBackground: some View {
        RoundedRectangle(cornerRadius: 23, style: .continuous)
            .fill(CharmPalette.bubble(light: light))
    }

    private var rowSeparator: some View {
        Rectangle()
            .fill(Color.primary.opacity(0.08))
            .frame(height: 1)
            .padding(.leading, 53)
            .padding(.trailing, 17)
    }

    private func rowIcon(_ symbol: String) -> some View {
        Image(systemName: symbol)
            .font(.system(size: 18, weight: .regular))
            .frame(width: 23, height: 23)
            .accessibilityHidden(true)
    }

    private func sectionTitle(_ text: String) -> some View {
        Text(text)
            .font(.system(size: 11, weight: .semibold))
            .tracking(1.5)
            .foregroundStyle(.secondary)
            .padding(.top, 30)
            .padding(.bottom, 10)
            .padding(.leading, 7)
    }

    private func settingsLink<Destination: View>(
        _ title: String, symbol: String, detail: String,
        @ViewBuilder destination: () -> Destination
    ) -> some View {
        NavigationLink(destination: destination()) {
            HStack(spacing: 15) {
                rowIcon(symbol)
                Text(title)
                    .font(.system(size: 16))
                Spacer(minLength: 8)
                Text(detail)
                    .font(.system(size: 13))
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                Image(systemName: "chevron.right")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(.tertiary)
            }
            .padding(.horizontal, 17)
            .frame(minHeight: 62)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }

    private func appearanceTitle(_ value: CharmAppearance) -> String {
        switch value {
        case .system: label("System", "النظام")
        case .light: label("Light", "فاتح")
        case .dark: label("Dark", "داكن")
        }
    }


    private func label(_ english: String, _ arabic: String) -> String {
        model.arabic ? arabic : english
    }
}

private struct CharmDebugSettingsView: View {
    let api: CharmAPI
    let arabic: Bool
    @State private var enabled = false
    @State private var busy = false
    @State private var rows = [[String: Any]]()
    @State private var error: String?
    @State private var expires = ""

    private func text(_ english: String, _ arabicText: String) -> String { arabic ? arabicText : english }

    private var expirationLabel: String {
        let fractional = ISO8601DateFormatter()
        fractional.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        guard let value = fractional.date(from: expires) ?? ISO8601DateFormatter().date(from: expires) else { return "" }
        return value.formatted(.dateTime.year().month(.abbreviated).day().hour().minute()
            .locale(Locale(identifier: arabic ? "ar" : "en")))
    }

    var body: some View {
        List {
            Section {
                Toggle(text("Debug mode", "وضع التشخيص"), isOn: Binding(get: { enabled }, set: { value in
                    Task { await change(value) }
                }))
                .tint(.green)
                .disabled(busy)
                .accessibilityIdentifier("debug-mode-toggle")
                Text(text("Records command stages, timings, voice and audio states, automation runs and error codes for your account. Passwords, tokens, recordings and private reasoning are excluded. Turns off after 7 days; events are kept for up to 7 days.",
                          "يسجل مراحل الأوامر والتوقيت وحالة الصوت وتشغيل الأتمتة ورموز الأخطاء لحسابك. لا يسجل كلمات المرور أو الرموز أو التسجيلات أو التفكير الداخلي. يتوقف بعد ٧ أيام وتُحفظ الأحداث لمدة تصل إلى ٧ أيام."))
                    .font(.footnote).foregroundStyle(.secondary)
                if enabled, !expirationLabel.isEmpty {
                    Text(text("Enabled until ", "مفعّل حتى ") + expirationLabel).font(.caption)
                }
            }
            if let error { Text(error).foregroundStyle(.red) }
            Section(text("Recent events", "الأحداث الأخيرة")) {
                if rows.isEmpty { Text(text("No debug events yet.", "لا توجد أحداث تشخيص بعد.")).foregroundStyle(.secondary) }
                ForEach(Array(rows.enumerated()), id: \.offset) { _, event in
                    VStack(alignment: .leading, spacing: 4) {
                        Text("\(event["component"] as? String ?? "") · \(event["stage"] as? String ?? "")")
                            .font(.subheadline.monospaced())
                        Text(event["created_at"] as? String ?? "").font(.caption).foregroundStyle(.secondary)
                        let code = event["code"] as? String ?? ""
                        if !code.isEmpty { Text(code).font(.caption.monospaced()).foregroundStyle(.orange) }
                        if let duration = event["duration_ms"] as? Int {
                            Text("\(duration) ms").font(.caption.monospaced())
                        }
                        if let details = event["details"], JSONSerialization.isValidJSONObject(details),
                           let encoded = try? JSONSerialization.data(withJSONObject: details, options: [.sortedKeys]),
                           let detail = String(data: encoded, encoding: .utf8), detail != "{}" {
                            Text(detail).font(.caption2.monospaced()).foregroundStyle(.secondary)
                        }
                    }
                    .textSelection(.enabled)
                }
            }
        }
        .navigationTitle(text("Debug mode", "وضع التشخيص"))
        .toolbar { Button { Task { await load() } } label: { Image(systemName: "arrow.clockwise") }.disabled(busy) }
        .refreshable { await load() }
        .task { await load() }
    }

    @MainActor private func load() async {
        guard !busy else { return }
        busy = true
        defer { busy = false }
        do {
            let status = try await api.diagnosticsStatus()
            enabled = status["enabled"] as? Bool == true
            expires = status["expires_at"] as? String ?? ""
            let result = try await api.recentDiagnostics()
            rows = result["events"] as? [[String: Any]] ?? []
            error = nil
        } catch { self.error = error.localizedDescription }
    }

    @MainActor private func change(_ value: Bool) async {
        guard !busy else { return }
        busy = true
        do {
            let status = try await api.setDiagnostics(enabled: value)
            enabled = status["enabled"] as? Bool == true
            expires = status["expires_at"] as? String ?? ""
            error = nil
        } catch { self.error = error.localizedDescription }
        busy = false
        await load()
    }
}

struct SystemsSettingsView: View {
    @ObservedObject var model: AppModel
    @ObservedObject private var matter: MatterLightController
    @ObservedObject private var homeAssistant: HomeAssistantController
    @Environment(\.colorScheme) private var colorScheme
    private var arabic: Bool { model.arabic }

    init(model: AppModel) {
        self.model = model
        self.matter = model.matter
        self.homeAssistant = model.homeAssistant
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                Text(arabic ? "الأنظمة والبروتوكولات" : "SYSTEMS & PROTOCOLS")
                    .font(.system(size: 11, weight: .semibold))
                    .tracking(arabic ? 0 : 1.5)
                    .foregroundStyle(.secondary)
                    .padding(.top, 36)
                    .padding(.bottom, 12)

                VStack(spacing: 0) {
                    NavigationLink {
                        HomeAssistantSettingsView(controller: model.homeAssistant, arabic: arabic)
                    } label: {
                        HStack(spacing: 13) {
                            Image("HomeAssistantLogo")
                                .resizable()
                                .scaledToFit()
                                .frame(width: 37, height: 37)
                                .accessibilityIdentifier("home-assistant-logo")
                                .accessibilityLabel("Home Assistant logo")
                            VStack(alignment: .leading, spacing: 4) {
                                Text("Home Assistant")
                                    .font(.system(size: 16, weight: .medium))
                                Text(homeAssistant.connected
                                     ? (arabic ? "متصل" : "Connected")
                                     : (homeAssistant.paired
                                        ? (arabic ? "تحقق من الاتصال" : "Check connection")
                                        : (arabic ? "اربط خادم منزلك" : "Connect your home server")))
                                    .font(.system(size: 12))
                                    .foregroundStyle(.secondary)
                            }
                            Spacer(minLength: 4)
                            Text(homeAssistant.paired
                                 ? (arabic ? "إدارة" : "Manage")
                                 : (arabic ? "اتصال" : "Connect"))
                                .font(.system(size: 13))
                                .foregroundStyle(.secondary)
                            Image(systemName: "chevron.right")
                                .font(.system(size: 12, weight: .semibold))
                                .foregroundStyle(.secondary)
                        }
                        .padding(.horizontal, 17)
                        .frame(maxWidth: .infinity, minHeight: 79)
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityIdentifier("systems-home-assistant-link")
                    rowSeparator
                    systemRow("Control4Logo", name: "Control4", width: 112,
                              status: arabic ? "قريبًا" : "Coming soon")
                    rowSeparator
                    systemRow("KNXLogo", name: "KNX", width: 68,
                              status: arabic ? "قريبًا" : "Coming soon")
                    rowSeparator
                    NavigationLink {
                        MatterDevicesView(model: model)
                    } label: {
                        HStack {
                            systemRow("MatterLogo", name: "Matter", width: 124,
                                      status: matter.lights.isEmpty
                                          ? (arabic ? "لا توجد أجهزة" : "No devices")
                                          : "\(matter.lights.count) \(arabic ? "أجهزة" : "devices")")
                            Image(systemName: "chevron.right")
                                .font(.system(size: 12, weight: .semibold))
                                .foregroundStyle(.secondary)
                                .padding(.trailing, 17)
                        }
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityIdentifier("systems-matter-link")
                }
                .background {
                    RoundedRectangle(cornerRadius: 23, style: .continuous)
                        .fill(CharmPalette.bubble(light: colorScheme == .light))
                }

                Text(arabic
                     ? "اربط Home Assistant لاكتشاف الأجهزة أو افتح Matter لعرض الأجهزة المقترنة."
                     : "Connect Home Assistant to discover devices, or open Matter to see paired devices.")
                    .font(.system(size: 12))
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.top, 15)
                    .padding(.horizontal, 5)
            }
            .frame(maxWidth: 520)
            .padding(.horizontal, 24)
            .frame(maxWidth: .infinity)
        }
        .background(CharmPalette.background(light: colorScheme == .light).ignoresSafeArea())
        .navigationTitle(arabic ? "الأنظمة والبروتوكولات" : "Systems & Protocols")
        .navigationBarTitleDisplayMode(.inline)
        .toolbarBackground(.hidden, for: .navigationBar)
    }

    private var rowSeparator: some View {
        Rectangle().fill(Color.primary.opacity(0.08))
            .frame(height: 1)
            .padding(.leading, 17)
            .padding(.trailing, 17)
    }

    private func systemRow(_ asset: String, name: String, width: CGFloat,
                           status: String? = nil) -> some View {
        HStack(spacing: 16) {
            if asset == "MatterLogo" {
                Image(asset)
                    .resizable()
                    .scaledToFit()
                    // The official Matter artwork includes transparent margins.
                    // Enlarge it within the same logo column so its visible mark
                    // aligns with the Control4 and KNX wordmarks.
                    .frame(width: 150, height: 52)
                    .offset(x: -12)
                    .frame(width: 124, height: 36, alignment: .leading)
                    .accessibilityLabel(name)
            } else {
                Image(asset)
                    .resizable()
                    .scaledToFit()
                    .frame(width: width, height: 36, alignment: .leading)
                    .frame(width: 124, alignment: .leading)
                    .accessibilityLabel(name)
            }
            Spacer()
            Text(status ?? (arabic ? "غير متصل" : "Not connected"))
                .font(.system(size: 13))
                .foregroundStyle(.secondary)
        }
        .padding(.horizontal, 17)
        .frame(minHeight: 79)
    }
}

private struct VoiceProviderSettingsView: View {
    let arabic: Bool
    @Environment(\.colorScheme) private var colorScheme

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 20) {
                VStack(spacing: 0) {
                    HStack(spacing: 14) {
                        Image(systemName: "waveform")
                            .frame(width: 24)
                        VStack(alignment: .leading, spacing: 4) {
                            Text("GPT Live").font(.system(size: 16, weight: .medium))
                            Text(arabic ? "المزود الحالي" : "Current provider")
                                .font(.system(size: 13)).foregroundStyle(.secondary)
                        }
                        Spacer(minLength: 12)
                        Image(systemName: "checkmark.circle.fill")
                            .accessibilityHidden(true)
                    }
                    .padding(17)
                    .accessibilityElement(children: .combine)
                    .accessibilityValue(arabic ? "نشط" : "Active")
                    .accessibilityAddTraits(.isSelected)
                    .accessibilityIdentifier("voice-provider-gpt-live")

                    Rectangle().fill(Color.primary.opacity(0.08))
                        .frame(height: 1).padding(.horizontal, 17)

                    Button {} label: {
                        HStack(spacing: 14) {
                            Image(systemName: "waveform.badge.plus")
                                .frame(width: 24)
                            VStack(alignment: .leading, spacing: 4) {
                                Text("ElevenLabs + DeepSeek")
                                    .font(.system(size: 16, weight: .medium))
                                Text(arabic ? "سيتوفر لاحقًا" : "Coming later")
                                    .font(.system(size: 13))
                            }
                            Spacer(minLength: 0)
                        }
                        .foregroundStyle(.secondary)
                        .padding(17)
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .disabled(true)
                    .accessibilityIdentifier("voice-provider-elevenlabs")
                }
                .background {
                    RoundedRectangle(cornerRadius: 23, style: .continuous)
                        .fill(CharmPalette.bubble(light: colorScheme == .light))
                }

                Text(arabic
                     ? "يقدّم GPT Live المحادثة الصوتية المباشرة، ويتولى DeepSeek التفكير وأدوات المنزل باستخدام ذاكرة حسابك في Charm. دعم صوت ElevenLabs مخطط لتحديث لاحق."
                     : "GPT Live streams the conversation. DeepSeek handles reasoning and home tools using your Charm account memory. ElevenLabs voice support is planned for a future update.")
                    .font(.system(size: 14))
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("voice-provider-memory-note")

                Text(arabic
                     ? "يُرسَل الصوت المباشر ونص الرد المعتمد إلى OpenAI. لا يحتفظ Charm بتسجيلات صوت المستخدم."
                     : "Live audio and approved reply text are sent to OpenAI. Charm does not store recordings of your voice.")
                    .font(.system(size: 13))
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .frame(maxWidth: 520)
            .padding(.horizontal, 24)
            .padding(.top, 36)
            .padding(.bottom, 30)
            .frame(maxWidth: .infinity)
        }
        .background(CharmPalette.background(light: colorScheme == .light).ignoresSafeArea())
        .navigationTitle(arabic ? "مزود الصوت" : "Voice provider")
        .navigationBarTitleDisplayMode(.inline)
        .toolbarBackground(.hidden, for: .navigationBar)
    }
}

private struct LanguageSettingsView: View {
    @Binding var arabic: Bool
    @Environment(\.colorScheme) private var colorScheme

    var body: some View {
        VStack(spacing: 0) {
            VStack(spacing: 0) {
                languageRow("English", selected: !arabic) { arabic = false }
                Rectangle().fill(Color.primary.opacity(0.08))
                    .frame(height: 1)
                    .padding(.horizontal, 17)
                languageRow("العربية", selected: arabic) { arabic = true }
            }
            .background {
                RoundedRectangle(cornerRadius: 23, style: .continuous)
                    .fill(CharmPalette.bubble(light: colorScheme == .light))
            }
            Spacer()
        }
        .frame(maxWidth: 520)
        .padding(.horizontal, 24)
        .padding(.top, 36)
        .frame(maxWidth: .infinity)
        .background(CharmPalette.background(light: colorScheme == .light).ignoresSafeArea())
        .navigationTitle(arabic ? "اللغة" : "Language")
        .navigationBarTitleDisplayMode(.inline)
        .toolbarBackground(.hidden, for: .navigationBar)
    }

    private func languageRow(_ title: String, selected: Bool,
                             action: @escaping () -> Void) -> some View {
        Button(action: action) {
            HStack {
                Text(title)
                    .font(.system(size: 16))
                Spacer()
                if selected {
                    Image(systemName: "checkmark")
                        .font(.system(size: 14, weight: .semibold))
                }
            }
            .padding(.horizontal, 17)
            .frame(minHeight: 62)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(selected ? .isSelected : [])
    }
}
