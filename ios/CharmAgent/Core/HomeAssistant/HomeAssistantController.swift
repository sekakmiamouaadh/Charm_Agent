import CryptoKit
import Foundation
import SwiftUI
import UIKit

struct DiscoveredHomeAssistant: Identifiable {
    let id: String
    let name: String
    let url: String
}

protocol HomeAssistantBackend: AnyObject {
    func homeAssistant(_ endpoint: String, payload: [String: Any]) async throws -> [String: Any]
}

extension CharmAPI: HomeAssistantBackend {}

@MainActor
final class HomeAssistantController: NSObject, ObservableObject, NetServiceBrowserDelegate, NetServiceDelegate {
    @Published var discovered = [DiscoveredHomeAssistant]()
    @Published var status = ""
    @Published private(set) var commandFeedback = ""
    @Published var busy = false
    @Published private(set) var paired = false
    @Published private(set) var connected = false
    @Published private(set) var serverOrigin = ""
    @Published var deviceCount = 0
    @Published var entityCount = 0
    @Published var entities = [[String: String]]()
    @Published var devices = [[String: String]]()
    @Published var bridgeToken = ""
    @Published var connectionID: UUID?
    private let api: any HomeAssistantBackend
    private let makeClient: @MainActor (String, String) throws -> any HomeAssistantServing
    private let makeKeychain: @MainActor (String) -> any HomeAssistantCredentialStoring
    private let runsBridge: Bool
    private let isActive: @MainActor () -> Bool
    private let browser = NetServiceBrowser()
    private var services = [NetService]()
    private var credentials: HomeAssistantCredentials?
    private var client: (any HomeAssistantServing)?
    private var account = ""
    private var generation = 0
    private var bridgeTask: Task<Void, Never>?
    private var inventoryTask: Task<Void, Never>?
    private var eventTask: Task<Void, Never>?
    private var eventReceiverTask: Task<Void, Never>?
    private var stateUploadTask: Task<Void, Never>?
    private var feedbackTasks = [UUID: Task<Void, Never>]()
    private var feedbackEntities = [UUID: String]()
    private var latestCommandID: UUID?
    private var stateRevision = 0
    private var activeCommands = 0
    private var stateWritesInFlight = 0
    private var lastInventorySync = Date.distantPast
    private var latestStates = [String: HomeAssistantStateChange]()
    private var pendingStates = [(state: HomeAssistantStateChange, baseline: Bool)]()
    private var pendingLiveCount = 0
    private var eventEpoch = 0

    init(api: any HomeAssistantBackend,
         makeClient: @escaping @MainActor (String, String) throws -> any HomeAssistantServing = {
             try HomeAssistantClient(url: $0, token: $1)
         },
         makeKeychain: @escaping @MainActor (String) -> any HomeAssistantCredentialStoring = {
             HomeAssistantKeychain(account: $0)
         },
         runsBridge: Bool = true,
         isActive: @escaping @MainActor () -> Bool = { UIApplication.shared.applicationState == .active }) {
        self.api = api
        self.makeClient = makeClient
        self.makeKeychain = makeKeychain
        self.runsBridge = runsBridge
        self.isActive = isActive
        super.init()
    }

    func discover() {
        browser.stop()
        services.forEach { $0.stop() }
        services.removeAll()
        discovered.removeAll()
        browser.delegate = self
        browser.searchForServices(ofType: "_home-assistant._tcp.", inDomain: "local.")
        status = "Searching your local network. You can also enter an address manually."
    }

    func stopDiscovery() { browser.stop(); services.forEach { $0.stop() } }

    func netServiceBrowser(_ browser: NetServiceBrowser, didFind service: NetService, moreComing: Bool) {
        services.append(service)
        service.delegate = self
        service.resolve(withTimeout: 5)
    }

    func netServiceBrowser(_ browser: NetServiceBrowser, didRemove service: NetService, moreComing: Bool) {
        services.removeAll { $0 == service }
        discovered.removeAll { $0.name == service.name }
    }

    func netServiceBrowser(_ browser: NetServiceBrowser, didNotSearch errorDict: [String: NSNumber]) {
        status = "Discovery is unavailable. Allow Local Network access in iOS Settings, or enter the server address."
    }

