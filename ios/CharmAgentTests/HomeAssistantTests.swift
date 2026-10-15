import XCTest
@testable import CharmAgent

@MainActor
final class HomeAssistantTests: XCTestCase {
    func testOriginsRejectCredentialsQueriesAndPaths() throws {
        XCTAssertEqual(try HomeAssistantClient.validatedURL("http://homeassistant.local:8123").host, "homeassistant.local")
        for value in ["file:///tmp/home", "https://user:secret@example.com", "https://example.com/?token=x",
                      "https://example.com/api", "https://example.com/#token", "example.com"] {
            XCTAssertThrowsError(try HomeAssistantClient.validatedURL(value))
        }
        XCTAssertEqual(try HomeAssistantClient.validatedURL(" HTTP://HomeAssistant.LOCAL:8123/ ").absoluteString,
                       "http://homeassistant.local:8123")
    }

    func testRegistrySnapshotKeepsAllDomainsAndDisabledAndUnregisteredEntities() throws {
        let result = HomeAssistantClient.makeSnapshot(
            areas: [["area_id": "room", "name": "Living room"]],
            devices: [["id": "box", "name": "Bridge", "area_id": "room"], ["id": "empty", "name": "No entities"]],
            registry: [["entity_id": "light.desk", "device_id": "box"],
                       ["entity_id": "sensor.disabled", "disabled_by": "user"]],
            states: [["entity_id": "light.desk", "state": "off", "attributes": [
                "friendly_name": "Desk", "brightness": 42, "access_token": "never-upload",
                "entity_picture": "https://example.com/?auth=secret"]],
                ["entity_id": "climate.unregistered", "state": "cool"]],
            services: [:], age: 3)
        XCTAssertEqual(result["inventory_only"] as? Bool, true,
                       "Metadata snapshots must not race ordered state-event reports")
        XCTAssertEqual((result["devices"] as? [[String: Any]])?.count, 2)
        let entities = try XCTUnwrap(result["entities"] as? [[String: Any]])
        XCTAssertEqual(entities.count, 3)
        let light = try XCTUnwrap(entities.first { $0["entity_id"] as? String == "light.desk" })
        XCTAssertEqual(light["area"] as? String, "Living room")
        XCTAssertEqual(light["age_seconds"] as? Double, 3)
        XCTAssertEqual((light["attributes"] as? [String: Any])?["brightness"] as? Int, 42)
        XCTAssertNil((light["attributes"] as? [String: Any])?["access_token"])
        XCTAssertNil((light["attributes"] as? [String: Any])?["entity_picture"])
        let disabled = try XCTUnwrap(entities.first { $0["entity_id"] as? String == "sensor.disabled" })
        XCTAssertEqual(disabled["disabled"] as? Bool, true)
        XCTAssertTrue(disabled["age_seconds"] is NSNull)
    }

    func testConnectWithoutAccountReportsSignInAndDoesNotContactServers() async {
        let fixture = ControllerFixture()
        let controller = fixture.controller()
        let result = await controller.connect(url: fixture.origin, token: "token", instanceID: nil, name: "Home")
        XCTAssertFalse(result)
        XCTAssertTrue(controller.status.contains("Sign in"))
        XCTAssertTrue(fixture.backend.calls.isEmpty)
        XCTAssertTrue(fixture.clients.isEmpty)
    }

    func testBusyConnectReportsPendingRequest() async {
        let fixture = ControllerFixture()
        let controller = fixture.controller()
        controller.selectAccount("owner@example.com")
        controller.busy = true
        let result = await controller.connect(url: fixture.origin, token: "token", instanceID: nil, name: "Home")
        XCTAssertFalse(result)
        XCTAssertTrue(controller.status.contains("in progress"))
        XCTAssertTrue(fixture.backend.calls.isEmpty)
    }

    func testRestoredCredentialsArePairedButNotClaimedOnline() {
        let fixture = ControllerFixture(saved: true)
        let controller = fixture.controller()
        controller.selectAccount("owner@example.com")
        XCTAssertTrue(controller.paired)
        XCTAssertFalse(controller.connected)
        XCTAssertEqual(controller.serverOrigin, fixture.origin)
        XCTAssertEqual(controller.connectionID, fixture.backend.connectionID)
        XCTAssertEqual(controller.entityCount, 0)
    }

    func testInvalidOriginAndRejectedTokenDoNotRegisterConnection() async {
        let fixture = ControllerFixture()
        let controller = fixture.controller()
        controller.selectAccount("owner@example.com")
        let invalid = await controller.connect(url: "homeassistant.local:8123", token: "token", instanceID: nil, name: "Home")
        XCTAssertFalse(invalid)
        XCTAssertTrue(controller.status.contains("origin"))
        fixture.snapshotError = CharmError.message("Home Assistant rejected the access token.")
        let rejected = await controller.connect(url: fixture.origin, token: "expired-token", instanceID: nil, name: "Home")
        XCTAssertFalse(rejected)
        XCTAssertTrue(controller.status.contains("rejected"))
        XCTAssertFalse(controller.paired)
        XCTAssertFalse(controller.connected)
        XCTAssertNil(fixture.store.saved)
        XCTAssertTrue(fixture.backend.calls.isEmpty)
    }

    func testSuccessfulConnectionPublishesInventoryAfterBackendSync() async {
        let fixture = ControllerFixture()
        let controller = fixture.controller()
        controller.selectAccount("owner@example.com")
        let success = await controller.connect(url: fixture.origin, token: "  token  ", instanceID: "home-id", name: "Home")
        XCTAssertTrue(success)
        XCTAssertTrue(controller.paired)
        XCTAssertTrue(controller.connected)
        XCTAssertEqual(controller.serverOrigin, fixture.origin)
        XCTAssertEqual(controller.deviceCount, 2)
        XCTAssertEqual(controller.entityCount, 3)
        XCTAssertEqual(controller.devices.count, 2)
        XCTAssertEqual(controller.entities.map { $0["id"] }.compactMap { $0 }.sorted(),
                       ["climate.unregistered", "light.desk", "sensor.disabled"])
        XCTAssertEqual(fixture.store.saved?.token, "token")
        XCTAssertEqual(fixture.backend.calls.map { $0.endpoint }, ["setup/", fixture.syncEndpoint])
    }

