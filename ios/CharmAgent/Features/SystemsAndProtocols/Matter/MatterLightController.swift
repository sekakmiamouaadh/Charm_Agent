import Combine
import Foundation
import Matter
import UIKit

struct MatterLight: Codable, Identifiable, Sendable {
    let id: UInt64
    var name: String
    var endpoint: UInt16
    var isOn: Bool?
    var brightness: Int?
    var reportedAt: Date?
    var brightnessReportedAt: Date? = nil
    var productName: String?
    var deviceType: UInt32?
    var kind: String?
    var supportsOnOff: Bool?
    var supportsLevel: Bool?
    var observedAttributes: [MatterAttributeValue]? = nil

    var channelKey: String { "\(id):\(endpoint)" }
}

struct MatterAttributeValue: Codable, Sendable {
    let clusterID: UInt32
    let attributeID: UInt32
    var value: String
    var reportedAt: Date
}

struct MatterCommandOutcome: Sendable {
    let confirmed: Bool
    let startedAt: Date
}

enum MatterLightError: LocalizedError {
    case signedOut, invalidCode, pairingInProgress, noController, noOnOffCluster
    case attestationRootsUnavailable, stateNotConfirmed

    var errorDescription: String? {
        switch self {
        case .signedOut: "Sign in to pair a Matter light."
        case .invalidCode: "Enter a valid Matter QR or manual setup code."
        case .pairingInProgress: "Finish pairing the current light first."
        case .noController: "Charm could not start its Matter controller on this iPhone."
        case .noOnOffCluster: "This endpoint does not expose an on/off switch."
        case .attestationRootsUnavailable: "Charm could not load the Matter device trust certificates."
        case .stateNotConfirmed: "The device did not confirm that change. Check its connection and try again."
        }
    }
}

private struct MatterPAARootBundle: Decodable {
    struct Certificate: Decodable {
        let der: Data
    }

    let certificates: [Certificate]

    static func load() throws -> [Data] {
        guard let url = Bundle.main.url(forResource: "matter-paa-roots", withExtension: "json"),
              let data = try? Data(contentsOf: url),
              let roots = try? JSONDecoder().decode(Self.self, from: data).certificates.map(\.der),
              !roots.isEmpty else {
            throw MatterLightError.attestationRootsUnavailable
        }
        return roots
    }
}

private struct MatterAttributeUpdate: Sendable {
    let endpoint: UInt16
    let cluster: UInt32
    let attribute: UInt32
    let value: String
    let number: Int?
}

/// Own-fabric, local-development Matter controller. The production onboarding
/// path must use MatterSupport and a setup extension; see the Matter README.
@MainActor
final class MatterLightController: NSObject, ObservableObject, MTRDeviceControllerDelegate, MTRDeviceDelegate {
    @Published private(set) var lights: [MatterLight] = []
    @Published private(set) var pairing = false
    @Published var status: String?

    private struct PendingPairing {
        let nodeID: UInt64
        let name: String
        let wifiSSID: String
        let wifiPassword: String
    }

    private var accountKey: String?
    private var accountEmail: String?
    private var controller: MTRDeviceController?
    private var storage: MatterDiskStorage?
    private var pending: PendingPairing?
    private var observedDevices: [UInt64: MTRDevice] = [:]
    private var reportRefreshes: [UInt64: Task<Void, Never>] = [:]
    private var discovering: Set<UInt64> = []
    private var recoveryTask: Task<Void, Never>?
    private let factory = MTRDeviceControllerFactory.sharedInstance()

    func selectAccount(_ email: String?) {
        let key = email.map(MatterIdentity.accountKey)
        guard key != accountKey else { return }
        for device in observedDevices.values {
            if #available(iOS 18.0, *) { device.remove(self) }
        }
        observedDevices.removeAll()
        reportRefreshes.values.forEach { $0.cancel() }
        reportRefreshes.removeAll()
        discovering.removeAll()
        recoveryTask?.cancel()
        recoveryTask = nil
        controller?.shutdown()
        controller = nil
        storage = nil
        pending = nil
        pairing = false
        status = nil
        accountKey = key
        accountEmail = email
        guard let key,
              let data = UserDefaults.standard.data(forKey: "charm.matter.lights.\(key)"),
              let saved = try? JSONDecoder().decode([MatterLight].self, from: data) else {
            lights = []
            return
        }
        // A cached power state is not evidence that a light is reachable now.
        lights = saved.map { light in
            var result = light
            result.isOn = nil
            result.brightness = nil
            result.reportedAt = nil
            result.brightnessReportedAt = nil
            result.observedAttributes = nil
            return result
        }
    }