    func netServiceDidResolveAddress(_ sender: NetService) {
        guard let host = sender.hostName, sender.port > 0 else { return }
        let txt = sender.txtRecordData().map(NetService.dictionary(fromTXTRecord:)) ?? [:]
        func field(_ key: String) -> String { txt[key].flatMap { String(data: $0, encoding: .utf8) } ?? "" }
        guard field("landingpage") != "True" else { return }
        var parts = URLComponents()
        parts.scheme = "http"
        parts.host = host.hasSuffix(".") ? String(host.dropLast()) : host
        parts.port = sender.port
        let advertised = field("internal_url")
        let url = (try? HomeAssistantClient.validatedURL(advertised))?.absoluteString ?? parts.url?.absoluteString
        guard let url else { return }
        let id = field("uuid").isEmpty ? url : field("uuid")
        discovered.removeAll { $0.id == id }
        discovered.append(DiscoveredHomeAssistant(id: id, name: sender.name, url: url))
        status = "Select your Home Assistant server and enter its access token."
    }

    func selectAccount(_ email: String?) {
        generation += 1
        cancelBridgeTasks()
        client?.cancel()
        client = nil
        stopDiscovery()
        discovered.removeAll()
        credentials = nil
        connectionID = nil
        bridgeToken = ""
        paired = false
        connected = false
        serverOrigin = ""
        busy = false
        entities.removeAll()
        devices.removeAll()
        entityCount = 0
        deviceCount = 0
        latestStates.removeAll()
        pendingStates.removeAll()
        pendingLiveCount = 0
        lastInventorySync = .distantPast
        activeCommands = 0
        status = ""
        account = email ?? ""
        guard !account.isEmpty else { return }
        do {
            if let saved = try makeKeychain(account).load() {
                credentials = saved
                connectionID = saved.connectionID
                paired = true
                serverOrigin = saved.url
                client = try makeClient(saved.url, saved.token)
                status = "Saved server. Checking the connection…"
                startBridge()
            }
        } catch { status = error.localizedDescription }
    }

    @discardableResult
    func connect(url: String, token: String, instanceID: String?, name: String) async -> Bool {
        guard canBegin() else { return false }
        guard !paired else {
            status = "A Home Assistant server is already saved. Use Change server or Reconnect."
            return false
        }
        return await establish(url: url, token: token, instanceID: instanceID, name: name, replacing: false)
    }

    /// Validate the candidate first, then revoke the old bridge before replacing it.
    /// A failed revocation must leave the original saved connection intact.
    /// True means the replacement was saved; connected separately reports sync health.
    @discardableResult
    func reconfigure(url: String, token: String, instanceID: String?, name: String) async -> Bool {
        guard canBegin() else { return false }
        return await establish(url: url, token: token, instanceID: instanceID, name: name, replacing: true)
    }

    private func canBegin() -> Bool {
        guard !account.isEmpty else {
            status = "Sign in to your Charm account before connecting Home Assistant."
            return false
        }
        guard !busy else {
            status = "A Home Assistant request is already in progress. Please wait."
            return false
        }
        return true
    }

    private func pauseBridge() {
        generation += 1
        cancelBridgeTasks()
        client?.cancel()
        client = nil
        connected = false
    }