    func testBackendSetupFailureDoesNotSaveOrClaimConnection() async {
        let fixture = ControllerFixture()
        fixture.backend.failingSuffix = "setup/"
        let controller = fixture.controller()
        controller.selectAccount("owner@example.com")
        let success = await controller.connect(url: fixture.origin, token: "token", instanceID: nil, name: "Home")
        XCTAssertFalse(success)
        XCTAssertFalse(controller.paired)
        XCTAssertFalse(controller.connected)
        XCTAssertNil(fixture.store.saved)
        XCTAssertTrue(controller.status.contains("backend unavailable"))
    }

    func testFailedInitialSyncKeepsSavedPairingAndRetryDoesNotRegisterAgain() async {
        let fixture = ControllerFixture()
        fixture.backend.failingSuffix = "/sync/"
        let controller = fixture.controller()
        controller.selectAccount("owner@example.com")
        let success = await controller.connect(url: fixture.origin, token: "token", instanceID: nil, name: "Home")
        XCTAssertFalse(success)
        XCTAssertTrue(controller.paired)
        XCTAssertFalse(controller.connected)
        XCTAssertNotNil(fixture.store.saved)
        fixture.backend.failingSuffix = nil
        await controller.retryConnection()
        XCTAssertTrue(controller.connected)
        XCTAssertEqual(controller.entityCount, 3)
        XCTAssertEqual(fixture.backend.calls.filter { $0.endpoint == "setup/" }.count, 1)
        XCTAssertEqual(fixture.backend.calls.filter { $0.endpoint == fixture.syncEndpoint }.count, 2)
    }

    func testSavedOfflineServerCanReconnectWithoutReplacingCredentials() async {
        let fixture = ControllerFixture(saved: true)
        fixture.snapshotError = URLError(.cannotConnectToHost)
        let controller = fixture.controller()
        controller.selectAccount("owner@example.com")
        await controller.retryConnection()
        XCTAssertTrue(controller.paired)
        XCTAssertFalse(controller.connected)
        XCTAssertTrue(controller.status.contains("Could not reconnect"))
        XCTAssertTrue(fixture.backend.calls.isEmpty)
        fixture.snapshotError = nil
        await controller.retryConnection()
        XCTAssertTrue(controller.connected)
        XCTAssertEqual(fixture.store.saves, 0)
        XCTAssertEqual(fixture.store.clears, 0)
        XCTAssertEqual(fixture.backend.calls.map { $0.endpoint }, [fixture.syncEndpoint])
    }

    func testReconfigureMustRevokeOldConnectionBeforeReplacingCredentials() async {
        let fixture = ControllerFixture(saved: true)
        fixture.backend.failingSuffix = "/settings/"
        let controller = fixture.controller()
        controller.selectAccount("owner@example.com")
        let failed = await controller.reconfigure(url: "http://new-home.local:8123", token: "new-token", instanceID: nil, name: "New home")
        XCTAssertFalse(failed)
        XCTAssertTrue(controller.paired)
        XCTAssertFalse(controller.connected)
        XCTAssertEqual(controller.serverOrigin, fixture.origin)
        XCTAssertEqual(fixture.store.saved?.url, fixture.origin)
        XCTAssertEqual(fixture.store.clears, 0)
        XCTAssertEqual(fixture.backend.calls.map { $0.endpoint }, [fixture.settingsEndpoint])
        XCTAssertTrue(fixture.clients.allSatisfy { $0.cancelled })
        fixture.backend.failingSuffix = nil
        let success = await controller.reconfigure(url: "http://new-home.local:8123", token: "new-token", instanceID: nil, name: "New home")
        XCTAssertTrue(success)
        XCTAssertEqual(controller.serverOrigin, "http://new-home.local:8123")
        XCTAssertEqual(fixture.store.saved?.token, "new-token")
        XCTAssertEqual(fixture.store.clears, 1)
        XCTAssertEqual(fixture.backend.calls.suffix(3).map { $0.endpoint },
                       [fixture.settingsEndpoint, "setup/", fixture.syncEndpoint])
        XCTAssertEqual(fixture.backend.calls[1].payload["action"] as? String, "disconnect")
    }

    func testInvalidReplacementDoesNotRevokeWorkingPairing() async {
        let fixture = ControllerFixture(saved: true)
        fixture.snapshotError = CharmError.message("Home Assistant rejected the access token.")
        let controller = fixture.controller()
        controller.selectAccount("owner@example.com")
        let success = await controller.reconfigure(url: "http://new-home.local:8123", token: "bad-token", instanceID: nil, name: "New home")
        XCTAssertFalse(success)
        XCTAssertTrue(controller.paired)
        XCTAssertEqual(fixture.store.saved?.url, fixture.origin)
        XCTAssertEqual(fixture.store.clears, 0)
        XCTAssertTrue(fixture.backend.calls.isEmpty)
    }

