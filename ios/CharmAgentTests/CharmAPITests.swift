import Foundation
import XCTest
@testable import CharmAgent

final class CharmAPITests: XCTestCase {
    private var server: SessionServer!

    override func tearDown() {
        SessionURLProtocol.install(nil)
        server = nil
        super.tearDown()
    }

    private func makeAPI(expiring: Bool = false) -> CharmAPI {
        server = SessionServer(expiring: expiring)
        SessionURLProtocol.install(server)
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [SessionURLProtocol.self]
        return CharmAPI(origin: URL(string: "http://charm.test")!,
                        configuration: configuration)
    }

    func testDebugUploadCapturesTypedStagesWithoutCredentialsOrResponseBodies() async throws {
        let api = makeAPI()
        try await api.login(email: "qa@example.test", password: "local-test")
        await api.recordDiagnostic("voice", "state_changed", details: ["phase": .text("listening")])
        _ = try await api.setDiagnostics(enabled: true)
        await api.recordDiagnostic("voice", "state_changed", details: ["phase": .text("speaking")])
        _ = try await api.voiceUsage(arabic: false)
        let uploaded = expectation(description: "Bounded debug batch uploaded")
        server.onDebugUpload = { uploaded.fulfill() }
        await fulfillment(of: [uploaded], timeout: 5)
        let payload = try XCTUnwrap(server.debugBatches.first)
        let events = try XCTUnwrap(payload["events"] as? [[String: Any]])
        XCTAssertTrue(events.contains { ($0["details"] as? [String: Any])?["phase"] as? String == "speaking" })
        XCTAssertFalse(events.contains { ($0["details"] as? [String: Any])?["phase"] as? String == "listening" })
        XCTAssertTrue(events.contains { $0["component"] as? String == "network" })
        let encoded = String(decoding: try JSONSerialization.data(withJSONObject: payload), as: UTF8.self)
        for secret in ["local-test", "qa@example.test", "sessionid", "csrf-test", "rotated-refresh", "remaining_seconds", "charm.test"] {
            XCTAssertFalse(encoded.contains(secret), "Diagnostic payload exposed \(secret)")
        }
        XCTAssertTrue(server.debugRequestsAuthenticated)
        await api.stopDiagnostics()
    }

    func testStoppingDebugClearsQueuedEventsBeforeAnotherAccountCanUseAPI() async throws {
        let api = makeAPI()
        try await api.login(email: "qa@example.test", password: "local-test")
        _ = try await api.setDiagnostics(enabled: true)
        await api.recordDiagnostic("voice", "state_changed", details: ["phase": .text("speaking")])
        await api.stopDiagnostics()
        try await api.login(email: "other@example.test", password: "other-test")
        let unexpected = expectation(description: "Old account debug queue must not upload")
        unexpected.isInverted = true
        server.onDebugUpload = { unexpected.fulfill() }
        await fulfillment(of: [unexpected], timeout: 3.5)
        XCTAssertTrue(server.debugBatches.isEmpty)
    }

    func testDelayedDebugStatusCannotUndoExplicitEnable() async throws {
        let api = makeAPI()
        try await api.login(email: "qa@example.test", password: "local-test")
        server.holdNextDebugStatus = true
        let held = expectation(description: "Bootstrap debug status is in flight")
        server.onDebugStatus = { held.fulfill() }
        let oldStatus = Task { try await api.diagnosticsStatus() }
        await fulfillment(of: [held], timeout: 2)
        _ = try await api.setDiagnostics(enabled: true)
        server.finishDebugStatus(enabled: false)
        do { _ = try await oldStatus.value; XCTFail("Stale debug status overwrote a user choice") }
        catch is CancellationError { }
        let uploaded = expectation(description: "Enabled capture survives stale status")
        server.onDebugUpload = { uploaded.fulfill() }
        await api.recordDiagnostic("voice", "state_changed", details: ["phase": .text("listening")])
        await fulfillment(of: [uploaded], timeout: 5)
        XCTAssertFalse(server.debugBatches.isEmpty)
        await api.stopDiagnostics()
    }

    func testCancelledAudioWaiterDoesNotStartPaidSynthesisAfterSharedRefresh() async throws {
        let api = makeAPI(expiring: true)
        try await api.login(email: "qa@example.test", password: "local-test")
        let started = expectation(description: "Shared refresh started")
        server.onRefresh = { started.fulfill() }
        let usage = Task { try await api.voiceUsage(arabic: false) }
        await fulfillment(of: [started], timeout: 3)
        let audio = Task {
            try await api.voiceReplyAudio(path: "/design-preview/charm/voice/sessions/abcdefab-cdef-4abc-8def-abcdefabcdef/replies/abcdefab-cdef-4abc-8def-abcdefabcdef/audio/?segment=0")
        }
        try await Task.sleep(for: .milliseconds(100))
        audio.cancel()
        server.finishRefresh()
        _ = try await usage.value
        do { _ = try await audio.value; XCTFail("Cancelled audio waiter survived renewal") }
        catch { XCTAssertTrue(error is CancellationError) }
        XCTAssertEqual(server.audioRequests.count, 0, "Cancelling a reply during shared renewal must not start paid synthesis")
        XCTAssertEqual(server.refreshCount, 1, "The other caller still owns the shared renewal")
    }

