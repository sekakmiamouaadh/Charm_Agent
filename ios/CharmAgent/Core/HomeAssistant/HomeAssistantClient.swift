import Foundation
import Security

struct HomeAssistantCredentials: Codable {
    let url: String
    let token: String
    let connectionID: UUID
}

@MainActor
protocol HomeAssistantCredentialStoring {
    func load() throws -> HomeAssistantCredentials?
    func save(_ credentials: HomeAssistantCredentials) throws
    func clear() throws
}

@MainActor
protocol HomeAssistantServing: AnyObject {
    var baseURL: URL { get }
    func snapshot() async throws -> [String: Any]
    func call(entityID: String, domain: String, service: String, data: [String: Any]) async throws -> HomeAssistantCallResult
    func call(entityID: String, domain: String, service: String, data: [String: Any],
              onAccepted: @MainActor () async -> Void) async throws -> HomeAssistantCallResult
    func stateChanges() -> AsyncThrowingStream<HomeAssistantStateUpdate, Error>
    func readState(entityID: String) async throws -> HomeAssistantStateChange?
    func cancel()
}

extension HomeAssistantServing {
    func readState(entityID: String) async throws -> HomeAssistantStateChange? { nil }

    func call(entityID: String, domain: String, service: String, data: [String: Any],
              onAccepted: @MainActor () async -> Void) async throws -> HomeAssistantCallResult {
        let outcome = try await call(entityID: entityID, domain: domain, service: service, data: data)
        if outcome.accepted && outcome.serviceCalled { await onAccepted() }
        return outcome
    }
}

/// A read performed after a service response is evidence of reported state,
/// never proof that a physical device completed an action.
struct HomeAssistantStateChange {
    let entityID: String
    let state: String
    let attributes: [String: Any]
    let receivedAt: Date

    var payload: [String: Any] { payload(at: Date()) }

    func payload(at now: Date) -> [String: Any] {
        ["entity_id": entityID, "state": state, "attributes": attributes,
         "age_seconds": max(0, now.timeIntervalSince(receivedAt))]
    }
}

struct HomeAssistantStateUpdate {
    let states: [HomeAssistantStateChange]
    let baseline: Bool
    let recovery: Bool

    init(states: [HomeAssistantStateChange], baseline: Bool, recovery: Bool = false) {
        self.states = states
        self.baseline = baseline
        self.recovery = recovery
    }
}

struct HomeAssistantCallResult {
    let accepted: Bool
    let observation: HomeAssistantStateChange?
    let serviceCalled: Bool
    let failureCode: String?

    init(accepted: Bool, observation: HomeAssistantStateChange?, serviceCalled: Bool = true, failureCode: String? = nil) {
        self.accepted = accepted
        self.observation = observation
        self.serviceCalled = serviceCalled
        self.failureCode = failureCode
    }
}

struct HomeAssistantKeychain: HomeAssistantCredentialStoring {
    let account: String
    private var query: [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: "net.charmtechnology.home-assistant.\(CharmServer.selected.origin.absoluteString)",
         kSecAttrAccount as String: account.lowercased()]
    }
    func load() throws -> HomeAssistantCredentials? {
        var request = query
        request[kSecReturnData as String] = true
        request[kSecMatchLimit as String] = kSecMatchLimitOne
        var result: CFTypeRef?
        let status = SecItemCopyMatching(request as CFDictionary, &result)
        if status == errSecItemNotFound { return nil }
        guard status == errSecSuccess, let data = result as? Data else {
            throw CharmError.message("Could not read the Home Assistant keychain.")
        }
        return try JSONDecoder().decode(HomeAssistantCredentials.self, from: data)
    }
    func save(_ credentials: HomeAssistantCredentials) throws {
        let data = try JSONEncoder().encode(credentials)
        let status = SecItemUpdate(query as CFDictionary, [kSecValueData as String: data] as CFDictionary)
        if status == errSecSuccess { return }
        guard status == errSecItemNotFound else { throw CharmError.message("Could not save Home Assistant securely.") }
        var request = query
        request[kSecValueData as String] = data
        request[kSecAttrAccessible as String] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
        guard SecItemAdd(request as CFDictionary, nil) == errSecSuccess else {
            throw CharmError.message("Could not save Home Assistant securely.")
        }
    }
    func clear() throws {
        let status = SecItemDelete(query as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else {
            throw CharmError.message("Could not remove Home Assistant credentials.")
        }
    }
}

private final class HomeAssistantNoRedirects: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