    func testSavedReplacementExitsEditingAfterSyncFailureAndRetriesWithoutAnotherRevocation() async {
        let fixture = ControllerFixture(saved: true)
        fixture.backend.failingSuffix = "/sync/"
        let controller = fixture.controller()
        controller.selectAccount("owner@example.com")
        let replacementSaved = await controller.reconfigure(url: "http://new-home.local:8123", token: "new-token",
                                                           instanceID: nil, name: "New home")
        XCTAssertTrue(replacementSaved)
        XCTAssertTrue(controller.paired)
        XCTAssertFalse(controller.connected)
        XCTAssertEqual(controller.serverOrigin, "http://new-home.local:8123")
        XCTAssertEqual(fixture.store.saved?.token, "new-token")
        XCTAssertTrue(controller.status.contains("backend unavailable"))
        fixture.backend.failingSuffix = nil
        await controller.retryConnection()
        XCTAssertTrue(controller.connected)
        XCTAssertEqual(fixture.backend.calls.filter { $0.endpoint == "setup/" }.count, 1)
        XCTAssertEqual(fixture.backend.calls.filter { $0.endpoint == fixture.settingsEndpoint }.count, 1)
        XCTAssertEqual(fixture.backend.calls.filter { $0.endpoint == fixture.syncEndpoint }.count, 2)
        XCTAssertEqual(fixture.store.clears, 1)
        XCTAssertEqual(fixture.store.saves, 1)
    }

    func testReconfigureRecoveryAfterRevocationAndSetupFailureStillReportsSavedReplacement() async {
        let fixture = ControllerFixture(saved: true)
        fixture.backend.failingSuffix = "setup/"
        let controller = fixture.controller()
        controller.selectAccount("owner@example.com")
        let firstAttempt = await controller.reconfigure(url: "http://new-home.local:8123", token: "new-token",
                                                       instanceID: nil, name: "New home")
        XCTAssertFalse(firstAttempt)
        XCTAssertFalse(controller.paired)
        XCTAssertNil(fixture.store.saved)
        XCTAssertEqual(fixture.store.clears, 1)
        fixture.backend.failingSuffix = "/sync/"
        let replacementSaved = await controller.reconfigure(url: "http://new-home.local:8123", token: "new-token",
                                                           instanceID: nil, name: "New home")
        XCTAssertTrue(replacementSaved)
        XCTAssertTrue(controller.paired)
        XCTAssertFalse(controller.connected)
        XCTAssertEqual(fixture.store.saved?.url, "http://new-home.local:8123")
        XCTAssertEqual(fixture.backend.calls.filter { $0.endpoint == fixture.settingsEndpoint }.count, 1)
        fixture.backend.failingSuffix = nil
        await controller.retryConnection()
        XCTAssertTrue(controller.connected)
        XCTAssertEqual(fixture.backend.calls.filter { $0.endpoint == "setup/" }.count, 2)
        XCTAssertEqual(fixture.backend.calls.filter { $0.endpoint == fixture.syncEndpoint }.count, 2)
        XCTAssertEqual(fixture.store.clears, 1)
        XCTAssertEqual(fixture.store.saves, 1)
    }

    func testDisconnectFailureDoesNotForgetCredentialsOrClaimRevocation() async {
        let fixture = ControllerFixture(saved: true)
        fixture.backend.failingSuffix = "/settings/"
        let controller = fixture.controller()
        controller.selectAccount("owner@example.com")
        await controller.disconnect()
        XCTAssertTrue(controller.paired)
        XCTAssertFalse(controller.connected)
        XCTAssertNotNil(fixture.store.saved)
        XCTAssertEqual(fixture.store.clears, 0)
        XCTAssertFalse(controller.status.contains("revoked"))
        fixture.backend.failingSuffix = nil
        await controller.disconnect()
        XCTAssertFalse(controller.paired)
        XCTAssertFalse(controller.connected)
        XCTAssertNil(fixture.store.saved)
        XCTAssertTrue(controller.status.contains("revoked"))
    }

    func testSignOutDuringSnapshotCannotSaveOrRegisterLateConnection() async {
        let fixture = ControllerFixture()
        let controller = fixture.controller()
        controller.selectAccount("owner@example.com")
        fixture.beforeSnapshot = { controller.selectAccount(nil) }
        let success = await controller.connect(url: fixture.origin, token: "token", instanceID: nil, name: "Home")
        XCTAssertFalse(success)
        XCTAssertFalse(controller.paired)
        XCTAssertFalse(controller.connected)
        XCTAssertNil(fixture.store.saved)
        XCTAssertTrue(fixture.backend.calls.isEmpty)
    }

    func testServiceReadsOnlyExactTargetAfterAcceptanceAndFiltersPrivateAttributes() async throws {
        let requests = HARequestRecorder()
        HAClientURLProtocol.handler = { request in
            requests.add(request)
            if request.httpMethod == "POST" {
                // POST changed-states are not confirmation of this target.
                return (200, [["entity_id": "light.other", "state": "on"]])
            }
            return (200, ["entity_id": "light.desk", "state": "on",
                          "attributes": ["brightness": 128, "access_token": "private"]])
        }
        defer { HAClientURLProtocol.handler = nil }
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [HAClientURLProtocol.self]
        let client = try HomeAssistantClient(url: "http://homeassistant.test:8123", token: "fixture", configuration: config)
        defer { client.cancel() }
        var acceptanceCallbacks = 0
        let result = try await client.call(entityID: "light.desk", domain: "light", service: "turn_on", data: ["brightness": 128],
            onAccepted: {
                acceptanceCallbacks += 1
                XCTAssertEqual(requests.values.map { $0.httpMethod ?? "" }, ["POST"],
                               "API acceptance must be published before waiting for target state feedback")
            })
        XCTAssertEqual(acceptanceCallbacks, 1)
        XCTAssertTrue(result.accepted)
        let observed = try XCTUnwrap(result.observation)
        XCTAssertEqual(observed.entityID, "light.desk")
        XCTAssertEqual(observed.state, "on")
        XCTAssertEqual(observed.attributes["brightness"] as? Int, 128)
        XCTAssertNil(observed.attributes["access_token"])
        XCTAssertEqual(requests.values.map { $0.httpMethod ?? "" }, ["POST", "GET"])
        XCTAssertEqual(requests.values.last?.url?.path, "/api/states/light.desk")
        XCTAssertTrue(requests.values.allSatisfy { $0.value(forHTTPHeaderField: "Authorization") == "Bearer fixture" })
    }