    func testDelayedVoiceDiagnosticCannotBeAttributedToAnotherAccount() async throws {
        let api = makeAPI()
        try await api.login(email: "qa@example.test", password: "local-test")
        let oldScope = await api.diagnosticOwnerScope()
        try await api.login(email: "other@example.test", password: "other-test")
        _ = try await api.setDiagnostics(enabled: true)
        await api.recordDiagnostic("voice", "state_changed", details: ["phase": .text("speaking")], ownerScope: oldScope)
        let uploaded = expectation(description: "New account debug batch uploaded")
        server.onDebugUpload = { uploaded.fulfill() }
        await fulfillment(of: [uploaded], timeout: 5)
        let events = try XCTUnwrap(server.debugBatches.first?["events"] as? [[String: Any]])
        XCTAssertFalse(events.contains { $0["component"] as? String == "voice" })
        await api.stopDiagnostics()
    }

    func testPermanentDebugUploadFailureStopsBackgroundRetry() async throws {
        let api = makeAPI()
        try await api.login(email: "qa@example.test", password: "local-test")
        server.debugUploadStatus = 400
        let uploaded = expectation(description: "Invalid batch rejected once")
        server.onDebugUpload = { uploaded.fulfill() }
        _ = try await api.setDiagnostics(enabled: true)
        await fulfillment(of: [uploaded], timeout: 5)
        let unexpected = expectation(description: "Permanent error must not retry")
        unexpected.isInverted = true
        server.onDebugUpload = { unexpected.fulfill() }
        await api.recordDiagnostic("voice", "state_changed", details: ["phase": .text("speaking")])
        await fulfillment(of: [unexpected], timeout: 3.5)
        XCTAssertEqual(server.debugBatches.count, 1)
        await api.stopDiagnostics()
    }

    func testExpiredDebugCanBeEnabledAndUploadAgain() async throws {
        let api = makeAPI()
        try await api.login(email: "qa@example.test", password: "local-test")
        server.debugExpiresAt = ISO8601DateFormatter().string(from: Date().addingTimeInterval(1))
        let expiredUpload = expectation(description: "Expired capture must not upload its queued events")
        expiredUpload.isInverted = true
        server.onDebugUpload = { expiredUpload.fulfill() }
        _ = try await api.setDiagnostics(enabled: true)
        await api.recordDiagnostic("voice", "state_changed", details: ["phase": .text("listening")])
        await fulfillment(of: [expiredUpload], timeout: 3.5)
        XCTAssertTrue(server.debugBatches.isEmpty)

        server.debugExpiresAt = "2038-01-01T00:00:00Z"
        let uploaded = expectation(description: "Explicit enable starts a fresh debug capture after expiry")
        server.onDebugUpload = { uploaded.fulfill() }
        _ = try await api.setDiagnostics(enabled: true)
        await api.recordDiagnostic("voice", "state_changed", details: ["phase": .text("speaking")])
        await fulfillment(of: [uploaded], timeout: 5)
        XCTAssertEqual(server.debugBatches.count, 1)
        let events = try XCTUnwrap(server.debugBatches.first?["events"] as? [[String: Any]])
        XCTAssertTrue(events.contains { ($0["details"] as? [String: Any])?["phase"] as? String == "speaking" })
        XCTAssertFalse(events.contains { ($0["details"] as? [String: Any])?["phase"] as? String == "listening" },
                       "Re-enabling capture must not revive the expired queue")
        await api.stopDiagnostics()
    }

    func testVoiceOfferRequestsGPTLiveAndWaitsForReasoningObserver() async throws {
        let api = makeAPI()
        try await api.login(email: "qa@example.test", password: "local-test")
        _ = try await api.openVoice(sdp: "test-live-duplex-offer", arabic: false)
        XCTAssertEqual(server.voiceOffer["sdp"], "test-live-duplex-offer")
        XCTAssertEqual(server.voiceOffer["output_mode"], "gpt_live")
        try await api.waitForVoiceReasoning(path: "/design-preview/charm/voice/sessions/abcdefab-cdef-4abc-8def-abcdefabcdef/ready/")
        XCTAssertEqual(server.readinessCount, 2, "Capture must wait for an attached transcript observer")
    }

    func testControlledSpeechAudioPOSTUsesCSRFWithoutRetry() async throws {
        let api = makeAPI()
        try await api.login(email: "qa@example.test", password: "local-test")
        server.resetProtectedRequests()
        let base = "/design-preview/charm/voice/sessions/abcdefab-cdef-4abc-8def-abcdefabcdef/replies/abcdefab-cdef-4abc-8def-abcdefabcdef/"
        do { _ = try await api.voiceReplyAudio(path: "https://example.com" + base + "audio/?segment=0"); XCTFail("External speech URL accepted") }
        catch { }
        XCTAssertEqual(server.audioRequests.count, 0)
        do { _ = try await api.voiceReplyAudio(path: base + "audio/?segment=0"); XCTFail("Fixture CSRF rejection accepted") }
        catch { }
        XCTAssertEqual(server.audioRequests.count, 1, "Paid audio POST must never be automatically retried")
        XCTAssertEqual(server.audioRequests.first?["method"], "POST")
        XCTAssertEqual(server.audioRequests.first?["csrf"], "csrf-test")
        XCTAssertEqual(server.audioRequests.first?["origin"], "http://charm.test")
        XCTAssertTrue(server.audioRequests.first?["cookie"]?.contains("sessionid=initial") == true)
        XCTAssertEqual(server.protectedRequests.count, 1)
    }