    private func save() {
        guard let accountKey,
              let data = try? JSONEncoder().encode(lights) else { return }
        UserDefaults.standard.set(data, forKey: "charm.matter.lights.\(accountKey)")
    }

    func start(account: String) throws {
        guard !account.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            throw MatterLightError.signedOut
        }
        selectAccount(account)
        accountEmail = account
        if controller != nil { return }
        let identity = try MatterIdentity.loadOrCreate(account: account)
        let storage = self.storage ?? MatterDiskStorage()
        if !factory.isRunning {
            let factoryParams = MTRDeviceControllerFactoryParams(storage: storage)
            factoryParams.productAttestationAuthorityCertificates = try MatterPAARootBundle.load()
            try factory.start(factoryParams)
        }
        let params = MTRDeviceControllerStartupParams(
            ipk: identity.ipk,
            fabricID: NSNumber(value: identity.fabricID),
            nocSigner: identity.keypair
        )
        // 0xFFF1 is a shared Matter test VID, never a production Charm VID.
        params.vendorID = NSNumber(value: 0xFFF1)
        let controller: MTRDeviceController
        do {
            controller = try factory.createController(onNewFabric: params)
        } catch {
            controller = try factory.createController(onExistingFabric: params)
        }
        controller.setDeviceControllerDelegate(self, queue: .main)
        self.storage = storage
        self.controller = controller
        for light in lights { observe(id: light.id) }
    }

    private func observe(id: UInt64) {
        guard observedDevices[id] == nil, let controller else { return }
        let device = MTRDevice(nodeID: NSNumber(value: id), controller: controller)
        observedDevices[id] = device
        if #available(iOS 18.0, *) {
            device.add(self, queue: .main)
        } else {
            device.setDelegate(self, queue: .main)
        }
    }

    nonisolated func device(_ device: MTRDevice, stateChanged state: MTRDeviceState) {
        let identity = ObjectIdentifier(device)
        Task { @MainActor [weak self] in
            guard let self, let id = self.observedDevices.first(where: {
                ObjectIdentifier($0.value) == identity
            })?.key else { return }
            if state == .unreachable {
                for index in self.lights.indices where self.lights[index].id == id {
                    self.lights[index].isOn = nil
                    self.lights[index].brightness = nil
                    self.lights[index].reportedAt = nil
                    self.lights[index].brightnessReportedAt = nil
                }
                self.scheduleRecovery()
            } else if state == .reachable {
                self.scheduleReportRefresh(id: id)
            }
        }
    }

    nonisolated func device(_ device: MTRDevice,
                            receivedAttributeReport attributeReport: [[String: Any]]) {
        let updates: [MatterAttributeUpdate] = attributeReport.compactMap { report in
            guard let path = report[MTRAttributePathKey] as? MTRAttributePath,
                  let data = report[MTRDataKey] as? [String: Any] else { return nil }
            let raw = data[MTRValueKey]
            let value: String
            let number: Int?
            if let scalar = raw as? NSNumber {
                value = scalar.stringValue
                number = scalar.intValue
            } else if let scalar = raw as? String, scalar.count <= 100 {
                value = scalar
                number = nil
            } else {
                return nil
            }
            return MatterAttributeUpdate(endpoint: path.endpoint.uint16Value,
                                         cluster: path.cluster.uint32Value,
                                         attribute: path.attribute.uint32Value,
                                         value: value, number: number)
        }
        guard !updates.isEmpty else { return }
        let identity = ObjectIdentifier(device)
        Task { @MainActor [weak self] in
            guard let self, let id = self.observedDevices.first(where: {
                ObjectIdentifier($0.value) == identity
            })?.key else { return }
            for update in updates {
                guard let index = self.lights.firstIndex(where: {
                    $0.id == id && $0.endpoint == update.endpoint
                }) else { continue }
                let reportedAt = Date()
                var attributes = self.lights[index].observedAttributes ?? []
                attributes.removeAll { $0.clusterID == update.cluster &&
                    $0.attributeID == update.attribute }
                attributes.append(MatterAttributeValue(clusterID: update.cluster,
                                                       attributeID: update.attribute,
                                                       value: update.value, reportedAt: reportedAt))
                self.lights[index].observedAttributes = Array(attributes.suffix(32))
                if update.cluster == 6, update.attribute == 0, let number = update.number {
                    self.lights[index].isOn = number != 0
                    self.lights[index].reportedAt = reportedAt
                } else if update.cluster == 8, update.attribute == 0, let number = update.number {
                    self.lights[index].brightness = max(1, min(100,
                        Int(round(Double(number) / 2.54))))
                    self.lights[index].brightnessReportedAt = reportedAt
                }
            }
            self.save()
        }
    }

    nonisolated func device(_ device: MTRDevice,
                            receivedEventReport eventReport: [[String: Any]]) {}

    private func scheduleReportRefresh(id: UInt64) {
        reportRefreshes[id]?.cancel()
        reportRefreshes[id] = Task { [weak self] in
            try? await Task.sleep(for: .milliseconds(180))
            guard !Task.isCancelled else { return }
            await self?.refresh(id: id)
        }
    }

    private func scheduleRecovery() {
        guard recoveryTask == nil, accountEmail != nil else { return }
        recoveryTask = Task { [weak self] in
            try? await Task.sleep(for: .seconds(2))
            guard let self else { return }
            defer { self.recoveryTask = nil }
            guard !Task.isCancelled, UIApplication.shared.applicationState == .active,
                  self.lights.contains(where: { $0.isOn == nil }) else { return }
            do {
                try self.reconnect()
                for light in self.lights {
                    guard !Task.isCancelled else { return }
                    await self.refresh(id: light.id)
                }
            } catch {
                self.status = error.localizedDescription
            }
        }
    }

    func reconnect() throws {
        guard let accountEmail else { throw MatterLightError.signedOut }
        for device in observedDevices.values {
            if #available(iOS 18.0, *) { device.remove(self) }
        }
        observedDevices.removeAll()
        reportRefreshes.values.forEach { $0.cancel() }
        reportRefreshes.removeAll()
        controller?.shutdown()
        controller = nil
        try start(account: accountEmail)
    }

    private func isStaleMatterConnection(_ error: Error) -> Bool {
        return (error as NSError).code == 33_554_464
    }

    func pair(code: String, name: String, wifiSSID: String, wifiPassword: String,
              account: String) throws {
        guard !pairing else { throw MatterLightError.pairingInProgress }
        let trimmed = code.trimmingCharacters(in: .whitespacesAndNewlines)
        let payload: MTRSetupPayload
        if #available(iOS 17.6, *) {
            guard let parsed = MTRSetupPayload(payload: trimmed) else {
                throw MatterLightError.invalidCode
            }
            payload = parsed
        } else {
            do { payload = try MTRSetupPayload(onboardingPayload: trimmed) }
            catch { throw MatterLightError.invalidCode }
        }
        try start(account: account)
        guard let controller else { throw MatterLightError.noController }
        var nodeID = UInt64.random(in: 1...UInt64.max - 1)
        while lights.contains(where: { $0.id == nodeID }) {
            nodeID = UInt64.random(in: 1...UInt64.max - 1)
        }
        let cleanedName = name.trimmingCharacters(in: .whitespacesAndNewlines)
        pending = PendingPairing(nodeID: nodeID,
                                 name: cleanedName.isEmpty ? "Matter device" : cleanedName,
                                 wifiSSID: wifiSSID, wifiPassword: wifiPassword)
        pairing = true
        status = "Connecting to the Matter device…"
        do {
            try controller.setupCommissioningSession(with: payload,
                                                     newNodeID: NSNumber(value: nodeID))
        } catch {
            pending = nil
            pairing = false
            status = error.localizedDescription
            throw error
        }
    }

    nonisolated func controller(_ controller: MTRDeviceController,
                                commissioningSessionEstablishmentDone error: Error?) {
        let controllerID = ObjectIdentifier(controller)
        Task { @MainActor [weak self] in
            self?.didEstablishCommissioningSession(controllerID: controllerID, error: error)
        }
    }

    private func didEstablishCommissioningSession(controllerID: ObjectIdentifier, error: Error?) {
        guard let controller, ObjectIdentifier(controller) == controllerID,
              let pending else { return }
        if let error {
            failPairing(error.localizedDescription)
            return
        }
        let params = MTRCommissioningParameters()
        if !pending.wifiSSID.isEmpty {
            params.wifiSSID = Data(pending.wifiSSID.utf8)
            params.wifiCredentials = Data(pending.wifiPassword.utf8)
        }
        status = "Adding the device to Charm…"
        do {
            try controller.commissionNode(withID: NSNumber(value: pending.nodeID),
                                          commissioningParams: params)
        } catch {
            failPairing(error.localizedDescription)
        }
    }

    nonisolated func controller(_ controller: MTRDeviceController,
                                commissioningComplete error: Error?, nodeID: NSNumber?) {
        let controllerID = ObjectIdentifier(controller)
        let completedID = nodeID?.uint64Value
        Task { @MainActor [weak self] in
            self?.didCompleteCommissioning(controllerID: controllerID,
                                           error: error, nodeID: completedID)
        }
    }

    private func didCompleteCommissioning(controllerID: ObjectIdentifier,
                                          error: Error?, nodeID: UInt64?) {
        guard let controller, ObjectIdentifier(controller) == controllerID,
              let pending else { return }
        if let error {
            failPairing(error.localizedDescription)
            return
        }
        guard let nodeID, nodeID == pending.nodeID else {
            failPairing("The device returned an unexpected device ID.")
            return
        }
        // The node/fabric identity survives app updates. Discovery adds its endpoints.
        lights.append(MatterLight(id: pending.nodeID, name: pending.name,
                                  endpoint: 1, isOn: nil, brightness: nil,
                                  reportedAt: nil, productName: nil, deviceType: nil,
                                  kind: nil,
                                  supportsOnOff: nil, supportsLevel: nil))
        observe(id: pending.nodeID)
        save()
        self.pending = nil // Discard transient Wi-Fi credentials immediately.
        pairing = false
        status = "Device paired with Charm. Checking its controls…"
        Task { await refresh(id: nodeID) }
    }

    private func failPairing(_ message: String) {
        pending = nil
        pairing = false
        status = message
    }

    private func onOffCluster(nodeID: UInt64, endpoint: UInt16) throws -> MTRBaseClusterOnOff {
        guard let controller else { throw MatterLightError.noController }
        let device = MTRBaseDevice(nodeID: NSNumber(value: nodeID), controller: controller)
        guard let cluster = MTRBaseClusterOnOff(
            device: device, endpointID: NSNumber(value: endpoint), queue: .main
        ) else { throw MatterLightError.noOnOffCluster }
        return cluster
    }

    private func readPower(id: UInt64, endpoint: UInt16) async throws -> Bool {
        let cluster = try onOffCluster(nodeID: id, endpoint: endpoint)
        return try await cluster.readAttributeOnOff().boolValue
    }

    private func readBrightness(id: UInt64, endpoint: UInt16) async -> Int? {
        guard let controller else { return nil }
        let device = MTRBaseDevice(nodeID: NSNumber(value: id), controller: controller)
        guard let cluster = MTRBaseClusterLevelControl(
            device: device, endpointID: NSNumber(value: endpoint), queue: .main
        ) else { return nil }
        guard let value = try? await cluster.readAttributeCurrentLevel() else { return nil }
        return max(1, min(100, Int(round(value.doubleValue / 2.54))))
    }

    private func discover(id: UInt64) async {
        guard !discovering.contains(id), let controller,
              let previous = lights.first(where: { $0.id == id }) else { return }
        discovering.insert(id)
        defer { discovering.remove(id) }
        let device = MTRBaseDevice(nodeID: NSNumber(value: id), controller: controller)
        let root = MTRBaseClusterDescriptor(device: device, endpointID: NSNumber(value: 0),
                                            queue: .main)
        let parts = (try? await root?.readAttributePartsList()) ?? []
        let endpoints = Array(Set(parts.compactMap { value -> UInt16? in
            guard let number = value as? NSNumber,
                  number.intValue > 0, number.intValue <= 65535 else { return nil }
            return number.uint16Value
        })).sorted().prefix(50)
        let candidates = endpoints.isEmpty ? [previous.endpoint] : Array(endpoints)
        let basic = MTRBaseClusterBasicInformation(device: device, endpointID: NSNumber(value: 0),
                                                    queue: .main)
        let product = (try? await basic?.readAttributeProductName())?
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let vendor = (try? await basic?.readAttributeVendorName())?
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let detectedName: String? = if let product, !product.isEmpty {
            if let vendor, !vendor.isEmpty,
               !product.localizedCaseInsensitiveContains(vendor) {
                "\(vendor) \(product)"
            } else { product }
        } else { nil }
        let productName = detectedName ?? previous.productName
        let originalName = previous.name == "Matter light" || previous.name == "Matter device"
            ? (productName ?? "Matter device") : previous.name
        var discovered: [MatterLight] = []
        for endpoint in candidates {
            guard !Task.isCancelled else { return }
            let descriptor = MTRBaseClusterDescriptor(device: device,
                                                      endpointID: NSNumber(value: endpoint),
                                                      queue: .main)
            let servers = (try? await descriptor?.readAttributeServerList()) ?? []
            let types = (try? await descriptor?.readAttributeDeviceTypeList()) ?? []
            let type = (types.first as? MTRDescriptorClusterDeviceTypeStruct)?
                .deviceType.uint32Value
            let clusterIDs = Set(servers.compactMap { ($0 as? NSNumber)?.intValue })
            // If the Descriptor read failed, preserve the legacy endpoint and
            // let the direct On/Off read establish whether it works.
            let supportsPower = clusterIDs.contains(6) ||
                (servers.isEmpty && endpoint == previous.endpoint)
            let supportsLevel = clusterIDs.contains(8)
            let old = lights.first(where: { $0.id == id && $0.endpoint == endpoint })
            let label = candidates.count > 1 ? "\(originalName) · Switch \(endpoint)" : originalName
            discovered.append(MatterLight(
                id: id, name: old?.name == previous.name || old == nil ? label : old!.name,
                endpoint: endpoint, isOn: old?.isOn, brightness: old?.brightness,
                reportedAt: old?.reportedAt,
                brightnessReportedAt: old?.brightnessReportedAt,
                productName: productName,
                deviceType: type,
                kind: supportsLevel ? "light" : (supportsPower ? "switch" : "device"),
                supportsOnOff: supportsPower, supportsLevel: supportsLevel,
                observedAttributes: old?.observedAttributes
            ))
        }
        guard !Task.isCancelled, !discovered.isEmpty else { return }
        lights.removeAll { $0.id == id }
        lights.append(contentsOf: discovered)
        lights.sort { $0.id == $1.id ? $0.endpoint < $1.endpoint : $0.name < $1.name }
        save()
    }

    func rename(id: UInt64, endpoint: UInt16, to name: String) {
        let cleaned = String(name.trimmingCharacters(in: .whitespacesAndNewlines).prefix(100))
        guard !cleaned.isEmpty,
              let index = lights.firstIndex(where: { $0.id == id && $0.endpoint == endpoint })
        else { return }
        lights[index].name = cleaned
        save()
    }

    func refresh(id: UInt64) async {
        guard lights.contains(where: { $0.id == id }) else { return }
        if lights.contains(where: { $0.id == id && $0.supportsOnOff == nil }) {
            await discover(id: id)
        }
        for endpoint in lights.filter({ $0.id == id }).map(\.endpoint) {
            guard !Task.isCancelled else { return }
            guard let current = lights.firstIndex(where: { $0.id == id && $0.endpoint == endpoint }),
                  lights[current].supportsOnOff != false else { continue }
            let readStartedAt = Date()
            if let on = try? await readPower(id: id, endpoint: endpoint) {
                guard !Task.isCancelled else { return }
                let powerReportedAt = Date()
                let brightness = lights[current].supportsLevel == true
                    ? await readBrightness(id: id, endpoint: endpoint) : nil
                let brightnessReportedAt = brightness == nil ? nil : Date()
                guard !Task.isCancelled else { return }
                guard let current = lights.firstIndex(where: {
                    $0.id == id && $0.endpoint == endpoint
                }) else { continue }
                if lights[current].reportedAt.map({ $0 <= powerReportedAt }) ?? true {
                    lights[current].isOn = on
                    lights[current].reportedAt = powerReportedAt
                }
                if lights[current].brightnessReportedAt.map({
                    $0 <= (brightnessReportedAt ?? powerReportedAt)
                }) ?? true {
                    lights[current].brightness = brightness
                    lights[current].brightnessReportedAt = brightnessReportedAt
                }
            } else if let current = lights.firstIndex(where: {
                $0.id == id && $0.endpoint == endpoint
            }), lights[current].reportedAt.map({ $0 <= readStartedAt }) ?? true {
                lights[current].isOn = nil
                lights[current].brightness = nil
                lights[current].reportedAt = nil
                lights[current].brightnessReportedAt = nil
            }
        }
        guard !Task.isCancelled else { return }
        save()
        let controls = lights.filter { $0.id == id && $0.supportsOnOff != false }
        status = controls.isEmpty || controls.contains(where: { $0.isOn != nil }) ? nil :
            "Paired, but Charm could not read this device yet. Check its network and retry."
    }

    func setPower(id: UInt64, endpoint: UInt16, on: Bool) async throws -> MatterCommandOutcome {
        do {
            return try await sendPower(id: id, endpoint: endpoint, on: on)
        } catch {
            guard isStaleMatterConnection(error) else { throw error }
            try reconnect()
            return try await sendPower(id: id, endpoint: endpoint, on: on)
        }
    }

    private func sendPower(id: UInt64, endpoint: UInt16, on: Bool) async throws -> MatterCommandOutcome {
        guard let light = lights.first(where: { $0.id == id && $0.endpoint == endpoint }),
              light.supportsOnOff != false else {
            throw MatterLightError.noOnOffCluster
        }
        let cluster = try onOffCluster(nodeID: id, endpoint: endpoint)
        let startedAt = Date()
        if on { try await cluster.on() }
        else { try await cluster.off() }
        // The command response says the device accepted the request. Only a
        // later Matter report proves the resulting power state. Keep the
        // previous observation until the delegate or a read replaces it.
        if let index = lights.firstIndex(where: { $0.id == id && $0.endpoint == endpoint }) {
            if let reportedAt = lights[index].reportedAt, reportedAt > startedAt,
               lights[index].isOn != on {
                throw MatterLightError.stateNotConfirmed
            }
            if let reportedAt = lights[index].reportedAt, reportedAt > startedAt,
               lights[index].isOn == on {
                return MatterCommandOutcome(confirmed: true, startedAt: startedAt)
            }
        }
        return MatterCommandOutcome(confirmed: false, startedAt: startedAt)
    }

    func setBrightness(id: UInt64, endpoint: UInt16, percent: Int) async throws -> MatterCommandOutcome {
        do {
            return try await sendBrightness(id: id, endpoint: endpoint, percent: percent)
        } catch {
            guard isStaleMatterConnection(error) else { throw error }
            try reconnect()
            return try await sendBrightness(id: id, endpoint: endpoint, percent: percent)
        }
    }

    private func sendBrightness(id: UInt64, endpoint: UInt16,
                                percent: Int) async throws -> MatterCommandOutcome {
        guard let light = lights.first(where: { $0.id == id && $0.endpoint == endpoint }),
              light.supportsLevel == true, let controller else {
            throw MatterLightError.noController
        }
        let device = MTRBaseDevice(nodeID: NSNumber(value: id), controller: controller)
        guard let cluster = MTRBaseClusterLevelControl(
            device: device, endpointID: NSNumber(value: endpoint), queue: .main
        ) else { throw MatterLightError.noOnOffCluster }
        let params = MTRLevelControlClusterMoveToLevelWithOnOffParams()
        params.level = NSNumber(value: max(1, min(254, Int(round(Double(percent) * 2.54)))))
        params.transitionTime = 0
        let startedAt = Date()
        try await cluster.moveToLevelWithOnOff(with: params)
        guard let confirmed = await readBrightness(id: id, endpoint: endpoint) else {
            return MatterCommandOutcome(confirmed: false, startedAt: startedAt)
        }
        guard abs(confirmed - max(1, min(100, percent))) <= 1 else {
            throw MatterLightError.stateNotConfirmed
        }
        if let index = lights.firstIndex(where: { $0.id == id && $0.endpoint == endpoint }) {
            lights[index].brightness = confirmed
            lights[index].brightnessReportedAt = Date()
            save()
        }
        return MatterCommandOutcome(confirmed: true, startedAt: startedAt)
    }
}