    func testMissingOrWrongTargetFeedbackKeepsAcceptanceWithoutRepeatingService() async throws {
        for mode in ["read_failure", "wrong_target"] {
            let requests = HARequestRecorder()
            HAClientURLProtocol.handler = { request in
                requests.add(request)
                if request.httpMethod == "POST" { return (200, []) }
                if mode == "read_failure" { throw URLError(.timedOut) }
                return (200, ["entity_id": "light.other", "state": "on"])
            }
            let config = URLSessionConfiguration.ephemeral
            config.protocolClasses = [HAClientURLProtocol.self]
            let client = try HomeAssistantClient(url: "http://homeassistant.test", token: "fixture", configuration: config)
            let result = try await client.call(entityID: "light.desk", domain: "light", service: "turn_on", data: [:])
            client.cancel()
            XCTAssertTrue(result.accepted, mode)
            XCTAssertNil(result.observation, mode)
            XCTAssertEqual(requests.values.filter { $0.httpMethod == "POST" }.count, 1, mode)
            XCTAssertEqual(requests.values.count, 2, mode)
        }
        HAClientURLProtocol.handler = nil
    }

    func testAlreadyOffTVNeverReceivesTheIntegrationsPowerToggle() async throws {
        let requests = HARequestRecorder()
        HAClientURLProtocol.handler = { request in
            requests.add(request)
            return (200, ["entity_id": "media_player.tv", "state": "off", "attributes": [:]])
        }
        defer { HAClientURLProtocol.handler = nil }
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [HAClientURLProtocol.self]
        let client = try HomeAssistantClient(url: "http://homeassistant.test", token: "fixture", configuration: config)
        defer { client.cancel() }
        let result = try await client.call(entityID: "media_player.tv", domain: "media_player", service: "turn_off", data: [:])
        XCTAssertTrue(result.accepted)
        XCTAssertFalse(result.serviceCalled)
        XCTAssertEqual(result.observation?.state, "off")
        XCTAssertEqual(requests.values.map { $0.httpMethod ?? "GET" }, ["GET"])
    }

    func testUnavailableTVStateCannotCauseABlindPowerOff() async throws {
        let requests = HARequestRecorder()
        HAClientURLProtocol.handler = { request in
            requests.add(request)
            throw URLError(.timedOut)
        }
        defer { HAClientURLProtocol.handler = nil }
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [HAClientURLProtocol.self]
        let client = try HomeAssistantClient(url: "http://homeassistant.test", token: "fixture", configuration: config)
        defer { client.cancel() }
        let result = try await client.call(entityID: "media_player.tv", domain: "media_player", service: "turn_off", data: [:])
        XCTAssertFalse(result.accepted)
        XCTAssertFalse(result.serviceCalled)
        XCTAssertEqual(result.failureCode, "preflight_unavailable")
        XCTAssertEqual(requests.values.map { $0.httpMethod ?? "GET" }, ["GET"])
    }

    func testAlreadyMutedTVDoesNotReceiveAnotherMuteToggle() {
        let state = HomeAssistantStateChange(entityID: "media_player.tv", state: "on",
                                             attributes: ["is_volume_muted": true], receivedAt: Date())
        XCTAssertTrue(HomeAssistantClient.preflightSatisfied(service: "volume_mute", data: ["is_volume_muted": true], state: state))
        XCTAssertFalse(HomeAssistantClient.preflightSatisfied(service: "volume_mute", data: ["is_volume_muted": false], state: state))
    }

    func testSourceAndModeFeedbackAreKeptWhilePrivateAttributesAreDropped() {
        let state = HomeAssistantClient.stateChange(["entity_id": "media_player.tv", "state": "on",
            "attributes": ["source": "HDMI 2", "fan_mode": "auto", "preset_mode": "eco", "option": "test", "access_token": "private"]])
        XCTAssertEqual(state?.attributes["source"] as? String, "HDMI 2")
        XCTAssertEqual(state?.attributes["fan_mode"] as? String, "auto")
        XCTAssertEqual(state?.attributes["preset_mode"] as? String, "eco")
        XCTAssertEqual(state?.attributes["option"] as? String, "test")
        XCTAssertNil(state?.attributes["access_token"])
    }

    func testRejectedOrUncertainServiceNeverReadsStateOrRetriesAction() async throws {
        for status in [400, 503] {
            let requests = HARequestRecorder()
            HAClientURLProtocol.handler = { request in requests.add(request); return (status, []) }
            let config = URLSessionConfiguration.ephemeral
            config.protocolClasses = [HAClientURLProtocol.self]
            let client = try HomeAssistantClient(url: "http://homeassistant.test", token: "fixture", configuration: config)
            do {
                let result = try await client.call(entityID: "light.desk", domain: "light", service: "turn_on", data: [:])
                XCTAssertEqual(status, 400)
                XCTAssertFalse(result.accepted)
                XCTAssertNil(result.observation)
            } catch { XCTAssertEqual(status, 503) }
            client.cancel()
            XCTAssertEqual(requests.values.count, 1)
        }
        HAClientURLProtocol.handler = nil
    }