    func testFormsPreservePlusSignsUnicodeAndReservedCharacters() async throws {
        let api = makeAPI()
        let email = "qa+ios@example.test"
        let password = "local+test &=مرحبا%"
        try await api.login(email: email, password: password)
        XCTAssertEqual(server.loginForm["username"], email)
        XCTAssertEqual(server.loginForm["password"], password)

        let text = "C++: 1+1 = 2 & مرحبًا %25"
        _ = try await api.saveMessage(text, path: nil, arabic: false)
        XCTAssertEqual(server.messageForm["message"], text)
    }

    func testConcurrentVoiceChatAndStreamWaitForOneRefresh() async throws {
        let api = makeAPI(expiring: true)
        try await api.login(email: "qa@example.test", password: "local-test")
        server.resetProtectedRequests()
        let started = expectation(description: "Refresh is blocked in flight")
        server.onRefresh = { started.fulfill() }

        let voice = Task { try await api.voiceUsage(arabic: false) }
        await fulfillment(of: [started], timeout: 3)
        let chats = Task { try await api.conversations(arabic: false) }
        let stream = Task {
            try await api.streamReply(path: SessionServer.conversationPath + "reply/") { _, _ in }
        }
        // Keep the refresh suspended long enough for both actor calls to enter.
        try await Task.sleep(for: .milliseconds(150))
        XCTAssertEqual(server.protectedRequests, [],
                       "Protected requests must not use the temporarily empty cookie jar")
        server.finishRefresh()

        _ = try await voice.value
        _ = try await chats.value
        try await stream.value
        XCTAssertEqual(server.refreshCount, 1)
        XCTAssertEqual(server.protectedRequests.count, 3)
        XCTAssertTrue(server.protectedRequests.allSatisfy { $0.contains("sessionid=renewed") })
    }

    func testSignOutInvalidatesRequestsWaitingForRefresh() async throws {
        let api = makeAPI(expiring: true)
        try await api.login(email: "qa@example.test", password: "local-test")
        server.resetProtectedRequests()
        let started = expectation(description: "Refresh is blocked in flight")
        server.onRefresh = { started.fulfill() }
        let voice = Task { try await api.voiceUsage(arabic: false) }
        await fulfillment(of: [started], timeout: 3)
        let chats = Task { try await api.conversations(arabic: false) }
        try await Task.sleep(for: .milliseconds(100))

        try await api.forgetSavedSession()
        let signOut = Task { try await api.logout() }
        server.finishRefresh()
        try await signOut.value

        do { _ = try await voice.value; XCTFail("An old voice request survived sign-out") }
        catch { }
        do { _ = try await chats.value; XCTFail("An old chat request survived sign-out") }
        catch { }
        XCTAssertEqual(server.protectedRequests, [])
        XCTAssertEqual(server.revokedToken, "rotated-refresh")

        // A fresh login must be usable after the canceled generation is gone.
        server.expiring = false
        try await api.login(email: "qa@example.test", password: "local-test")
        _ = try await api.voiceUsage(arabic: false)
        _ = try await api.conversations(arabic: false)
    }

    func testOldRequestRejectedDuringRefreshWaitsForNewCookie() async throws {
        let api = makeAPI()
        try await api.login(email: "qa@example.test", password: "local-test")
        server.resetProtectedRequests()
        let conversationStarted = expectation(description: "Old-cookie request is in flight")
        server.onConversation = { conversationStarted.fulfill() }
        server.holdNextConversation = true
        let chats = Task { try await api.conversations(arabic: false) }
        await fulfillment(of: [conversationStarted], timeout: 3)

        let refreshStarted = expectation(description: "Another request starts refresh")
        server.onRefresh = { refreshStarted.fulfill() }
        server.rejectNextUsage = true
        let voice = Task { try await api.voiceUsage(arabic: false) }
        await fulfillment(of: [refreshStarted], timeout: 3)
        server.rejectHeldConversation()
        try await Task.sleep(for: .milliseconds(150))
        server.finishRefresh()

        _ = try await chats.value
        _ = try await voice.value
        XCTAssertEqual(server.refreshCount, 1)
        XCTAssertEqual(server.protectedRequests.filter { $0.contains("sessionid=renewed") }.count, 2)
    }

    func testHomeAssistantSetupUsesRegisteredInstallationCookieAndControllerSecret() async throws {
        let api = makeAPI()
        try await api.login(email: "qa@example.test", password: "local-test")
        _ = try await api.homeAssistant("setup/", payload: ["instance_id": "fixture-home"])
        XCTAssertEqual(server.registrationCount, 1)
        XCTAssertEqual(server.homeAssistantStatuses, [200])
        XCTAssertTrue(server.allControllerBindingsMatched)
    }