    private func establish(url: String, token: String, instanceID: String?, name: String,
                           replacing: Bool) async -> Bool {
        pauseBridge()
        busy = true
        let expected = generation
        let owner = account
        defer { if generation == expected { busy = false } }
        var candidate: (any HomeAssistantServing)?
        var pairingSaved = false
        do {
            let server = try makeClient(url, token)
            candidate = server
            // Keep a reference so sign-out cancels even an in-flight setup.
            client = server
            let snapshot = try await server.snapshot()
            guard generation == expected else { server.cancel(); return false }
            if replacing, let old = credentials {
                _ = try await api.homeAssistant("\(old.connectionID.uuidString.lowercased())/settings/", payload: ["action": "disconnect"])
                guard generation == expected else { server.cancel(); return false }
                try makeKeychain(owner).clear()
                credentials = nil
                connectionID = nil
                paired = false
                serverOrigin = ""
                devices.removeAll()
                entities.removeAll()
                deviceCount = 0
                entityCount = 0
                bridgeToken = ""
                latestStates.removeAll()
            }
            let fallbackID = SHA256.hash(data: Data(server.baseURL.absoluteString.lowercased().utf8))
                .map { String(format: "%02x", $0) }.joined()
            let response = try await api.homeAssistant("setup/", payload: [
                "instance_id": instanceID ?? fallbackID, "name": String(name.prefix(100))])
            guard generation == expected else { server.cancel(); return false }
            guard let rawID = response["connection_id"] as? String, let id = UUID(uuidString: rawID) else {
                throw CharmError.message("Charm did not return a valid Home Assistant connection. Please retry.")
            }
            let saved = HomeAssistantCredentials(url: server.baseURL.absoluteString,
                                                token: token.trimmingCharacters(in: .whitespacesAndNewlines), connectionID: id)
            try makeKeychain(owner).save(saved)
            credentials = saved
            connectionID = id
            paired = true
            serverOrigin = saved.url
            pairingSaved = true
            let result = try await api.homeAssistant("\(id.uuidString.lowercased())/sync/", payload: snapshot)
            guard generation == expected else { return false }
            showSnapshot(snapshot, result: result)
            startBridge()
            return true
        } catch {
            if generation == expected {
                status = error.localizedDescription
                connected = false
                candidate?.cancel()
                client = nil
            }
            // The edit form should close once the replacement is durable. A
            // failed initial sync can then use Retry without revoking it again.
            return generation == expected && replacing && pairingSaved
        }
    }

    func retryConnection() async {
        guard canBegin() else { return }
        guard let saved = credentials else {
            status = "Enter your Home Assistant server address and access token to connect."
            return
        }
        pauseBridge()
        busy = true
        let expected = generation
        defer { if generation == expected { busy = false } }
        do {
            let server = try makeClient(saved.url, saved.token)
            client = server
            let snapshot = try await server.snapshot()
            guard generation == expected else { server.cancel(); return }
            let result = try await api.homeAssistant("\(saved.connectionID.uuidString.lowercased())/sync/", payload: snapshot)
            guard generation == expected else { return }
            showSnapshot(snapshot, result: result)
            startBridge()
        } catch {
            if generation == expected {
                client?.cancel()
                client = nil
                connected = false
                status = "Could not reconnect. \(error.localizedDescription)"
            }
        }
    }

    func disconnect() async {
        guard canBegin(), let saved = credentials else { return }
        pauseBridge()
        busy = true
        let expected = generation
        defer { if generation == expected { busy = false } }
        do {
            _ = try await api.homeAssistant("\(saved.connectionID.uuidString.lowercased())/settings/", payload: ["action": "disconnect"])
            guard expected == generation else { return }
            try makeKeychain(account).clear()
            let owner = account
            selectAccount(nil)
            account = owner
            status = "Disconnected. The server revoked the always-on bridge key."
        } catch { if expected == generation { status = error.localizedDescription } }
    }

    func createBridgeToken() async {
        guard let saved = credentials, !busy else { return }
        busy = true
        let expected = generation
        defer { if generation == expected { busy = false } }
        do {
            let result = try await api.homeAssistant("\(saved.connectionID.uuidString.lowercased())/settings/",
                                                     payload: ["action": "rotate_bridge_token"])
            guard expected == generation else { return }
            bridgeToken = result["bridge_token"] as? String ?? ""
        } catch { if expected == generation { status = error.localizedDescription } }
    }

    private func showSnapshot(_ snapshot: [String: Any], result: [String: Any]) {
        connected = true
        lastInventorySync = Date()
        deviceCount = result["devices"] as? Int ?? 0
        entityCount = result["entities"] as? Int ?? 0
        devices = (snapshot["devices"] as? [[String: Any]] ?? []).map {
            ["id": $0["id"] as? String ?? "", "name": $0["name"] as? String ?? "",
             "area": $0["area"] as? String ?? "", "manufacturer": $0["manufacturer"] as? String ?? "",
             "model": $0["model"] as? String ?? ""]
        }
        entities = (snapshot["entities"] as? [[String: Any]] ?? []).map {
            ["id": $0["entity_id"] as? String ?? "", "name": $0["name"] as? String ?? "",
             "area": $0["area"] as? String ?? "", "state": $0["state"] as? String ?? "unknown"]
        }
        let now = Date()
        for row in snapshot["entities"] as? [[String: Any]] ?? [] {
            guard let id = row["entity_id"] as? String,
                  let age = row["age_seconds"] as? Double,
                  let latest = latestStates[id], now.addingTimeInterval(-age) >= latest.receivedAt else { continue }
            latestStates.removeValue(forKey: id)
        }
        for state in latestStates.values { applyState(state) }
        status = result["memory_saved"] as? Bool == true
            ? "Inventory synced to your account and memory."
            : "Inventory synced. Memory indexing is pending and will retry if unavailable."
    }

