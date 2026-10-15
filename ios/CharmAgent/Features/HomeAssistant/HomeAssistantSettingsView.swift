import SwiftUI

struct HomeAssistantSettingsView: View {
    @ObservedObject var controller: HomeAssistantController
    let arabic: Bool
    @State private var address = ""
    @State private var token = ""
    @State private var selectedID: String?
    @State private var selectedName = "Home Assistant"
    @State private var search = ""
    @State private var editingServer = false
    private enum Field { case address, token, search }
    @FocusState private var focusedField: Field?

    private func text(_ english: String, _ translated: String) -> String { arabic ? translated : english }
    private var canConnect: Bool {
        !controller.busy && !address.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty &&
            !token.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    var body: some View {
        Form {
            Section {
                HStack(spacing: 15) {
                    Image("HomeAssistantLogo")
                        .resizable().scaledToFit().frame(width: 48, height: 48)
                        .accessibilityHidden(true)
                    VStack(alignment: .leading, spacing: 5) {
                        Text(controller.paired ? text("Your home server", "خادم منزلك")
                             : text("Connect your home", "اربط منزلك"))
                            .font(.headline)
                        Text(controller.paired && !editingServer
                             ? text("View and manage the devices shared with Charm.", "اعرض وأدر الأجهزة المرتبطة بـ Charm.")
                             : text("Discover your server or enter its address below.", "ابحث عن خادمك أو أدخل عنوانه أدناه."))
                            .font(.subheadline).foregroundStyle(.secondary)
                    }
                }
                .padding(.vertical, 8)
            }
            if !controller.status.isEmpty {
                Section {
                    Text(controller.status)
                        .font(.footnote)
                        .accessibilityIdentifier("ha-status")
                        .accessibilityAddTraits(.updatesFrequently)
                }
            }
            if !controller.commandFeedback.isEmpty {
                Section(text("Last command", "آخر أمر")) {
                    Text(controller.commandFeedback)
                        .font(.footnote)
                        .accessibilityIdentifier("ha-command-feedback")
                        .accessibilityAddTraits(.updatesFrequently)
                }
            }
            if !controller.paired || editingServer {
                connectionForm
            } else {
                connectedHome
                inventorySections
                bridgeSection
            }
        }
        .scrollDismissesKeyboard(.interactively)
        .navigationTitle("Home Assistant")
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            if focusedField != nil {
                ToolbarItem(placement: .topBarTrailing) {
                    Button(text("Done", "تم")) { focusedField = nil }
                        .accessibilityIdentifier("ha-keyboard-done")
                }
            }
        }
        .onDisappear { controller.stopDiscovery(); controller.bridgeToken = ""; token = "" }
    }

    private var connectionForm: some View {
        Section {
            Button {
                focusedField = nil
                controller.discover()
            } label: {
                Label(text("Search local network", "البحث في الشبكة المحلية"), systemImage: "magnifyingglass")
            }
            .accessibilityIdentifier("ha-discover")
            .disabled(controller.busy)
            ForEach(controller.discovered) { server in
                Button {
                    address = server.url
                    selectedID = server.id
                    selectedName = server.name
                } label: {
                    VStack(alignment: .leading) {
                        Text(server.name)
                        Text(server.url).font(.caption).foregroundStyle(.secondary)
                    }
                }
                .accessibilityIdentifier("ha-discovered-\(server.id)")
            }
            VStack(alignment: .leading, spacing: 8) {
                Text(text("Server address", "عنوان الخادم")).font(.subheadline)
                TextField("http://homeassistant.local:8123", text: $address)
                    .keyboardType(.URL).textInputAutocapitalization(.never).autocorrectionDisabled()
                    .focused($focusedField, equals: .address)
                    .submitLabel(.next)
                    .onSubmit { focusedField = .token }
                    .accessibilityIdentifier("ha-server-address")
                    .onChange(of: address) { _, value in
                        if !controller.discovered.contains(where: { $0.url == value && $0.id == selectedID }) {
                            selectedID = nil; selectedName = "Home Assistant"
                        }
                    }
            }
            SecureField(text("Long-lived access token", "رمز الوصول طويل الأمد"), text: $token)
                .textInputAutocapitalization(.never).autocorrectionDisabled()
                .focused($focusedField, equals: .token)
                .submitLabel(.done)
                .onSubmit { focusedField = nil }
                .privacySensitive()
                .accessibilityIdentifier("ha-access-token")
            Button {
                focusedField = nil
                Task {
                    if editingServer {
                        if await controller.reconfigure(url: address, token: token,
                                                        instanceID: selectedID, name: selectedName) {
                            editingServer = false
                            token = ""
                        }
                    } else {
                        await controller.connect(url: address, token: token, instanceID: selectedID, name: selectedName)
                        if controller.paired { token = "" }
                    }
                }
            } label: {
                HStack {
                    Text(controller.busy ? text("Connecting…", "جارٍ الاتصال…")
                         : (editingServer ? text("Save server and reconnect", "حفظ الخادم وإعادة الاتصال")
                            : text("Connect and import devices", "الاتصال واستيراد الأجهزة")))
                    Spacer()
                    if controller.busy { ProgressView() }
                }
            }
            .disabled(!canConnect)
            .accessibilityIdentifier("ha-connect")
            if editingServer {
                Button(text("Cancel", "إلغاء")) {
                    editingServer = false
                    token = ""
                    if controller.paired && !controller.connected {
                        Task { await controller.retryConnection() }
                    }
                }
                    .disabled(controller.busy)
                    .accessibilityIdentifier("ha-cancel-reconfigure")
            }
        } header: {
            Text(editingServer ? text("Change server or access token", "تغيير الخادم أو رمز الوصول")
                 : text("Find your server", "البحث عن الخادم"))
        } footer: {
            Text(text("Use the same Wi-Fi as Home Assistant for local discovery. In Home Assistant, open your profile → Security → Long-lived access tokens → Create token. Paste the token above; it stays securely in this iPhone’s Keychain.",
                      "استخدم شبكة Wi-Fi نفسها التي يعمل عليها Home Assistant للاكتشاف المحلي. في Home Assistant افتح ملفك الشخصي ← الأمان ← رموز الوصول طويلة الأمد ← إنشاء رمز. الصق الرمز أعلاه؛ يُحفظ بأمان في سلسلة مفاتيح هذا الهاتف."))
        }
    }