    func testHomeAssistantUsesLowercaseLetterUUIDsForEveryConnectionAndCommandPath() async throws {
        let api = makeAPI()
        try await api.login(email: "qa@example.test", password: "local-test")
        let connection = "ABCDEFAB-CDEF-4ABC-8DEF-ABCDEFABCDEF"
        let command = "AAAAAAAB-BBCB-4CCD-8DDE-EEEFFFAAABBB"
        for endpoint in ["\(connection)/sync/", "\(connection)/poll/", "\(connection)/settings/",
                         "\(connection)/commands/\(command)/"] {
            _ = try await api.homeAssistant(endpoint)
        }
        XCTAssertEqual(server.homeAssistantPaths, [
            "/design-preview/charm/home-assistant/abcdefab-cdef-4abc-8def-abcdefabcdef/sync/",
            "/design-preview/charm/home-assistant/abcdefab-cdef-4abc-8def-abcdefabcdef/poll/",
            "/design-preview/charm/home-assistant/abcdefab-cdef-4abc-8def-abcdefabcdef/settings/",
            "/design-preview/charm/home-assistant/abcdefab-cdef-4abc-8def-abcdefabcdef/commands/aaaaaaab-bbcb-4ccd-8dde-eeefffaaabbb/",
        ])
        XCTAssertEqual(server.registrationCount, 1)
    }

    func testHomeAssistantCoordinationTimeoutsDoNotShortenInventoryRequests() async throws {
        let api = makeAPI()
        try await api.login(email: "qa@example.test", password: "local-test")
        let connection = "abcdefab-cdef-4abc-8def-abcdefabcdef"
        let command = "aaaaaaab-bbcb-4ccd-8dde-eeefffaaabbb"
        for endpoint in ["\(connection)/sync/", "\(connection)/poll/", "\(connection)/commands/\(command)/", "\(connection)/states/"] {
            _ = try await api.homeAssistant(endpoint)
        }
        let timeouts = server.homeAssistantTimeouts
        XCTAssertEqual(timeouts.count, 4)
        XCTAssertGreaterThan(timeouts[0], 3, "Inventory keeps its normal network timeout")
        XCTAssertEqual(timeouts[1], 3)
        XCTAssertEqual(timeouts[2], 3)
        XCTAssertGreaterThan(timeouts[3], 3, "State batches keep their existing timeout until recovery can fence late requests")
    }

    func testHomeAssistantHTML404ExplainsMissingEndpointWithoutReplay() async throws {
        let api = makeAPI()
        try await api.login(email: "qa@example.test", password: "local-test")
        server.nextHomeAssistantStatus = 404
        do {
            _ = try await api.homeAssistant("ABCDEFAB-CDEF-4ABC-8DEF-ABCDEFABCDEF/sync/")
            XCTFail("A missing bridge route must be surfaced")
        } catch {
            XCTAssertTrue(error.localizedDescription.contains("endpoint was not found"))
        }
        XCTAssertEqual(server.homeAssistantStatuses, [404])
        XCTAssertEqual(server.registrationCount, 1)
    }

    func testHomeAssistantSetupRetainsControllerBindingAfterAccessRefresh() async throws {
        let api = makeAPI(expiring: true)
        try await api.login(email: "qa@example.test", password: "local-test")
        let started = expectation(description: "Access refresh started")
        server.onRefresh = { started.fulfill() }
        let setup = Task { try await api.homeAssistant("setup/", payload: ["instance_id": "fixture-home"]) }
        await fulfillment(of: [started], timeout: 3)
        server.finishRefresh()
        _ = try await setup.value
        XCTAssertEqual(server.refreshCount, 1)
        XCTAssertEqual(server.registrationCount, 1)
        XCTAssertEqual(server.homeAssistantStatuses, [200])
        XCTAssertTrue(server.protectedRequests.last?.contains("sessionid=renewed") == true)
    }

    func testHomeAssistantRepairsChangedInstallationUsingSameControllerSecretOnce() async throws {
        let api = makeAPI()
        try await api.login(email: "qa@example.test", password: "local-test")
        let key = "charm.matter.installation-id"
        let original = UserDefaults.standard.object(forKey: key)
        defer { UserDefaults.standard.set(original, forKey: key) }
        UserDefaults.standard.set(UUID().uuidString, forKey: key)
        _ = try await api.homeAssistant("setup/", payload: ["instance_id": "fixture-home"])
        XCTAssertEqual(server.registrationCount, 2)
        XCTAssertEqual(server.homeAssistantStatuses, [403, 200])
        XCTAssertEqual(Set(server.registrationTokens).count, 1, "Repair must retain the saved controller secret")
        XCTAssertEqual(Set(server.registrationInstallations).count, 2)
        XCTAssertTrue(server.repairUsedCSRF)
    }

    func testHomeAssistantRepairRequiresRegistrationSuccessAndPreservesCredentialsOn404() async throws {
        let api = makeAPI()
        try await api.login(email: "qa@example.test", password: "local-test")
        server.invalidateControllerBinding()
        server.nextRegistrationStatus = 404
        do {
            _ = try await api.homeAssistant("setup/", payload: ["instance_id": "fixture-home"])
            XCTFail("A legacy registration 404 must not count as controller authentication")
        } catch {
            XCTAssertTrue(error.localizedDescription.contains("Sign out of Charm"))
        }
        XCTAssertEqual(server.homeAssistantStatuses, [403], "Do not replay setup when registration failed")
        XCTAssertEqual(server.registrationCount, 2)
        // A later supported response can repair with the original secret.
        _ = try await api.homeAssistant("setup/", payload: ["instance_id": "fixture-home"])
        XCTAssertEqual(server.homeAssistantStatuses, [403, 403, 200])
        XCTAssertEqual(server.registrationCount, 3)
        XCTAssertEqual(Set(server.registrationTokens).count, 1)
    }