    /// Discard any socket backlog accumulated while iOS suspended the app.
    /// Reattachment starts with a no-trigger baseline; controls keep their
    /// existing one-start receipts and are never replayed.
    func resumeAfterBackground() {
        guard paired, client != nil else { return }
        eventReceiverTask?.cancel()
        lastInventorySync = .distantPast
    }

    private func cancelBridgeTasks() {
        feedbackTasks.values.forEach { $0.cancel() }
        feedbackTasks.removeAll()
        feedbackEntities.removeAll()
        latestCommandID = nil
        commandFeedback = ""
        bridgeTask?.cancel(); bridgeTask = nil
        inventoryTask?.cancel(); inventoryTask = nil
        eventTask?.cancel(); eventTask = nil
        eventReceiverTask?.cancel(); eventReceiverTask = nil
        stateUploadTask?.cancel(); stateUploadTask = nil
        pendingStates.removeAll()
        pendingLiveCount = 0
        activeCommands = 0
        stateWritesInFlight = 0
        stateRevision += 1
        eventEpoch += 1
    }

    private var canBridge: Bool {
        !busy && isActive()
    }

    private func applyState(_ state: HomeAssistantStateChange) {
        guard let index = entities.firstIndex(where: { $0["id"] == state.entityID }) else { return }
        entities[index]["state"] = state.state
    }

    private func startBridge() {
        guard runsBridge else { return }
        cancelBridgeTasks()
        let expected = generation
        // Inventory work can take seconds. It must never sit in front of the
        // control queue or the state event receiver.
        inventoryTask = Task { [weak self] in
            while let self, self.generation == expected, !Task.isCancelled,
                  let saved = self.credentials, let server = self.client {
                if self.canBridge && Date().timeIntervalSince(self.lastInventorySync) >= 15 {
                    let revision = self.stateRevision
                    let fetchedAt = Date()
                    do {
                        var snapshot = try await server.snapshot()
                        guard self.generation == expected, !Task.isCancelled else { return }
                        guard self.activeCommands == 0, self.pendingStates.isEmpty,
                              self.stateWritesInFlight == 0, revision == self.stateRevision else {
                            try await Task.sleep(for: .milliseconds(250))
                            continue
                        }
                        // Include transport elapsed time so the backend can
                        // fence an older full snapshot against newer events.
                        snapshot["entities"] = (snapshot["entities"] as? [[String: Any]] ?? []).map { row in
                            var row = row
                            if let age = row["age_seconds"] as? Double {
                                row["age_seconds"] = age + Date().timeIntervalSince(fetchedAt)
                            }
                            return row
                        }
                        let result = try await self.api.homeAssistant("\(saved.connectionID.uuidString.lowercased())/sync/", payload: snapshot)
                        guard self.generation == expected, !Task.isCancelled else { return }
                        self.lastInventorySync = Date()
                        // A command/event may have arrived while sync was in
                        // flight. Never overwrite its fresher local state.
                        if revision == self.stateRevision { self.showSnapshot(snapshot, result: result) }
                    } catch {
                        guard self.generation == expected, !Task.isCancelled else { return }
                        self.connected = false
                        self.status = "Inventory refresh unavailable. \(error.localizedDescription)"
                    }
                }
                do { try await Task.sleep(for: .seconds(1)) } catch { return }
            }
        }
        bridgeTask = Task { [weak self] in
            let clock = ContinuousClock()
            while let self, self.generation == expected, !Task.isCancelled,
                  let saved = self.credentials, let server = self.client {
                let started = clock.now
                do {
                    if self.canBridge {
                        let result = try await self.api.homeAssistant("\(saved.connectionID.uuidString.lowercased())/poll/", payload: [:])
                        guard self.generation == expected, !Task.isCancelled else { return }
                        for command in result["commands"] as? [[String: Any]] ?? [] {
                            guard self.generation == expected, !Task.isCancelled else { return }
                            guard self.canBridge else { break }
                            await self.executeCommand(command, saved: saved, server: server, expected: expected)
                        }
                    } else if !self.isActive() { self.connected = false }
                } catch {
                    guard self.generation == expected, !Task.isCancelled else { return }
                    self.status = "Control bridge unavailable. \(error.localizedDescription)"
                }
                do { try await clock.sleep(until: started.advanced(by: .milliseconds(750))) } catch { return }
            }
        }
        startStateEvents(expected: expected)
    }