/// Short-lived authenticated connections. No token is sent to the Charm backend.
@MainActor
final class HomeAssistantClient: HomeAssistantServing {
    let baseURL: URL
    private let token: String
    private let session: URLSession
    private let observationSession: URLSession
    private let noRedirects = HomeAssistantNoRedirects()
    private var sockets = [URLSessionWebSocketTask]()

    static func validatedURL(_ input: String) throws -> URL {
        guard var parts = URLComponents(string: input.trimmingCharacters(in: .whitespacesAndNewlines)),
              ["http", "https"].contains(parts.scheme?.lowercased() ?? ""),
              let host = parts.host, !host.isEmpty,
              parts.user == nil, parts.password == nil, parts.query == nil, parts.fragment == nil,
              parts.path.isEmpty || parts.path == "/" else {
            throw CharmError.message("Enter the Home Assistant origin, for example http://homeassistant.local:8123.")
        }
        parts.scheme = parts.scheme?.lowercased()
        parts.host = host.lowercased()
        parts.path = ""
        guard let url = parts.url else {
            throw CharmError.message("Enter a valid Home Assistant server address.")
        }
        return url
    }

    init(url: String, token: String, configuration: URLSessionConfiguration = .ephemeral) throws {
        baseURL = try Self.validatedURL(url)
        guard !token.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            throw CharmError.message("Enter your Home Assistant long-lived access token.")
        }
        self.token = token.trimmingCharacters(in: .whitespacesAndNewlines)
        let configuration = configuration.copy() as! URLSessionConfiguration
        configuration.httpShouldSetCookies = false
        configuration.httpCookieStorage = nil
        configuration.timeoutIntervalForRequest = 15
        configuration.timeoutIntervalForResource = 30
        session = URLSession(configuration: configuration, delegate: noRedirects, delegateQueue: nil)
        let observationConfiguration = configuration.copy() as! URLSessionConfiguration
        observationConfiguration.urlCache = nil
        observationConfiguration.timeoutIntervalForRequest = 2
        observationConfiguration.timeoutIntervalForResource = 2
        observationSession = URLSession(configuration: observationConfiguration, delegate: noRedirects, delegateQueue: nil)
    }

    func cancel() {
        sockets.forEach { $0.cancel(with: .goingAway, reason: nil) }
        sockets.removeAll()
        session.invalidateAndCancel()
        observationSession.invalidateAndCancel()
    }

    private func receive(_ socket: URLSessionWebSocketTask) async throws -> [String: Any] {
        let message = try await socket.receive()
        let data: Data
        switch message {
        case .data(let value): data = value
        case .string(let value): data = Data(value.utf8)
        @unknown default: throw CharmError.message("Unsupported Home Assistant response.")
        }
        guard let value = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw CharmError.message("Invalid Home Assistant response.")
        }
        return value
    }

    private func send(_ value: [String: Any], to socket: URLSessionWebSocketTask) async throws {
        let data = try JSONSerialization.data(withJSONObject: value)
        try await socket.send(.string(String(decoding: data, as: UTF8.self)))
    }

    func snapshot() async throws -> [String: Any] {
        var url = URLComponents(url: baseURL, resolvingAgainstBaseURL: false)!
        url.scheme = baseURL.scheme == "https" ? "wss" : "ws"
        url.path = "/api/websocket"
        let socket = session.webSocketTask(with: url.url!)
        socket.maximumMessageSize = 8_000_000
        sockets.append(socket)
        socket.resume()
        let timeout = Task {
            do { try await Task.sleep(for: .seconds(25)) } catch { return }
            socket.cancel(with: .goingAway, reason: nil)
        }
        defer {
            timeout.cancel()
            socket.cancel(with: .normalClosure, reason: nil)
            sockets.removeAll { $0 === socket }
        }
        guard try await receive(socket)["type"] as? String == "auth_required" else {
            throw CharmError.message("This server did not identify itself as Home Assistant.")
        }
        try await send(["type": "auth", "access_token": token], to: socket)
        guard try await receive(socket)["type"] as? String == "auth_ok" else {
            throw CharmError.message("Home Assistant rejected the access token.")
        }
        var results = [String: Any]()
        let commands = ["config/area_registry/list", "config/device_registry/list",
                        "config/entity_registry/list", "get_services", "get_states"]
        var fetchedAt = Date()
        for (index, command) in commands.enumerated() {
            try Task.checkCancellation()
            try await send(["id": index + 1, "type": command], to: socket)
            let response = try await receive(socket)
            guard response["id"] as? Int == index + 1, response["success"] as? Bool == true,
                  let result = response["result"] else {
                throw CharmError.message("Home Assistant could not read the complete registry. Check account permissions.")
            }
            results[command] = result
            if command == "get_states" { fetchedAt = Date() }
        }
        guard let areas = results[commands[0]] as? [[String: Any]],
              let devices = results[commands[1]] as? [[String: Any]],
              let registry = results[commands[2]] as? [[String: Any]],
              let services = results[commands[3]] as? [String: Any],
              let states = results[commands[4]] as? [[String: Any]] else {
            throw CharmError.message("Home Assistant returned an incomplete inventory.")
        }
        return Self.makeSnapshot(areas: areas, devices: devices, registry: registry,
                                 states: states, services: services, age: Date().timeIntervalSince(fetchedAt))
    }

    static func makeSnapshot(areas: [[String: Any]], devices: [[String: Any]],
                             registry: [[String: Any]], states: [[String: Any]],
                             services: [String: Any], age: Double) -> [String: Any] {
        let areaNames = Dictionary(areas.compactMap { row -> (String, String)? in
            guard let id = row["area_id"] as? String else { return nil }
            return (id, row["name"] as? String ?? "")
        }, uniquingKeysWith: { _, last in last })
        let deviceRows: [[String: Any]] = devices.compactMap { row in
            guard let id = row["id"] as? String else { return nil }
            return ["id": id, "name": row["name_by_user"] as? String ?? row["name"] as? String ?? id,
                    "area": areaNames[row["area_id"] as? String ?? ""] ?? "",
                    "manufacturer": row["manufacturer"] as? String ?? "", "model": row["model"] as? String ?? ""]
        }
        let deviceAreas = Dictionary(deviceRows.map { ($0["id"] as! String, $0["area"] as! String) },
                                     uniquingKeysWith: { _, last in last })
        let stateMap = Dictionary(states.compactMap { row -> (String, [String: Any])? in
            guard let id = row["entity_id"] as? String else { return nil }
            return (id, row)
        }, uniquingKeysWith: { _, last in last })
        var registryMap = Dictionary(registry.compactMap { row -> (String, [String: Any])? in
            guard let id = row["entity_id"] as? String else { return nil }
            return (id, row)
        }, uniquingKeysWith: { _, last in last })
        for id in stateMap.keys where registryMap[id] == nil { registryMap[id] = ["entity_id": id] }
        let entities: [[String: Any]] = registryMap.keys.sorted().map { id in
            let entry = registryMap[id]!
            let state = stateMap[id]
            let attributes = state?["attributes"] as? [String: Any] ?? [:]
            let device = entry["device_id"] as? String
            // Filter in the client too: unrelated attributes never leave home.
            let safe = attributes.filter { HomeAssistantClient.attributeKeys.contains($0.key) }
            return ["entity_id": id, "device_id": device as Any? ?? NSNull(),
                    "name": entry["name"] as? String ?? attributes["friendly_name"] as? String ?? entry["original_name"] as? String ?? id,
                    "area": areaNames[entry["area_id"] as? String ?? ""] ?? deviceAreas[device ?? ""] ?? "",
                    "disabled": entry["disabled_by"] is String,
                    "state": state?["state"] as? String ?? "unknown", "attributes": safe,
                    "age_seconds": state != nil ? max(0, age) as Any : NSNull()]
        }
        return ["devices": deviceRows, "entities": entities, "services": services, "inventory_only": true]
    }

    static let attributeKeys: Set<String> = ["supported_features", "device_class", "unit_of_measurement", "brightness",
        "color_mode", "supported_color_modes", "rgb_color", "color_temp_kelvin", "min_color_temp_kelvin",
        "max_color_temp_kelvin", "temperature", "current_temperature", "target_temp_high", "target_temp_low",
        "min_temp", "max_temp", "hvac_modes", "hvac_action", "fan_modes", "preset_modes", "percentage",
        "current_position", "volume_level", "is_volume_muted", "source_list", "options", "min", "max", "step", "battery_level",
        "fan_mode", "preset_mode", "source", "option"]

    static func stateChange(_ value: [String: Any], receivedAt: Date = Date()) -> HomeAssistantStateChange? {
        guard let entity = value["entity_id"] as? String,
              entity.range(of: "^[a-z0-9_]+\\.[a-z0-9_]+$", options: .regularExpression) != nil,
              let state = value["state"] as? String, state.count <= 255 else { return nil }
        let attributes = value["attributes"] as? [String: Any] ?? [:]
        return HomeAssistantStateChange(entityID: entity, state: state,
            attributes: attributes.filter { attributeKeys.contains($0.key) }, receivedAt: receivedAt)
    }

    /// Each subscription has its own authenticated socket. Inventory reads and
    /// queued controls continue independently while this receiver waits.
    func stateChanges() -> AsyncThrowingStream<HomeAssistantStateUpdate, Error> {
        AsyncThrowingStream(bufferingPolicy: .bufferingOldest(512)) { continuation in
            var url = URLComponents(url: self.baseURL, resolvingAgainstBaseURL: false)!
            url.scheme = self.baseURL.scheme == "https" ? "wss" : "ws"
            url.path = "/api/websocket"
            let socket = self.session.webSocketTask(with: url.url!)
            socket.maximumMessageSize = 8_000_000
            self.sockets.append(socket)
            let receiver = Task { [weak self] in
                guard let self else { continuation.finish(); return }
                socket.resume()
                var refresher: Task<Void, Never>?
                let timeout = Task {
                    do { try await Task.sleep(for: .seconds(15)) } catch { return }
                    socket.cancel(with: .goingAway, reason: nil)
                }
                defer {
                    timeout.cancel()
                    refresher?.cancel()
                    socket.cancel(with: .normalClosure, reason: nil)
                    self.sockets.removeAll { $0 === socket }
                }
                do {
                    guard try await self.receive(socket)["type"] as? String == "auth_required" else {
                        throw CharmError.message("Invalid Home Assistant event connection.")
                    }
                    try await self.send(["type": "auth", "access_token": self.token], to: socket)
                    guard try await self.receive(socket)["type"] as? String == "auth_ok" else {
                        throw CharmError.message("Home Assistant rejected the access token.")
                    }
                    try await self.send(["id": 1, "type": "subscribe_events", "event_type": "state_changed"], to: socket)
                    let subscribed = try await self.receive(socket)
                    guard subscribed["id"] as? Int == 1, subscribed["success"] as? Bool == true else {
                        throw CharmError.message("Home Assistant could not subscribe to state changes.")
                    }
                    // Subscribe first, then establish a fresh baseline on this
                    // same ordered socket. Events before this baseline are not
                    // replayed as new automation transitions after reconnect.
                    try await self.send(["id": 2, "type": "get_states"], to: socket)
                    while true {
                        let message = try await self.receive(socket)
                        if message["id"] as? Int == 2, message["type"] as? String == "result" {
                            guard message["success"] as? Bool == true,
                                  let values = message["result"] as? [[String: Any]] else {
                                throw CharmError.message("Home Assistant could not read the event baseline.")
                            }
                            let states = values.compactMap { Self.stateChange($0) }
                            continuation.yield(HomeAssistantStateUpdate(states: states, baseline: true, recovery: true))
                            break
                        }
                    }
                    timeout.cancel()
                    var nextID = 2
                    var pendingRefresh: Int?
                    refresher = Task {
                        while !Task.isCancelled {
                            do {
                                try await Task.sleep(for: .seconds(15))
                                // A missing refresh response is a broken feed,
                                // even if unrelated events still arrive.
                                guard pendingRefresh == nil else {
                                    socket.cancel(with: .goingAway, reason: nil)
                                    return
                                }
                                nextID += 1
                                pendingRefresh = nextID
                                try await self.send(["id": nextID, "type": "get_states"], to: socket)
                            } catch {
                                if !Task.isCancelled { socket.cancel(with: .goingAway, reason: nil) }
                                return
                            }
                        }
                    }
                    while !Task.isCancelled {
                        let message = try await self.receive(socket)
                        if message["type"] as? String == "result", let id = message["id"] as? Int,
                           id == pendingRefresh {
                            guard message["success"] as? Bool == true,
                                  let values = message["result"] as? [[String: Any]] else {
                                throw CharmError.message("Home Assistant state refresh failed.")
                            }
                            pendingRefresh = nil
                            let states = values.compactMap { Self.stateChange($0) }
                            if case .dropped = continuation.yield(HomeAssistantStateUpdate(states: states, baseline: true)) {
                                throw CharmError.message("Home Assistant events exceeded the delivery buffer.")
                            }
                            continue
                        }
                        guard message["type"] as? String == "event", message["id"] as? Int == 1,
                              let event = message["event"] as? [String: Any],
                              event["event_type"] as? String == "state_changed",
                              let data = event["data"] as? [String: Any],
                              let state = data["new_state"] as? [String: Any],
                              let change = Self.stateChange(state),
                              data["entity_id"] as? String == change.entityID else { continue }
                        // Overflow is an explicit recovery condition, never an
                        // unnoticed loss of an A -> B -> A transition.
                        if case .dropped = continuation.yield(HomeAssistantStateUpdate(states: [change], baseline: false)) {
                            throw CharmError.message("Home Assistant events exceeded the delivery buffer.")
                        }
                    }
                    continuation.finish()
                } catch { continuation.finish(throwing: error) }
            }
            continuation.onTermination = { _ in
                receiver.cancel()
                socket.cancel(with: .goingAway, reason: nil)
            }
        }
    }

    func call(entityID: String, domain: String, service: String, data: [String: Any]) async throws -> HomeAssistantCallResult {
        try await call(entityID: entityID, domain: domain, service: service, data: data, onAccepted: {})
    }

    func call(entityID: String, domain: String, service: String, data: [String: Any],
              onAccepted: @MainActor () async -> Void) async throws -> HomeAssistantCallResult {
        guard entityID.hasPrefix(domain + "."),
              entityID.range(of: "^[a-z0-9_]+\\.[a-z0-9_]+$", options: .regularExpression) != nil,
              domain.range(of: "^[a-z0-9_]+$", options: .regularExpression) != nil,
              service.range(of: "^[a-z0-9_]+$", options: .regularExpression) != nil,
              Set(data.keys).isDisjoint(with: ["entity_id", "device_id", "area_id", "floor_id", "label_id", "target"]) else {
            throw CharmError.message("Invalid Home Assistant command target.")
        }
        if domain == "media_player", ["turn_on", "turn_off", "volume_mute"].contains(service) {
            let state = try? await readState(entityID: entityID)
            if let state, Self.preflightSatisfied(service: service, data: data, state: state) {
                return HomeAssistantCallResult(accepted: true, observation: state, serviceCalled: false)
            }
            // Some TV integrations send a toggle underneath turn_off/mute.
            // Never issue those commands blindly when the required state read failed.
            let unavailable = ["unknown", "unavailable"].contains(state?.state ?? "unknown")
            let missingMuteState = service == "volume_mute" &&
                (state?.state == "off" || (state?.attributes["is_volume_muted"] as? Bool) == nil)
            if service != "turn_on", unavailable || missingMuteState {
                return HomeAssistantCallResult(accepted: false, observation: nil,
                                               serviceCalled: false, failureCode: "preflight_unavailable")
            }
        }
        var request = URLRequest(url: baseURL.appendingPathComponent("api/services/\(domain)/\(service)"))
        request.httpMethod = "POST"
        request.setValue("Bearer " + token, forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONSerialization.data(withJSONObject: data.merging(["entity_id": entityID]) { _, new in new })
        let (_, response) = try await session.data(for: request)
        guard let response = response as? HTTPURLResponse else { throw URLError(.badServerResponse) }
        if (400..<500).contains(response.statusCode) {
            return HomeAssistantCallResult(accepted: false, observation: nil)
        }
        guard (200..<300).contains(response.statusCode) else { throw URLError(.badServerResponse) }
        // The bridge can persist acceptance now; a missing or slow feedback
        // read must not keep an acknowledged service marked as still started.
        await onAccepted()
        // The service is never retried. A missing/failed read keeps its accepted
        // outcome and cannot be mistaken for a failed physical action.
        var observation: HomeAssistantStateChange?
        if !Task.isCancelled { observation = try? await readState(entityID: entityID) }
        return HomeAssistantCallResult(accepted: true, observation: observation)
    }

    static func preflightSatisfied(service: String, data: [String: Any], state: HomeAssistantStateChange) -> Bool {
        if data.isEmpty && service == "turn_off" { return state.state == "off" }
        if data.isEmpty && service == "turn_on" { return ["on", "idle", "playing", "paused", "buffering"].contains(state.state) }
        if service == "volume_mute", Set(data.keys) == Set(["is_volume_muted"]),
           !["unknown", "unavailable", "off"].contains(state.state),
           let requested = data["is_volume_muted"] as? Bool,
           let current = state.attributes["is_volume_muted"] as? Bool { return requested == current }
        return false
    }

    func readState(entityID: String) async throws -> HomeAssistantStateChange? {
        guard entityID.range(of: "^[a-z0-9_]+\\.[a-z0-9_]+$", options: .regularExpression) != nil else {
            throw CharmError.message("Invalid Home Assistant command target.")
        }
        var read = URLRequest(url: baseURL.appendingPathComponent("api/states/\(entityID)"))
        read.cachePolicy = .reloadIgnoringLocalCacheData
        read.timeoutInterval = 2
        read.setValue("Bearer " + token, forHTTPHeaderField: "Authorization")
        let (body, response) = try await observationSession.data(for: read)
        guard let response = response as? HTTPURLResponse, response.statusCode == 200,
              body.count <= 1_000_000,
              let value = try JSONSerialization.jsonObject(with: body) as? [String: Any],
              let state = Self.stateChange(value), state.entityID == entityID else { return nil }
        return state
    }
}