    func testHomeAssistantPersistentControllerRejectionIsBounded() async throws {
        let api = makeAPI()
        try await api.login(email: "qa@example.test", password: "local-test")
        server.rejectHomeAssistant = true
        do {
            _ = try await api.homeAssistant("setup/", payload: ["instance_id": "fixture-home"])
            XCTFail("A repeated authentication failure must be surfaced")
        } catch {
            XCTAssertTrue(error.localizedDescription.contains("Sign out of Charm"))
        }
        XCTAssertEqual(server.homeAssistantStatuses, [403, 403])
        XCTAssertEqual(server.registrationCount, 2)
    }

    func testHomeAssistantDoesNotRepairOrReplayBridgeCommandsSettingsPollOrSync() async throws {
        let api = makeAPI()
        try await api.login(email: "qa@example.test", password: "local-test")
        server.rejectHomeAssistant = true
        for endpoint in ["fixture/sync/", "fixture/poll/", "fixture/settings/", "fixture/commands/command-id/"] {
            do {
                _ = try await api.homeAssistant(endpoint, payload: ["status": "started"])
                XCTFail("A bridge rejection must be surfaced")
            } catch {
                XCTAssertEqual(error.localizedDescription, "Mobile controller authentication required.")
            }
        }
        XCTAssertEqual(server.registrationCount, 1)
        XCTAssertEqual(server.homeAssistantStatuses, [403, 403, 403, 403])
    }

    func testHomeAssistantDoesNotRepairOtherSetupAccessFailures() async throws {
        let api = makeAPI()
        try await api.login(email: "qa@example.test", password: "local-test")
        server.homeAssistantError = "Account access denied."
        do {
            _ = try await api.homeAssistant("setup/", payload: ["instance_id": "fixture-home"])
            XCTFail("An unrelated access failure must be surfaced")
        } catch {
            XCTAssertEqual(error.localizedDescription, "Account access denied.")
        }
        XCTAssertEqual(server.registrationCount, 1)
        XCTAssertEqual(server.homeAssistantStatuses, [403])
    }

    func testConcurrentHomeAssistantRecoverySharesRegistrationAndBlocksProtectedRequests() async throws {
        let api = makeAPI()
        try await api.login(email: "qa@example.test", password: "local-test")
        server.invalidateControllerBinding()
        server.holdNextRegistration = true
        let started = expectation(description: "Controller registration blocked in flight")
        server.onRegistration = { started.fulfill() }
        let first = Task { try await api.homeAssistant("setup/", payload: ["instance_id": "fixture-home"]) }
        await fulfillment(of: [started], timeout: 3)
        server.resetProtectedRequests()
        let second = Task { try await api.homeAssistant("setup/", payload: ["instance_id": "fixture-home"]) }
        let voice = Task { try await api.voiceUsage(arabic: false) }
        try await Task.sleep(for: .milliseconds(150))
        XCTAssertEqual(server.protectedRequests, [], "Protected calls must wait for the credential exchange")
        server.finishRegistration()
        _ = try await first.value
        _ = try await second.value
        _ = try await voice.value
        XCTAssertEqual(server.registrationCount, 2)
        XCTAssertEqual(server.homeAssistantStatuses, [403, 200, 200])
        XCTAssertEqual(server.refreshCount, 0)
    }

    func testConcurrentSetupRejectionsShareRepairBeforeCSRFPreparationCompletes() async throws {
        let api = makeAPI()
        try await api.login(email: "qa@example.test", password: "local-test")
        server.invalidateControllerBinding()
        server.holdNextWorkspace = true
        let workspaceStarted = expectation(description: "Repair's CSRF preparation is held")
        server.onWorkspace = { workspaceStarted.fulfill() }
        let rejected = expectation(description: "Both setup requests initially rejected")
        rejected.expectedFulfillmentCount = 2
        server.onHomeAssistantRejected = { rejected.fulfill() }
        let first = Task { try await api.homeAssistant("setup/", payload: ["instance_id": "fixture-home"]) }
        await fulfillment(of: [workspaceStarted], timeout: 3)
        let second = Task { try await api.homeAssistant("setup/", payload: ["instance_id": "fixture-home"]) }
        await fulfillment(of: [rejected], timeout: 3)
        server.finishWorkspace()
        _ = try await first.value
        _ = try await second.value
        XCTAssertEqual(server.registrationCount, 2, "Overlapping CSRF preparation must share one registration")
        XCTAssertEqual(server.homeAssistantStatuses, [403, 403, 200, 200])
    }

    func testSignOutDuringControllerRepairRevokesNewCredentialWithoutRetryingSetup() async throws {
        let api = makeAPI()
        try await api.login(email: "qa@example.test", password: "local-test")
        server.invalidateControllerBinding()
        server.holdNextRegistration = true
        let started = expectation(description: "Controller registration blocked in flight")
        server.onRegistration = { started.fulfill() }
        let setup = Task { try await api.homeAssistant("setup/", payload: ["instance_id": "fixture-home"]) }
        await fulfillment(of: [started], timeout: 3)
        try await api.forgetSavedSession()
        let signOut = Task { try await api.logout() }
        server.finishRegistration()
        try await signOut.value
        do { _ = try await setup.value; XCTFail("Setup survived sign-out") }
        catch { }
        XCTAssertEqual(server.homeAssistantStatuses, [403])
        XCTAssertEqual(server.revokedToken, "registered-refresh-2")
    }
}