    private func executeCommand(_ command: [String: Any], saved: HomeAssistantCredentials,
                                server: any HomeAssistantServing, expected: Int) async {
        guard let rawID = command["id"] as? String, let commandID = UUID(uuidString: rawID),
              let entity = command["entity_id"] as? String, let domain = command["domain"] as? String,
              let service = command["service"] as? String, let data = command["data"] as? [String: Any] else { return }
        let endpoint = "\(saved.connectionID.uuidString.lowercased())/commands/\(commandID.uuidString.lowercased())/"
        do {
            // A sent ID may be redelivered after a lost poll. Only this atomic
            // single-start grant permits execution; never retry it or the service.
            _ = try await api.homeAssistant(endpoint, payload: ["status": "started"])
            guard generation == expected, !Task.isCancelled, canBridge else { return }
            latestCommandID = commandID
            commandFeedback = "Command sent. Waiting for Home Assistant's response."
            for id in feedbackEntities.filter({ $0.value == entity }).keys {
                feedbackTasks.removeValue(forKey: id)?.cancel()
                feedbackEntities.removeValue(forKey: id)
            }
            stateRevision += 1
            activeCommands += 1
            defer {
                if generation == expected { activeCommands -= 1; stateRevision += 1 }
            }
            var receipt: [String: Any]
            var acceptanceReceipt: [String: Any]?
            do {
                let outcome = try await server.call(entityID: entity, domain: domain, service: service, data: data,
                    onAccepted: { [weak self] in
                        guard let self else { return }
                        acceptanceReceipt = await self.sendCommandReceipt(endpoint, payload: ["status": "accepted"], expected: expected)
                    })
                guard generation == expected, !Task.isCancelled else { return }
                receipt = ["status": outcome.accepted ? "accepted" : "failed"]
                if let code = outcome.failureCode { receipt["failure_code"] = code }
                if let observation = outcome.observation, observation.entityID == entity {
                    var payload = observation.payload
                    payload[outcome.serviceCalled ? "after_service" : "before_service"] = true
                    receipt["observation"] = payload
                    latestStates[entity] = observation
                    applyState(observation)
                } else if outcome.accepted, let acceptanceReceipt {
                    if acceptanceReceipt["status"] as? String == "accepted",
                       acceptanceReceipt["state_confirmation_supported"] as? Bool != false {
                        watchCommand(commandID, endpoint: endpoint, entity: entity, server: server, expected: expected)
                    }
                    return
                }
            } catch { receipt = ["status": "uncertain"] }
            guard generation == expected, !Task.isCancelled else { return }
            let result = await sendCommandReceipt(endpoint, payload: receipt, expected: expected)
            if result?["status"] as? String == "accepted",
               result?["state_confirmation_supported"] as? Bool != false {
                watchCommand(commandID, endpoint: endpoint, entity: entity, server: server, expected: expected)
            }
        } catch {
            guard generation == expected, !Task.isCancelled else { return }
            // Isolate one denied/lost start so later unstarted commands in the
            // same poll can proceed. No external action runs on this failure.
            status = "Command feedback unavailable. \(error.localizedDescription)"
        }
    }