    func testControlQueueRunsWhileInventorySnapshotIsBlockedAndReportsFreshObservation() async throws {
        let fixture = ControllerFixture(saved: true)
        var releaseSnapshot: CheckedContinuation<Void, Never>?
        fixture.snapshotAsync = { await withCheckedContinuation { releaseSnapshot = $0 } }
        fixture.backend.commands = [["id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee", "entity_id": "light.desk",
                                     "domain": "light", "service": "turn_on", "data": [:]]]
        fixture.callResult = HomeAssistantCallResult(accepted: true, observation: HomeAssistantStateChange(
            entityID: "light.desk", state: "on", attributes: [:], receivedAt: Date()))
        let controller = fixture.controller(runsBridge: true)
        controller.selectAccount("owner@example.com")
        let received = await waitUntil { fixture.backend.calls.contains { $0.payload["observation"] != nil } }
        XCTAssertTrue(received, "A slow inventory snapshot must not block control polling")
        XCTAssertNotNil(releaseSnapshot)
        XCTAssertEqual(fixture.clients.first?.serviceCalls, 1)
        let receipt = try XCTUnwrap(fixture.backend.calls.first { $0.payload["observation"] != nil })
        XCTAssertEqual((receipt.payload["observation"] as? [String: Any])?["after_service"] as? Bool, true)
        controller.selectAccount(nil)
        releaseSnapshot?.resume()
        await Task.yield()
        XCTAssertFalse(controller.paired)
    }

    func testDelayedTargetReadConfirmsCommandWithoutRepeatingService() async throws {
        let fixture = ControllerFixture(saved: true)
        let id = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        fixture.backend.commands = [["id": id, "entity_id": "light.desk", "domain": "light", "service": "turn_on", "data": [:]]]
        fixture.callResult = HomeAssistantCallResult(accepted: true, observation: HomeAssistantStateChange(
            entityID: "light.desk", state: "off", attributes: [:], receivedAt: Date()))
        fixture.readState = { entity in
            HomeAssistantStateChange(entityID: entity, state: "on", attributes: [:], receivedAt: Date())
        }
        fixture.backend.onRequest = { endpoint, payload in
            guard endpoint.contains(id), payload["status"] as? String == "accepted" else { return nil }
            let state = (payload["observation"] as? [String: Any])?["state"] as? String
            return ["status": state == "on" ? "observed" : "accepted", "reported_state_verified": state == "on"]
        }
        let controller = fixture.controller(runsBridge: true)
        controller.selectAccount("owner@example.com")
        let confirmed = await waitUntil { controller.commandFeedback.contains("confirmed the requested state") }
        XCTAssertTrue(confirmed)
        XCTAssertEqual(fixture.clients.first?.serviceCalls, 1)
        XCTAssertEqual(fixture.clients.first?.stateReads, 1)
        XCTAssertEqual(controller.entities.first { $0["id"] == "light.desk" }?["state"], "on")
        controller.selectAccount(nil)
        XCTAssertTrue(controller.commandFeedback.isEmpty)
    }

    func testSignOutCancelsDelayedCommandFeedbackWithoutSendingLateObservation() async throws {
        let fixture = ControllerFixture(saved: true)
        let id = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        fixture.backend.commands = [["id": id, "entity_id": "light.desk", "domain": "light", "service": "turn_on", "data": [:]]]
        fixture.callResult = HomeAssistantCallResult(accepted: true, observation: nil)
        var resumeRead: CheckedContinuation<HomeAssistantStateChange?, Never>?
        fixture.readState = { _ in await withCheckedContinuation { resumeRead = $0 } }
        fixture.backend.onRequest = { endpoint, payload in
            guard endpoint.contains(id), payload["status"] as? String == "accepted" else { return nil }
            return ["status": "accepted"]
        }
        let controller = fixture.controller(runsBridge: true)
        controller.selectAccount("owner@example.com")
        let reading = await waitUntil { resumeRead != nil }
        XCTAssertTrue(reading)
        controller.selectAccount(nil)
        resumeRead?.resume(returning: HomeAssistantStateChange(entityID: "light.desk", state: "on", attributes: [:], receivedAt: Date()))
        await Task.yield()
        XCTAssertFalse(fixture.backend.calls.contains { $0.payload["observation"] != nil })
        XCTAssertTrue(controller.commandFeedback.isEmpty)
        XCTAssertEqual(fixture.clients.first?.serviceCalls, 1)
    }

    func testOrderedEventsRetainABAAndRetrySameBatchIdentityWithIncreasingAge() async throws {
        let fixture = ControllerFixture()
        let controller = fixture.controller(runsBridge: true)
        controller.selectAccount("owner@example.com")
        let connected = await controller.connect(url: fixture.origin, token: "token", instanceID: nil, name: "Home")
        XCTAssertTrue(connected)
        let eventsReady = await waitUntil { fixture.clients.last?.events != nil }
        XCTAssertTrue(eventsReady)
        var failedBatch = false
        fixture.backend.onRequest = { endpoint, payload in
            if endpoint.hasSuffix("/states/"), payload["baseline"] as? Bool == false, !failedBatch {
                failedBatch = true
                throw URLError(.networkConnectionLost)
            }
            return nil
        }
        let states = ["on", "off", "on"].map {
            HomeAssistantStateChange(entityID: "light.desk", state: $0, attributes: [:], receivedAt: Date())
        }
        fixture.clients.last?.events?.yield(HomeAssistantStateUpdate(states: states, baseline: false))
        let refreshed = HomeAssistantStateChange(entityID: "light.desk", state: "off", attributes: [:], receivedAt: Date())
        fixture.clients.last?.events?.yield(HomeAssistantStateUpdate(states: [refreshed], baseline: true))
        fixture.clients.last?.events?.yield(HomeAssistantStateUpdate(states: [states[0]], baseline: false))
        let batchRetried = await waitUntil { fixture.backend.calls.filter { $0.endpoint.hasSuffix("/states/") }.count >= 4 }
        XCTAssertTrue(batchRetried)
        let batches = fixture.backend.calls.filter { $0.endpoint.hasSuffix("/states/") }
        XCTAssertEqual(batches.count, 4)
        XCTAssertEqual(batches.compactMap { $0.payload["baseline"] as? Bool }, [false, false, true, false],
                       "Periodic baselines must follow prior live events and precede later ones")
        XCTAssertEqual(batches[0].payload["batch_id"] as? String, batches[1].payload["batch_id"] as? String)
        XCTAssertEqual((batches[0].payload["states"] as? [[String: Any]])?.compactMap { $0["state"] as? String }, ["on", "off", "on"])
        let ages = (batches[0].payload["states"] as? [[String: Any]])?.compactMap { $0["age_seconds"] as? Double } ?? []
        XCTAssertEqual(ages.count, 3)
        for (earlier, later) in zip(ages, ages.dropFirst()) {
            XCTAssertGreaterThanOrEqual(earlier, later, "Batch age calculation must preserve source-event ordering")
        }
        XCTAssertGreaterThan(batches[1].payload["batch_age_seconds"] as? Double ?? 0,
                             batches[0].payload["batch_age_seconds"] as? Double ?? 0)
        XCTAssertEqual(controller.entities.first { $0["id"] == "light.desk" }?["state"], "on")
        controller.selectAccount(nil)
    }