private final class SessionURLProtocol: URLProtocol {
    private static let lock = NSLock()
    private static var server: SessionServer?

    static func install(_ value: SessionServer?) {
        lock.lock()
        server = value
        lock.unlock()
    }

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        Self.lock.lock()
        let server = Self.server
        Self.lock.unlock()
        guard let server else {
            client?.urlProtocol(self, didFailWithError: URLError(.resourceUnavailable))
            return
        }
        server.handle(self)
    }

    override func stopLoading() { }

    func respond(_ status: Int, body: String, headers: [String: String] = [:]) {
        var headers = headers
        headers["Content-Type"] = "application/json"
        let response = HTTPURLResponse(url: request.url!, statusCode: status,
                                       httpVersion: "HTTP/1.1", headerFields: headers)!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Data(body.utf8))
        client?.urlProtocolDidFinishLoading(self)
    }
}

private final class SessionServer {
    static let conversationPath = "/design-preview/charm/conversations/00000000-0000-0000-0000-000000000001/"
    private let lock = NSLock()
    private var pendingRefresh: SessionURLProtocol?
    private var pendingConversation: SessionURLProtocol?
    private var requests: [String] = []
    private var lastVoiceOffer: [String: String] = [:]
    private var voiceAudioRequests: [[String: String]] = []
    private var readinessChecks = 0
    private var refreshes = 0
    private var lastLogin: [String: String] = [:]
    private var lastMessage: [String: String] = [:]
    private var revoked: String?
    private var registrations = 0
    private var controllerTokens: [String] = []
    private var controllerInstallations: [String] = []
    private var boundInstallation: String?
    private var boundControllerToken: String?
    private var boundSessionCookie: String?
    private var haStatuses: [Int] = []
    private var bindingsMatched = true
    private var repairCSRF = true
    private var pendingRegistration: SessionURLProtocol?
    private var pendingRegistrationBody: [String: String]?
    private var pendingWorkspace: SessionURLProtocol?
    var nextRegistrationStatus = 201
    var nextHomeAssistantStatus: Int?
    private var haPaths = [String]()
    private var haTimeouts = [TimeInterval]()
    private var debugPayloads = [[String: Any]]()
    private var debugAuthenticated = true
    var debugUploadStatus = 200
    var debugExpiresAt = "2038-01-01T00:00:00Z"
    var onDebugUpload: (() -> Void)?
    var holdNextDebugStatus = false
    var onDebugStatus: (() -> Void)?
    private var pendingDebugStatus: SessionURLProtocol?
    var rejectHomeAssistant = false
    var homeAssistantError: String?
    var holdNextRegistration = false
    var onRegistration: (() -> Void)?
    var holdNextWorkspace = false
    var onWorkspace: (() -> Void)?
    var onHomeAssistantRejected: (() -> Void)?
    var expiring: Bool
    var onRefresh: (() -> Void)?
    var onConversation: (() -> Void)?
    var holdNextConversation = false
    var rejectNextUsage = false

    init(expiring: Bool) { self.expiring = expiring }

    private func locked<T>(_ action: () -> T) -> T {
        lock.lock()
        defer { lock.unlock() }
        return action()
    }

    var protectedRequests: [String] { locked { requests } }
    var voiceOffer: [String: String] { locked { lastVoiceOffer } }
    var audioRequests: [[String: String]] { locked { voiceAudioRequests } }
    var readinessCount: Int { locked { readinessChecks } }
    var refreshCount: Int { locked { refreshes } }
    var loginForm: [String: String] { locked { lastLogin } }
    var messageForm: [String: String] { locked { lastMessage } }
    var revokedToken: String? { locked { revoked } }
    var registrationCount: Int { locked { registrations } }
    var registrationTokens: [String] { locked { controllerTokens } }
    var registrationInstallations: [String] { locked { controllerInstallations } }
    var homeAssistantStatuses: [Int] { locked { haStatuses } }
    var homeAssistantPaths: [String] { locked { haPaths } }
    var homeAssistantTimeouts: [TimeInterval] { locked { haTimeouts } }
    var debugBatches: [[String: Any]] { locked { debugPayloads } }
    var debugRequestsAuthenticated: Bool { locked { debugAuthenticated } }
    var allControllerBindingsMatched: Bool { locked { bindingsMatched } }
    var repairUsedCSRF: Bool { locked { repairCSRF } }
    func resetProtectedRequests() { locked { requests.removeAll() } }
    func invalidateControllerBinding() { locked { boundInstallation = nil } }

    func finishDebugStatus(enabled: Bool) {
        let pending = locked { () -> SessionURLProtocol? in
            defer { pendingDebugStatus = nil }
            return pendingDebugStatus
        }
        pending?.respond(200, body: "{\"enabled\":\(enabled ? "true" : "false"),\"expires_at\":\"2038-01-01T00:00:00Z\"}")
    }