    private var connectedHome: some View {
        Section(text("Home server", "خادم المنزل")) {
            LabeledContent(text("Server", "الخادم")) {
                Text(controller.serverOrigin).font(.caption).textSelection(.enabled)
            }
            .accessibilityIdentifier("ha-server-origin")
            .accessibilityValue(controller.serverOrigin)
            Label(controller.connected ? text("Connected and synced", "متصل ومتزامن")
                  : text("Saved · waiting for connection", "محفوظ · بانتظار الاتصال"),
                  systemImage: controller.connected ? "checkmark.circle.fill" : "wifi.exclamationmark")
            LabeledContent(text("Devices", "الأجهزة")) {
                Text(String(controller.deviceCount))
            }
            .accessibilityIdentifier("ha-device-count")
            .accessibilityValue(String(controller.deviceCount))
            LabeledContent(text("Entities", "الكيانات")) {
                Text(String(controller.entityCount))
            }
            .accessibilityIdentifier("ha-entity-count")
            .accessibilityValue(String(controller.entityCount))
            Button(text("Retry connection and sync", "إعادة محاولة الاتصال والمزامنة")) {
                Task { await controller.retryConnection() }
            }.disabled(controller.busy).accessibilityIdentifier("ha-retry-sync")
            Button(text("Change server or token", "تغيير الخادم أو الرمز")) {
                address = controller.serverOrigin
                token = ""
                selectedID = nil
                editingServer = true
            }.disabled(controller.busy).accessibilityIdentifier("ha-reconfigure")
            Text(text("This iPhone bridges commands while Charm is open and the server is reachable. Use the home bridge below for control when the app is closed.",
                      "ينقل الهاتف الأوامر عندما يكون Charm مفتوحًا ويمكن الوصول إلى الخادم. استخدم جسر المنزل أدناه للتحكم والتطبيق مغلق."))
                .font(.caption).foregroundStyle(.secondary)
            Button(text("Disconnect Home Assistant", "قطع اتصال Home Assistant"), role: .destructive) {
                Task { await controller.disconnect() }
            }.disabled(controller.busy).accessibilityIdentifier("ha-disconnect")
        }
    }

    private var bridgeSection: some View {
        Section(text("Always-on home bridge", "جسر المنزل الدائم")) {
            Text(text("Run the Charm home bridge on a computer at home to stay connected when this app is closed. Use this connection ID and a private bridge key.",
                      "شغّل جسر Charm المنزلي على حاسوب في المنزل للبقاء متصلًا عندما يكون التطبيق مغلقًا. استخدم معرّف الاتصال هذا ومفتاح جسر خاص."))
                .font(.caption)
            if let id = controller.connectionID {
                LabeledContent(text("Connection ID", "معرّف الاتصال")) {
                    Text(id.uuidString).font(.caption).textSelection(.enabled)
                }
            }
            Button(text("Generate bridge key", "إنشاء مفتاح الجسر")) {
                Task { await controller.createBridgeToken() }
            }.disabled(controller.busy).accessibilityIdentifier("ha-generate-bridge-key")
            if !controller.bridgeToken.isEmpty {
                Text(controller.bridgeToken).font(.caption.monospaced()).textSelection(.enabled).privacySensitive()
                Text(text("Copy this key into the private bridge configuration. It disappears when you leave this screen. Generating a new key revokes the previous one.",
                          "انسخ هذا المفتاح إلى إعداد الجسر الخاص. سيختفي عند مغادرة الشاشة. إنشاء مفتاح جديد يلغي المفتاح السابق."))
                    .font(.caption).foregroundStyle(.secondary)
            }
        }
    }

    @ViewBuilder private var inventorySections: some View {
        Section(text("Devices", "الأجهزة")) {
            ForEach(controller.devices, id: \.self) { device in
                VStack(alignment: .leading, spacing: 3) {
                    Text(device["name"] ?? "")
                    Text([device["area"], device["manufacturer"], device["model"]]
                        .compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: " · "))
                        .font(.caption).foregroundStyle(.secondary)
                }
                .accessibilityElement(children: .combine)
                .accessibilityIdentifier("ha-device-\(device["id"] ?? "")")
            }
        }
        Section(text("Entities", "الكيانات")) {
            TextField(text("Search name or room", "البحث بالاسم أو الغرفة"), text: $search)
                .focused($focusedField, equals: .search)
                .accessibilityIdentifier("ha-entity-search")
            ForEach(controller.entities.filter {
                search.isEmpty || ($0["name"] ?? "").localizedCaseInsensitiveContains(search) ||
                    ($0["area"] ?? "").localizedCaseInsensitiveContains(search)
            }, id: \.self) { entity in
                VStack(alignment: .leading, spacing: 3) {
                    Text(entity["name"] ?? "")
                    Text([entity["id"], entity["area"], entity["state"]].compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: " · "))
                        .font(.caption).foregroundStyle(.secondary)
                }
                .accessibilityElement(children: .combine)
                .accessibilityIdentifier("ha-entity-\(entity["id"] ?? "")")
            }
        }
    }
}