    func testLostStartForOneCommandDoesNotBlockAnotherPolledCommand() async throws {
        let fixture = ControllerFixture(saved: true)
        let first = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        let second = "bbbbbbbb-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        fixture.backend.commands = [first, second].map {
            ["id": $0, "entity_id": "light.desk", "domain": "light", "service": "turn_on", "data": [:]]
        }
        fixture.callResult = HomeAssistantCallResult(accepted: true, observation: nil)
        fixture.backend.onRequest = { endpoint, payload in
            if endpoint.contains(first), payload["status"] as? String == "started" {
                throw URLError(.networkConnectionLost)
            }
            return nil
        }
        let controller = fixture.controller(runsBridge: true)
        defer { controller.selectAccount(nil) }
        controller.selectAccount("owner@example.com")
        let received = await waitUntil { fixture.backend.calls.contains {
            $0.endpoint.contains(second) && $0.payload["status"] as? String == "accepted"
        } }
        XCTAssertTrue(received)
        XCTAssertEqual(fixture.clients.first?.serviceCalls, 1, "A lost start grant must never run or replay its action")
        XCTAssertEqual(fixture.backend.calls.filter { $0.endpoint.contains(first) }.count, 1)
    }

    func testLostAcceptedReceiptRetriesOnlyFeedbackAndNeverServiceOrStart() async throws {
        let fixture = ControllerFixture(saved: true)
        fixture.backend.commands = [["id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee", "entity_id": "light.desk",
                                     "domain": "light", "service": "turn_on", "data": [:]]]
        fixture.callResult = HomeAssistantCallResult(accepted: true, observation: nil)
        var lost = false
        fixture.backend.onRequest = { _, payload in
            if payload["status"] as? String == "accepted", !lost {
                lost = true
                throw URLError(.networkConnectionLost)
            }
            return nil
        }
        let controller = fixture.controller(runsBridge: true)
        defer { controller.selectAccount(nil) }
        controller.selectAccount("owner@example.com")
        let received = await waitUntil { fixture.backend.calls.filter { $0.payload["status"] as? String == "accepted" }.count == 2 }
        XCTAssertTrue(received)
        XCTAssertEqual(fixture.clients.first?.serviceCalls, 1)
        XCTAssertEqual(fixture.backend.calls.filter { $0.payload["status"] as? String == "started" }.count, 1)
    }

    func testOrderedStateFeedbackContinuesWhileMetadataUploadIsBlocked() async throws {
        let fixture = ControllerFixture()
        let controller = fixture.controller(runsBridge: true)
        defer { controller.selectAccount(nil) }
        controller.selectAccount("owner@example.com")
        let connected = await controller.connect(url: fixture.origin, token: "token", instanceID: nil, name: "Home")
        XCTAssertTrue(connected)
        let listening = await waitUntil { fixture.clients.last?.events != nil }
        XCTAssertTrue(listening)
        var releaseInventory: CheckedContinuation<Void, Never>?
        fixture.backend.onRequest = { endpoint, payload in
            if endpoint.hasSuffix("/sync/") {
                XCTAssertEqual(payload["inventory_only"] as? Bool, true)
                await withCheckedContinuation { releaseInventory = $0 }
            }
            return nil
        }
        controller.resumeAfterBackground()
        let metadataBlocked = await waitUntil { releaseInventory != nil }
        XCTAssertTrue(metadataBlocked)
        let resumed = await waitUntil { fixture.clients.last?.eventConnections == 2 && fixture.clients.last?.events != nil }
        XCTAssertTrue(resumed)
        let states = ["on", "off", "on"].map {
            HomeAssistantStateChange(entityID: "light.desk", state: $0, attributes: [:], receivedAt: Date())
        }
        fixture.clients.last?.events?.yield(HomeAssistantStateUpdate(states: states, baseline: false))
        let delivered = await waitUntil { fixture.backend.calls.contains {
            $0.endpoint.hasSuffix("/states/") && $0.payload["baseline"] as? Bool == false
        } }
        XCTAssertTrue(delivered, "A slow metadata request must not hold back live transitions or receipt reconciliation")
        let batch = try XCTUnwrap(fixture.backend.calls.first {
            $0.endpoint.hasSuffix("/states/") && $0.payload["baseline"] as? Bool == false
        })
        XCTAssertEqual((batch.payload["states"] as? [[String: Any]])?.compactMap { $0["state"] as? String }, ["on", "off", "on"])
        controller.selectAccount(nil)
        releaseInventory?.resume()
        await Task.yield()
    }

    func testSignOutDuringServiceWaitCannotApplyLateFeedbackToAnotherAccount() async throws {
        let fixture = ControllerFixture(saved: true)
        var releaseService: CheckedContinuation<Void, Never>?
        fixture.callAsync = { await withCheckedContinuation { releaseService = $0 } }
        fixture.callResult = HomeAssistantCallResult(accepted: true, observation: HomeAssistantStateChange(
            entityID: "light.desk", state: "on", attributes: [:], receivedAt: Date()))
        fixture.backend.commands = [["id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee", "entity_id": "light.desk",
                                     "domain": "light", "service": "turn_on", "data": [:]]]
        let controller = fixture.controller(runsBridge: true)
        controller.selectAccount("owner@example.com")
        let waiting = await waitUntil { releaseService != nil }
        XCTAssertTrue(waiting)
        controller.selectAccount(nil)
        releaseService?.resume()
        await Task.yield()
        XCTAssertFalse(controller.paired)
        XCTAssertTrue(controller.entities.isEmpty)
        XCTAssertFalse(fixture.backend.calls.contains { $0.payload["status"] as? String == "accepted" })
    }

    func testSignOutAfterStartDoesNotExecuteActionOrPostLateReceipt() async throws {
        let fixture = ControllerFixture(saved: true)
        fixture.backend.commands = [["id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee", "entity_id": "light.desk",
                                     "domain": "light", "service": "turn_on", "data": [:]]]
        let controller = fixture.controller(runsBridge: true)
        fixture.backend.onRequest = { _, payload in
            if payload["status"] as? String == "started" { controller.selectAccount(nil) }
            return nil
        }
        controller.selectAccount("owner@example.com")
        let started = await waitUntil { fixture.backend.calls.contains { $0.payload["status"] as? String == "started" } }
        XCTAssertTrue(started)
        XCTAssertEqual(fixture.clients.reduce(0) { $0 + $1.serviceCalls }, 0)
        XCTAssertFalse(fixture.backend.calls.contains { $0.payload["status"] as? String == "accepted" })
        XCTAssertFalse(controller.paired)
    }

    func testForegroundResumeReplacesEventStreamWithoutReplayingAction() async throws {
        let fixture = ControllerFixture()
        fixture.callResult = HomeAssistantCallResult(accepted: true, observation: nil)
        let controller = fixture.controller(runsBridge: true)
        controller.selectAccount("owner@example.com")
        let connected = await controller.connect(url: fixture.origin, token: "token", instanceID: nil, name: "Home")
        XCTAssertTrue(connected)
        let listening = await waitUntil { fixture.clients.last?.eventConnections == 1 }
        XCTAssertTrue(listening)
        fixture.backend.commands = [["id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee", "entity_id": "light.desk",
                                     "domain": "light", "service": "turn_on", "data": [:]]]
        let received = await waitUntil { fixture.backend.calls.contains { $0.payload["status"] as? String == "accepted" } }
        XCTAssertTrue(received)
        controller.resumeAfterBackground()
        let resumed = await waitUntil { fixture.clients.last?.eventConnections == 2 }
        XCTAssertTrue(resumed, "Foregrounding must replace a potentially stale socket backlog")
        let state = HomeAssistantStateChange(entityID: "light.desk", state: "off", attributes: [:], receivedAt: Date())
        fixture.clients.last?.events?.yield(HomeAssistantStateUpdate(states: [state], baseline: true))
        let baseline = await waitUntil { fixture.backend.calls.contains {
            $0.endpoint.hasSuffix("/states/") && $0.payload["baseline"] as? Bool == true
        } }
        XCTAssertTrue(baseline)
        XCTAssertEqual(fixture.clients.last?.serviceCalls, 1)
        XCTAssertEqual(controller.entities.first { $0["id"] == "light.desk" }?["state"], "off")
        controller.selectAccount(nil)
    }

    func testFailedBackgroundRefreshMarksOfflineWithoutForgettingServerAndCanReconnect() async throws {
        let fixture = ControllerFixture()
        let controller = fixture.controller(runsBridge: true)
        defer { controller.selectAccount(nil) }
        controller.selectAccount("owner@example.com")
        let connected = await controller.connect(url: fixture.origin, token: "token", instanceID: nil, name: "Home")
        XCTAssertTrue(connected)
        XCTAssertTrue(controller.connected)
        let saved = fixture.store.saved
        fixture.snapshotError = URLError(.cannotConnectToHost)
        controller.resumeAfterBackground()
        let failed = await waitUntil { controller.status.contains("Inventory refresh unavailable") }
        XCTAssertTrue(failed)
        XCTAssertFalse(controller.connected)
        XCTAssertTrue(controller.paired)
        XCTAssertEqual(fixture.store.saved?.connectionID, saved?.connectionID)
        XCTAssertEqual(fixture.store.saved?.token, saved?.token)
        fixture.snapshotError = nil
        await controller.retryConnection()
        XCTAssertTrue(controller.connected)
        XCTAssertEqual(fixture.backend.calls.filter { $0.endpoint == "setup/" }.count, 1)
        XCTAssertEqual(fixture.store.clears, 0)
    }

    private func waitUntil(_ predicate: @MainActor () -> Bool) async -> Bool {
        for _ in 0..<80 {
            if predicate() { return true }
            try? await Task.sleep(for: .milliseconds(25))
        }
        return predicate()
    }

}