    private func cookie(_ value: String, lifetime: TimeInterval) -> String {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.timeZone = TimeZone(secondsFromGMT: 0)
        formatter.dateFormat = "EEE, dd MMM yyyy HH:mm:ss z"
        return "sessionid=\(value); Path=/; Expires=\(formatter.string(from: Date().addingTimeInterval(lifetime)))"
    }

    func finishRefresh() {
        let pending = locked { () -> SessionURLProtocol? in
            defer { pendingRefresh = nil }
            return pendingRefresh
        }
        locked { boundSessionCookie = "renewed" }
        pending?.respond(200, body: "{\"refresh_token\":\"rotated-refresh\",\"expires_at\":\"2038-01-01T00:00:00Z\"}",
                         headers: ["Set-Cookie": cookie("renewed", lifetime: 3600)])
    }

    func finishRegistration() {
        let pending = locked { () -> (SessionURLProtocol, [String: String])? in
            guard let transport = pendingRegistration, let values = pendingRegistrationBody else { return nil }
            pendingRegistration = nil
            pendingRegistrationBody = nil
            return (transport, values)
        }
        if let (transport, values) = pending { completeRegistration(transport, values: values) }
    }

    func finishWorkspace() {
        let pending = locked { () -> SessionURLProtocol? in
            defer { pendingWorkspace = nil }
            return pendingWorkspace
        }
        pending?.respond(200, body: "{}", headers: ["Set-Cookie": "csrftoken=csrf-test; Path=/"])
    }

    private func sessionCookie(_ request: URLRequest) -> String? {
        (request.value(forHTTPHeaderField: "Cookie") ?? "").split(separator: ";")
            .map { $0.trimmingCharacters(in: .whitespaces) }
            .first { $0.hasPrefix("sessionid=") }.map { String($0.dropFirst("sessionid=".count)) }
    }

    private func completeRegistration(_ transport: SessionURLProtocol, values: [String: String]) {
        let count = locked { () -> Int in
            boundInstallation = values["matter_installation_id"]
            boundControllerToken = values["matter_controller_token"]
            boundSessionCookie = sessionCookie(transport.request)
            return registrations
        }
        let token = count == 1 ? "initial-refresh" : "registered-refresh-\(count)"
        transport.respond(201, body: "{\"refresh_token\":\"\(token)\",\"expires_at\":\"2038-01-01T00:00:00Z\"}")
    }

    func rejectHeldConversation() {
        let pending = locked { () -> SessionURLProtocol? in
            defer { pendingConversation = nil }
            return pendingConversation
        }
        pending?.respond(404, body: "{}")
    }

    private func body(_ request: URLRequest) -> Data {
        if let data = request.httpBody { return data }
        guard let stream = request.httpBodyStream else { return Data() }
        stream.open()
        defer { stream.close() }
        var data = Data()
        var buffer = [UInt8](repeating: 0, count: 4096)
        while stream.hasBytesAvailable {
            let count = stream.read(&buffer, maxLength: buffer.count)
            guard count > 0 else { break }
            data.append(contentsOf: buffer.prefix(count))
        }
        return data
    }

    private func form(_ request: URLRequest) -> [String: String] {
        let encoded = String(decoding: body(request), as: UTF8.self)
        return Dictionary(uniqueKeysWithValues: encoded.split(separator: "&").map { item in
            let pair = item.split(separator: "=", maxSplits: 1, omittingEmptySubsequences: false)
            func decode(_ value: Substring) -> String {
                String(value).replacingOccurrences(of: "+", with: " ").removingPercentEncoding ?? ""
            }
            return (decode(pair[0]), pair.count == 2 ? decode(pair[1]) : "")
        })
    }