    /// Retry read-only feedback independently; never replay the HA service or
    /// hold up the next command while an integration settles to its new state.
    private func watchCommand(_ id: UUID, endpoint: String, entity: String,
                              server: any HomeAssistantServing, expected: Int) {
        feedbackTasks[id]?.cancel()
        feedbackEntities[id] = entity
        feedbackTasks[id] = Task { [weak self] in
            guard let self else { return }
            defer {
                if self.generation == expected {
                    self.feedbackTasks.removeValue(forKey: id)
                    self.feedbackEntities.removeValue(forKey: id)
                }
            }
            let deadline = ContinuousClock.now.advanced(by: .seconds(5))
            while self.generation == expected, !Task.isCancelled, self.canBridge, ContinuousClock.now < deadline {
                do { try await Task.sleep(for: .milliseconds(250)) } catch { return }
                guard self.generation == expected, !Task.isCancelled, self.canBridge else { return }
                let observation = try? await server.readState(entityID: entity)
                guard self.generation == expected, !Task.isCancelled, self.canBridge else { return }
                var payload: [String: Any] = ["status": "accepted"]
                if let observation, observation.entityID == entity {
                    var state = observation.payload
                    state["after_service"] = true
                    payload["observation"] = state
                    self.latestStates[entity] = observation
                    self.applyState(observation)
                }
                // Even if the GET fails, this retrieves confirmation from the
                // independent HA state-event stream through the receipt endpoint.
                let result = await self.sendCommandReceipt(endpoint, payload: payload, expected: expected)
                if let status = result?["status"] as? String, status != "accepted" { return }
            }
            if self.generation == expected, !Task.isCancelled, self.latestCommandID == id {
                self.commandFeedback = "Home Assistant accepted the command, but has not confirmed the requested state yet."
            }
        }
    }

    private func sendCommandReceipt(_ endpoint: String, payload: [String: Any], expected: Int) async -> [String: Any]? {
        let started = Date()
        for attempt in 0..<2 {
            guard generation == expected, !Task.isCancelled else { return nil }
            do {
                let result = try await api.homeAssistant(endpoint, payload: payload)
                guard generation == expected, !Task.isCancelled else { return nil }
                if let latestCommandID, !endpoint.contains(latestCommandID.uuidString.lowercased()) { return result }
                if result["failure_code"] as? String == "preflight_unavailable" {
                    commandFeedback = "Home Assistant's state could not be checked. No command was sent."
                } else if result["already_in_requested_state"] as? Bool == true {
                    commandFeedback = "Home Assistant already reports the requested state. No command was needed."
                } else if result["reported_state_verified"] as? Bool == true {
                    commandFeedback = "Home Assistant confirmed the requested state."
                } else if result["acknowledged"] as? Bool == true,
                          result["state_confirmation_supported"] as? Bool == false {
                    commandFeedback = "Home Assistant acknowledged the command."
                } else if result["status"] as? String == "accepted" {
                    commandFeedback = "Home Assistant accepted the command. Waiting for its state report."
                } else if result["status"] as? String == "failed" {
                    commandFeedback = "Home Assistant rejected the command."
                } else if result["status"] as? String == "uncertain" {
                    commandFeedback = "Home Assistant's response was lost. Check the device before retrying."
                }
                return result
            } catch {
                guard generation == expected, !Task.isCancelled else { return nil }
                if attempt == 1 || Date().timeIntervalSince(started) >= 2 {
                    status = "Command receipt unavailable. \(error.localizedDescription)"
                    return nil
                }
                do { try await Task.sleep(for: .milliseconds(100)) } catch { return nil }
            }
        }
        return nil
    }

