import AVFoundation
import SwiftUI

struct MatterDevicesView: View {
    @ObservedObject var model: AppModel
    @ObservedObject private var matter: MatterLightController
    @Environment(\.colorScheme) private var colorScheme
    @State private var adding = false
    @State private var error: String?

    init(model: AppModel) {
        self.model = model
        self.matter = model.matter
    }

    private var arabic: Bool { model.arabic }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                if let message = matter.status {
                    Text(message)
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                }

                if matter.lights.contains(where: { $0.supportsOnOff != false && $0.isOn == nil }) {
                    Button(arabic ? "إعادة الاتصال" : "Retry connection") {
                        Task {
                            do {
                                try matter.reconnect()
                                for id in Set(matter.lights.map(\.id)) { await matter.refresh(id: id) }
                            } catch { self.error = error.localizedDescription }
                        }
                    }
                    .font(.footnote.weight(.medium))
                }

                if matter.lights.isEmpty {
                    VStack(spacing: 15) {
                        Image(systemName: "switch.2")
                            .font(.system(size: 38, weight: .ultraLight))
                            .foregroundStyle(.secondary)
                        Text(arabic ? "لا توجد أجهزة بعد" : "No devices yet")
                            .font(.system(size: 23, weight: .semibold))
                        Text(arabic
                             ? "أضف جهاز Matter عبر رمز QR أو رمز الإعداد اليدوي."
                             : "Add a Matter device with its QR or manual setup code.")
                            .font(.subheadline)
                            .multilineTextAlignment(.center)
                            .foregroundStyle(.secondary)
                        Button(arabic ? "إضافة جهاز" : "Add a device") { adding = true }
                            .buttonStyle(.borderedProminent)
                            .tint(.primary)
                    }
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 75)
                } else {
                    Text(arabic ? "الأجهزة المقترنة" : "PAIRED DEVICES")
                        .font(.system(size: 11, weight: .semibold))
                        .tracking(1.5)
                        .foregroundStyle(.secondary)
                    ForEach(matter.lights, id: \.channelKey) { light in
                        MatterLightRow(light: light, matter: matter)
                    }
                }

                Text(arabic
                     ? "تُحفظ هذه الأجهزة في شبكة Charm الخاصة بها، ولا تُضاف إلى Apple Home."
                     : "These devices belong to Charm’s own Matter network and are not added to Apple Home. Available controls depend on each device’s Matter clusters.")
                    .font(.footnote)
                    .foregroundStyle(.secondary)
                    .padding(.top, 8)
            }
            .frame(maxWidth: 520)
            .padding(24)
            .frame(maxWidth: .infinity)
        }
        .background(CharmPalette.background(light: colorScheme == .light).ignoresSafeArea())
        .navigationTitle(arabic ? "الأجهزة" : "Devices")
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            ToolbarItem(placement: .topBarTrailing) {
                Button { adding = true } label: { Image(systemName: "plus") }
                    .accessibilityLabel(arabic ? "إضافة جهاز" : "Add device")
            }
        }
        .sheet(isPresented: $adding) {
            MatterAddLightView(model: model, matter: matter)
        }
        .alert("Matter", isPresented: Binding(
            get: { error != nil }, set: { if !$0 { error = nil } }
        )) {
            Button("OK") { error = nil }
        } message: { Text(error ?? "") }
        .task {
            guard !matter.lights.isEmpty else { return }
            do {
                try matter.start(account: model.accountName)
                for id in Set(matter.lights.map(\.id)) { await matter.refresh(id: id) }
            } catch { self.error = error.localizedDescription }
        }
    }
}