@MainActor
private final class TestHomeAssistantStore: HomeAssistantCredentialStoring {
    var saved: HomeAssistantCredentials?
    var saves = 0
    var clears = 0
    func load() throws -> HomeAssistantCredentials? { saved }
    func save(_ credentials: HomeAssistantCredentials) throws { saved = credentials; saves += 1 }
    func clear() throws { saved = nil; clears += 1 }
}

@MainActor
private final class TestHomeAssistantBackend: HomeAssistantBackend {
    let connectionID = UUID(uuidString: "abcdefab-cdef-4abc-8def-abcdefabcdef")!
    var failingSuffix: String?
    var calls = [(endpoint: String, payload: [String: Any])]()
    var commands = [[String: Any]]()
    var onRequest: (@MainActor (String, [String: Any]) async throws -> [String: Any]?)?
    func homeAssistant(_ endpoint: String, payload: [String: Any]) async throws -> [String: Any] {
        calls.append((endpoint, payload))
        if let response = try await onRequest?(endpoint, payload) { return response }
        if endpoint.hasSuffix("/poll/") {
            let result = commands; commands.removeAll()
            return ["commands": result]
        }
        if let failingSuffix, endpoint.hasSuffix(failingSuffix) { throw CharmError.message("Test backend unavailable.") }
        if endpoint == "setup/" { return ["connection_id": connectionID.uuidString] }
        if endpoint.hasSuffix("/sync/") {
            return ["devices": (payload["devices"] as? [[String: Any]])?.count ?? 0,
                    "entities": (payload["entities"] as? [[String: Any]])?.count ?? 0, "memory_saved": false]
        }
        return ["status": "disconnected"]
    }
}