    private func startStateEvents(expected: Int) {
        eventTask = Task { [weak self] in
            var failures = 0
            while let self, self.generation == expected, !Task.isCancelled, let server = self.client {
                if !self.canBridge {
                    do { try await Task.sleep(for: .seconds(1)) } catch { return }
                    continue
                }
                self.eventEpoch += 1
                self.pendingStates.removeAll()
                self.pendingLiveCount = 0
                let refreshInventory = failures > 0 || !self.connected
                self.eventReceiverTask = Task { [weak self] in
                    guard let self else { return }
                    do {
                        for try await update in server.stateChanges() {
                            guard self.generation == expected, !Task.isCancelled else { return }
                            let known = Set(self.entities.compactMap { $0["id"] })
                            let states = update.states.filter { known.contains($0.entityID) }
                            for state in states {
                                self.latestStates[state.entityID] = state
                                self.applyState(state)
                                self.stateRevision += 1
                            }
                            if update.recovery {
                                self.pendingStates.removeAll()
                                self.pendingLiveCount = 0
                                if refreshInventory { self.lastInventorySync = .distantPast }
                            }
                            if update.baseline { failures = 0 }
                            // Baselines and live events share one FIFO. A
                            // periodic refresh cannot overtake an earlier
                            // A -> B -> A transition waiting for the backend.
                            self.pendingStates.append(contentsOf: states.map { ($0, update.baseline) })
                            if !update.baseline { self.pendingLiveCount += states.count }
                            if self.pendingLiveCount > 512 || self.pendingStates.count > 20_512 {
                                throw CharmError.message("State delivery buffer is full. Reading a fresh baseline.")
                            }
                        }
                    } catch {
                        guard self.generation == expected, !Task.isCancelled else { return }
                        self.status = "State feedback reconnecting. \(error.localizedDescription)"
                    }
                }
                await self.eventReceiverTask?.value
                guard self.generation == expected, !Task.isCancelled else { return }
                self.eventReceiverTask = nil
                self.eventEpoch += 1
                self.pendingStates.removeAll()
                self.pendingLiveCount = 0
                self.lastInventorySync = .distantPast
                failures = min(failures + 1, 5)
                do { try await Task.sleep(for: .seconds(min(8, 1 << (failures - 1)))) } catch { return }
            }
        }
        stateUploadTask = Task { [weak self] in
            while let self, self.generation == expected, !Task.isCancelled, let saved = self.credentials {
                guard self.canBridge, let first = self.pendingStates.first else {
                    do { try await Task.sleep(for: .milliseconds(100)) } catch { return }
                    continue
                }
                let baseline = first.baseline
                let count = min(100, self.pendingStates.prefix { $0.baseline == baseline }.count)
                // One reference time preserves ordering even for events
                // received only microseconds apart.
                let createdAt = Date()
                let states = self.pendingStates.prefix(count).map { $0.state.payload(at: createdAt) }
                self.pendingStates.removeFirst(count)
                if !baseline { self.pendingLiveCount -= count }
                let epoch = self.eventEpoch
                let delivered = await self.sendStateBatch(states, baseline: baseline,
                    saved: saved, expected: expected, epoch: epoch, createdAt: createdAt)
                if !delivered && self.eventEpoch == epoch {
                    // Do not resurrect old transitions after an outage. A new
                    // subscription reads a baseline before delivering events.
                    self.pendingStates.removeAll()
                    self.pendingLiveCount = 0
                    self.eventReceiverTask?.cancel()
                    self.lastInventorySync = .distantPast
                }
            }
        }
    }

    private func sendStateBatch(_ states: [[String: Any]], baseline: Bool,
                                saved: HomeAssistantCredentials, expected: Int, epoch: Int, createdAt: Date) async -> Bool {
        // Modern inventory snapshots set inventory_only:true and cannot move
        // provider state or the automation cursor. They must not delay FIFO
        // event feedback while a metadata upload is slow or unavailable.
        guard generation == expected, !Task.isCancelled, eventEpoch == epoch,
              Date().timeIntervalSince(createdAt) <= 30 else { return false }
        stateWritesInFlight += 1
        defer { if generation == expected { stateWritesInFlight -= 1 } }
        let batchID = UUID().uuidString.lowercased()
        repeat {
            guard generation == expected, !Task.isCancelled, eventEpoch == epoch else { return false }
            do {
                _ = try await api.homeAssistant("\(saved.connectionID.uuidString.lowercased())/states/", payload: [
                    "batch_id": batchID, "states": states, "baseline": baseline,
                    "batch_age_seconds": max(0, Date().timeIntervalSince(createdAt))])
                return generation == expected && !Task.isCancelled && eventEpoch == epoch
            } catch {
                guard generation == expected, !Task.isCancelled else { return false }
                do { try await Task.sleep(for: .milliseconds(250)) } catch { return false }
            }
        } while Date().timeIntervalSince(createdAt) < 2
        return false
    }

}