    func handle(_ transport: SessionURLProtocol) {
        let request = transport.request
        let path = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)!.path
        if path == "/account/login/", request.httpMethod == "GET" {
            transport.respond(200, body: "{}", headers: ["Set-Cookie": "csrftoken=csrf-test; Path=/"])
        } else if path == "/account/login/" {
            let values = form(request)
            locked { lastLogin = values }
            transport.respond(302, body: "{}", headers: [
                "Set-Cookie": cookie("initial", lifetime: expiring ? 60 : 3600)
            ])
        } else if path == "/account/mobile-session/" {
            let json = (try? JSONSerialization.jsonObject(with: body(request))) as? [String: String] ?? [:]
            let valid = sessionCookie(request) != nil && request.value(forHTTPHeaderField: "X-CSRFToken") == "csrf-test"
                && UUID(uuidString: json["matter_installation_id"] ?? "") != nil
                && (40...128).contains(json["matter_controller_token"]?.count ?? 0)
            let status = locked { () -> Int in
                registrations += 1
                controllerTokens.append(json["matter_controller_token"] ?? "")
                controllerInstallations.append(json["matter_installation_id"] ?? "")
                if registrations > 1 { repairCSRF = repairCSRF && valid }
                let status = nextRegistrationStatus
                nextRegistrationStatus = 201
                return status
            }
            guard valid else { transport.respond(403, body: "{}"); return }
            guard status == 201 else { transport.respond(status, body: "{}"); return }
            if holdNextRegistration {
                holdNextRegistration = false
                locked { pendingRegistration = transport; pendingRegistrationBody = json }
                onRegistration?()
            } else { completeRegistration(transport, values: json) }
        } else if path == "/account/mobile-session/refresh/" {
            locked { refreshes += 1; pendingRefresh = transport }
            onRefresh?()
        } else if path == "/account/mobile-session/revoke/" {
            let json = (try? JSONSerialization.jsonObject(with: body(request))) as? [String: String]
            locked { revoked = json?["refresh_token"] }
            transport.respond(200, body: "{}")
        } else if path.hasPrefix("/design-preview/charm/") {
            let cookie = request.value(forHTTPHeaderField: "Cookie") ?? ""
            locked { requests.append(cookie) }
            guard cookie.contains("sessionid=") else {
                transport.respond(404, body: "{}")
                return
            }
            if path.hasPrefix("/design-preview/charm/debug/") {
                if path.hasSuffix("/status/"), holdNextDebugStatus {
                    holdNextDebugStatus = false
                    locked { pendingDebugStatus = transport }
                    onDebugStatus?()
                } else if path.hasSuffix("/events/"), request.httpMethod == "POST" {
                    let json = (try? JSONSerialization.jsonObject(with: body(request))) as? [String: Any] ?? [:]
                    let matched = locked {
                        sessionCookie(request) == boundSessionCookie
                            && request.value(forHTTPHeaderField: "X-Charm-Matter-Token") == boundControllerToken
                            && json["installation_id"] as? String == boundInstallation
                    }
                    locked { debugPayloads.append(json); debugAuthenticated = debugAuthenticated && matched }
                    let count = (json["events"] as? [Any])?.count ?? 0
                    transport.respond(matched ? debugUploadStatus : 403, body: "{\"accepted\":\(count),\"enabled\":true}")
                    onDebugUpload?()
                } else {
                    transport.respond(200, body: "{\"enabled\":true,\"expires_at\":\"\(debugExpiresAt)\",\"events\":[]}")
                }
            } else if path.hasPrefix("/design-preview/charm/home-assistant/") {
                let forcedStatus = locked { () -> Int? in
                    haPaths.append(path)
                    haTimeouts.append(request.timeoutInterval)
                    defer { nextHomeAssistantStatus = nil }
                    return nextHomeAssistantStatus
                }
                if let forcedStatus {
                    locked { haStatuses.append(forcedStatus) }
                    transport.respond(forcedStatus, body: "<!doctype html><title>Not Found</title>")
                    return
                }
                let json = (try? JSONSerialization.jsonObject(with: body(request))) as? [String: Any] ?? [:]
                let matched = locked {
                    sessionCookie(request) == boundSessionCookie
                        && request.value(forHTTPHeaderField: "X-Charm-Matter-Token") == boundControllerToken
                        && (!path.hasSuffix("/setup/") || json["installation_id"] as? String == boundInstallation)
                }
                let allowed = matched && !rejectHomeAssistant && homeAssistantError == nil
                locked { haStatuses.append(allowed ? 200 : 403); bindingsMatched = bindingsMatched && matched }
                if !allowed { onHomeAssistantRejected?() }
                transport.respond(allowed ? 200 : 403, body: allowed
                    ? "{\"connection_id\":\"fixture-connection\"}"
                    : "{\"error\":\"\(homeAssistantError ?? "Mobile controller authentication required.")\"}")
            } else if path == "/design-preview/charm/" {
                if holdNextWorkspace {
                    holdNextWorkspace = false
                    locked { pendingWorkspace = transport }
                    onWorkspace?()
                } else {
                    transport.respond(200, body: "{}", headers: ["Set-Cookie": "csrftoken=csrf-test; Path=/"])
                }
            } else if path.hasSuffix("/voice/usage/") {
                if rejectNextUsage {
                    rejectNextUsage = false
                    transport.respond(404, body: "{}")
                    return
                }
                transport.respond(200, body: "{\"allowance\":{\"remaining_seconds\":900}}")
            } else if path == "/design-preview/charm/voice/sessions/", request.httpMethod == "POST" {
                let json = (try? JSONSerialization.jsonObject(with: body(request))) as? [String: String] ?? [:]
                locked { lastVoiceOffer = json }
                transport.respond(201, body: "{}")
            } else if path.contains("/voice/sessions/"), path.hasSuffix("/ready/") {
                let count = locked { readinessChecks += 1; return readinessChecks }
                transport.respond(200, body: count >= 2 ? "{\"ready\":true}" : "{\"ready\":false}")
            } else if path.contains("/voice/sessions/"), path.hasSuffix("/audio/") {
                locked { voiceAudioRequests.append([
                    "method": request.httpMethod ?? "", "csrf": request.value(forHTTPHeaderField: "X-CSRFToken") ?? "",
                    "cookie": cookie, "origin": request.value(forHTTPHeaderField: "Origin") ?? ""
                ]) }
                transport.respond(403, body: "{\"error\":\"CSRF verification failed\"}")
            } else if request.httpMethod == "GET" {
                if holdNextConversation {
                    holdNextConversation = false
                    locked { pendingConversation = transport }
                    onConversation?()
                    return
                }
                transport.respond(200, body: "{\"conversations\":[]}")
            } else if path.hasSuffix("/reply/") {
                transport.respond(200, body: "{\"reply_status\":\"complete\",\"messages\":[]}")
            } else {
                let values = form(request)
                locked { lastMessage = values }
                transport.respond(201, body: "{}")
            }
        } else {
            transport.respond(404, body: "{}")
        }
    }
}