private struct MatterLightRow: View {
    let light: MatterLight
    @ObservedObject var matter: MatterLightController
    @Environment(\.colorScheme) private var colorScheme
    @State private var pending = false
    @State private var error: String?
    @State private var brightness = 50.0
    @State private var renaming = false
    @State private var proposedName = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 14) {
                Image(systemName: light.kind == "light" ?
                      (light.isOn == true ? "lightbulb.fill" : "lightbulb") : "switch.2")
                    .font(.title3)
                    .frame(width: 36)
                VStack(alignment: .leading, spacing: 3) {
                    Text(light.name).font(.headline)
                    Text(light.supportsOnOff == false ? "Controls coming later" :
                         (light.isOn == nil ? "Checking connection…" :
                          (light.isOn == true ? "On" : "Off")))
                        .font(.footnote).foregroundStyle(.secondary)
                    if let product = light.productName {
                        Text("\(product) · Endpoint \(light.endpoint)")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                }
                Spacer()
                Button { proposedName = light.name; renaming = true } label: {
                    Image(systemName: "pencil")
                }
                .accessibilityLabel("Rename \(light.name)")
                if light.supportsOnOff != false {
                    Toggle(light.name, isOn: Binding(
                    get: { light.isOn ?? false },
                    set: { desired in
                        pending = true
                        Task {
                            do { try await matter.setPower(id: light.id,
                                                           endpoint: light.endpoint, on: desired) }
                            catch { self.error = error.localizedDescription }
                            pending = false
                        }
                    }
                    ))
                    .labelsHidden()
                    .disabled(pending || light.isOn == nil)
                }
            }
            if renaming {
                HStack {
                    TextField("Control name", text: $proposedName)
                    Button("Save") {
                        matter.rename(id: light.id, endpoint: light.endpoint, to: proposedName)
                        renaming = false
                    }
                }
            }
            if let level = light.brightness {
                HStack {
                    Image(systemName: "sun.min")
                    Slider(value: $brightness, in: 1...100, step: 1) { editing in
                        guard !editing else { return }
                        Task {
                            do { try await matter.setBrightness(id: light.id,
                                                                 endpoint: light.endpoint,
                                                                 percent: Int(brightness)) }
                            catch { self.error = error.localizedDescription }
                        }
                    }
                    Image(systemName: "sun.max")
                }
                .font(.footnote)
                .foregroundStyle(.secondary)
                .onAppear { brightness = Double(level) }
                .onChange(of: level) { _, new in brightness = Double(new) }
            }
        }
        .padding(18)
        .background(RoundedRectangle(cornerRadius: 22, style: .continuous)
            .fill(CharmPalette.bubble(light: colorScheme == .light)))
        .alert("Light", isPresented: Binding(
            get: { error != nil }, set: { if !$0 { error = nil } }
        )) {
            Button("OK") { error = nil }
        } message: { Text(error ?? "") }
    }
}

private struct MatterAddLightView: View {
    @ObservedObject var model: AppModel
    @ObservedObject var matter: MatterLightController
    @Environment(\.dismiss) private var dismiss
    @State private var code = ""
    @State private var name = ""
    @State private var wifiSSID = ""
    @State private var wifiPassword = ""
    @State private var scannerVisible = false
    @State private var error: String?

    var body: some View {
        NavigationStack {
            Form {
                Section("Matter setup code") {
                    TextField("QR or manual code", text: $code)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                    Button {
                        Task {
                            if await AVCaptureDevice.requestAccess(for: .video) {
                                scannerVisible = true
                            } else {
                                self.error = "Allow camera access in iPhone Settings to scan the Matter code."
                            }
                        }
                    } label: {
                        Label("Scan QR code", systemImage: "qrcode.viewfinder")
                    }
                }
                Section("Device") {
                    TextField("Optional name (otherwise detected automatically)", text: $name)
                }
                Section {
                    TextField("Wi-Fi network name", text: $wifiSSID)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                    SecureField("Wi-Fi password", text: $wifiPassword)
                } header: { Text("Wi-Fi, if required") }
                  footer: { Text("For a Matter Wi-Fi device, enter the network it should join. Leave this blank for devices that do not need Wi-Fi credentials. Credentials are used only during pairing and are not saved by Charm.") }

                Section {
                    Button("Pair with Charm") {
                        do {
                            try matter.pair(code: code, name: name,
                                            wifiSSID: wifiSSID, wifiPassword: wifiPassword,
                                            account: model.accountName)
                        } catch { self.error = error.localizedDescription }
                    }
                    .disabled(code.isEmpty || (!wifiPassword.isEmpty && wifiSSID.isEmpty) || matter.pairing)
                }
                if matter.pairing || matter.status != nil {
                    Section {
                        if matter.pairing { ProgressView() }
                        Text(matter.status ?? "").font(.footnote)
                    }
                }
            }
            .navigationTitle("Add Matter device")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    Button("Done") { dismiss() }
                }
            }
            .sheet(isPresented: $scannerVisible) {
                NavigationStack {
                    MatterQRScanner { value in
                        code = value
                        scannerVisible = false
                    }
                    .ignoresSafeArea()
                    .navigationTitle("Scan Matter code")
                    .toolbar {
                        ToolbarItem(placement: .topBarTrailing) {
                            Button("Cancel") { scannerVisible = false }
                        }
                    }
                }
            }
            .onChange(of: matter.lights.count) { _, count in
                if count > 0 && !matter.pairing { dismiss() }
            }
            .alert("Pairing", isPresented: Binding(
                get: { error != nil }, set: { if !$0 { error = nil } }
            )) {
                Button("OK") { error = nil }
            } message: { Text(error ?? "") }
        }
    }
}