@MainActor
private final class TestHomeAssistantClient: HomeAssistantServing {
    let baseURL: URL
    var cancelled = false
    var serviceCalls = 0
    var stateReads = 0
    var readStateAsync: (@MainActor (String) async -> HomeAssistantStateChange?)?
    var eventConnections = 0
    var events: AsyncThrowingStream<HomeAssistantStateUpdate, Error>.Continuation?
    var fetchAsync: (@MainActor () async -> Void)?
    var callAsync: (@MainActor () async -> Void)?
    var result = HomeAssistantCallResult(accepted: false, observation: nil)
    let fetch: @MainActor () throws -> [String: Any]
    init(url: String, fetch: @escaping @MainActor () throws -> [String: Any]) throws {
        self.baseURL = try HomeAssistantClient.validatedURL(url)
        self.fetch = fetch
    }
    func snapshot() async throws -> [String: Any] {
        await fetchAsync?()
        return try fetch()
    }
    func call(entityID: String, domain: String, service: String, data: [String: Any]) async throws -> HomeAssistantCallResult {
        serviceCalls += 1
        await callAsync?()
        return result
    }
    func stateChanges() -> AsyncThrowingStream<HomeAssistantStateUpdate, Error> {
        eventConnections += 1
        return AsyncThrowingStream { events = $0 }
    }
    func readState(entityID: String) async throws -> HomeAssistantStateChange? {
        stateReads += 1
        return await readStateAsync?(entityID)
    }
    func cancel() { cancelled = true; events?.finish(); events = nil }
}

@MainActor
private final class ControllerFixture {
    let origin = "http://homeassistant.local:8123"
    let backend = TestHomeAssistantBackend()
    let store = TestHomeAssistantStore()
    var clients = [TestHomeAssistantClient]()
    var snapshotError: Error?
    var beforeSnapshot: (() -> Void)?
    var snapshotAsync: (@MainActor () async -> Void)?
    var callAsync: (@MainActor () async -> Void)?
    var callResult = HomeAssistantCallResult(accepted: false, observation: nil)
    var readState: (@MainActor (String) async -> HomeAssistantStateChange?)?
    var syncEndpoint: String { "\(backend.connectionID.uuidString.lowercased())/sync/" }
    var settingsEndpoint: String { "\(backend.connectionID.uuidString.lowercased())/settings/" }
    init(saved: Bool = false) {
        if saved { store.saved = HomeAssistantCredentials(url: origin, token: "old-token", connectionID: backend.connectionID) }
    }
    func controller(runsBridge: Bool = false) -> HomeAssistantController {
        HomeAssistantController(api: backend, makeClient: { [self] url, _ in
            let client = try TestHomeAssistantClient(url: url) { [self] in
                beforeSnapshot?()
                if let snapshotError { throw snapshotError }
                return HomeAssistantClient.makeSnapshot(
                    areas: [["area_id": "living", "name": "Living room"]],
                    devices: [["id": "bridge", "name": "Living room bridge", "area_id": "living"],
                              ["id": "empty", "name": "Empty device"]],
                    registry: [["entity_id": "light.desk", "device_id": "bridge"],
                               ["entity_id": "sensor.disabled", "device_id": "bridge", "disabled_by": "user"]],
                    states: [["entity_id": "light.desk", "state": "off", "attributes": ["friendly_name": "Desk lamp"]],
                             ["entity_id": "climate.unregistered", "state": "cool", "attributes": ["friendly_name": "Hall thermostat"]]],
                    services: [:], age: 0)
            }
            client.fetchAsync = snapshotAsync
            client.callAsync = callAsync
            client.result = callResult
            client.readStateAsync = readState
            clients.append(client)
            return client
        }, makeKeychain: { [self] _ in store }, runsBridge: runsBridge, isActive: { true })
    }
}


private final class HARequestRecorder: @unchecked Sendable {
    private let lock = NSLock()
    private var recorded = [URLRequest]()
    func add(_ request: URLRequest) { lock.lock(); recorded.append(request); lock.unlock() }
    var values: [URLRequest] { lock.lock(); defer { lock.unlock() }; return recorded }
}

private final class HAClientURLProtocol: URLProtocol {
    static var handler: ((URLRequest) throws -> (Int, Any))?
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        do {
            guard let handler = Self.handler else { throw URLError(.unsupportedURL) }
            let (status, value) = try handler(request)
            let response = HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: "HTTP/1.1",
                                           headerFields: ["Content-Type": "application/json"])!
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: try JSONSerialization.data(withJSONObject: value))
            client?.urlProtocolDidFinishLoading(self)
        } catch { client?.urlProtocol(self, didFailWithError: error) }
    }
    override func stopLoading() {}
}
