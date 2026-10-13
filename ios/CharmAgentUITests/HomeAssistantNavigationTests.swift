import Foundation
import XCTest

/// Runs against the loopback-only Home Assistant simulator fixture on the Mac host.
/// No production account, real Home Assistant token or physical device is used.
final class HomeAssistantNavigationTests: XCTestCase {
    private let fixtureOrigin = "http://127.0.0.1:19084"
    private let serverOrigin = "http://127.0.0.1:19085"
    private let connectionID = "abcdefab-cdef-4abc-8def-abcdefabcdef"
    private let validToken = "fixture-valid-token"
    private var app: XCUIApplication!
    private var account = ""

    override func setUpWithError() throws {
        continueAfterFailure = false
        account = "ha-ui-\(UUID().uuidString)@charm.invalid"
        _ = try fixture("reset", payload: [:])
    }

    override func tearDownWithError() throws {
        app?.terminate()
        app = nil
    }

    func testDebugModeToggleAndEventFeedInEnglishAndArabic() throws {
        for arguments in [["--charm-preview-light", "--charm-preview-english"],
                          ["--charm-preview-dark", "--charm-preview-arabic"]] {
            account = "debug-ui-\(UUID().uuidString)@charm.invalid"
            launch(extra: arguments)
            tap(app.buttons["settings-debug-link"])
            let toggle = app.switches["debug-mode-toggle"]
            XCTAssertTrue(toggle.waitForExistence(timeout: 8))
            let ready = NSPredicate(format: "enabled == true")
            expectation(for: ready, evaluatedWith: toggle)
            waitForExpectations(timeout: 8)
            XCTAssertEqual(toggle.value as? String, "0")
            tapSwitchThumb(toggle, rightToLeft: arguments.contains("--charm-preview-arabic"))
            let enabled = NSPredicate(format: "value == '1'")
            expectation(for: enabled, evaluatedWith: toggle)
            waitForExpectations(timeout: 8)
            XCTAssertTrue(app.staticTexts["diagnostics · enabled"].waitForExistence(timeout: 8))
            attach(arguments.contains("--charm-preview-arabic") ? "Arabic debug mode and event feed" : "English debug mode and event feed")
            expectation(for: ready, evaluatedWith: toggle)
            waitForExpectations(timeout: 8)
            tapSwitchThumb(toggle, rightToLeft: arguments.contains("--charm-preview-arabic"))
            let disabled = NSPredicate(format: "value == '0'")
            expectation(for: disabled, evaluatedWith: toggle)
            waitForExpectations(timeout: 8)
            app.terminate()
        }
        let requests = try fixture("requests")["requests"] as? [[String: Any]] ?? []
        let enabledValues = requests.filter {
            ($0["kind"] as? String) == "debug" &&
            ($0["path"] as? String)?.hasSuffix("/debug/settings/") == true
        }.compactMap { ($0["payload"] as? [String: Any])?["enabled"] as? Bool }
        XCTAssertEqual(enabledValues, [true, false, true, false],
                       "Both language layouts must actually save Debug mode on and off")
    }

    func testWholeRowOpensServerSetupInLightDarkAndArabic() throws {
        // These coordinates cover the actual logo, empty row area, and chevron.
        let appearances: [(String, [String], CGFloat)] = [
            ("Light English", ["--charm-preview-light", "--charm-preview-english"], 0.08),
            ("Dark English", ["--charm-preview-dark", "--charm-preview-english"], 0.72),
            ("Arabic", ["--charm-preview-light", "--charm-preview-arabic"], 0.94)
        ]
        for (name, arguments, tapPosition) in appearances {
            launch(extra: arguments, fromDrawer: true)
            tap(app.buttons["profile-settings-button"])
            tap(app.buttons["settings-voice-provider-link"])
            XCTAssertTrue(element("voice-provider-gpt-live").waitForExistence(timeout: 5))
            XCTAssertTrue(element("voice-provider-gpt-live").label.contains("GPT Live"),
                          "The active voice provider must visibly remain GPT Live in \(name)")
            XCTAssertTrue(app.buttons["voice-provider-elevenlabs"].exists)
            XCTAssertFalse(app.buttons["voice-provider-elevenlabs"].isEnabled,
                           "A future voice provider must not appear selectable before it is available")
            XCTAssertTrue(element("voice-provider-memory-note").exists)
            attach("\(name) voice provider availability and shared memory")
            app.navigationBars.element(boundBy: 0).buttons.element(boundBy: 0).tap()
            tap(app.buttons["settings-systems-link"])
            if name == "Light English" {
                XCTAssertTrue(app.images["Control4"].exists)
                XCTAssertTrue(app.images["KNX"].exists)
                XCTAssertEqual(app.staticTexts.matching(identifier: "Coming soon").count, 2)
                tap(app.buttons["systems-matter-link"])
                let matterNavigation = app.navigationBars["Devices"]
                XCTAssertTrue(matterNavigation.waitForExistence(timeout: 5))
                XCTAssertTrue(app.buttons["Add device"].exists)
                attach("Matter devices route remains reachable")
                matterNavigation.buttons.element(boundBy: 0).tap()
            }
            let row = app.buttons["systems-home-assistant-link"]
            reveal(row)
            XCTAssertTrue(app.images["home-assistant-logo"].exists,
                          "Systems must expose the Home Assistant logo in \(name)")
            attach("\(name) Systems logo and row")
            row.coordinate(withNormalizedOffset: CGVector(dx: tapPosition, dy: 0.5)).tap()
            XCTAssertTrue(element("ha-server-address").waitForExistence(timeout: 5))
            XCTAssertTrue(element("ha-access-token").exists)
            XCTAssertTrue(app.buttons["ha-discover"].exists)
            XCTAssertTrue(app.buttons["ha-connect"].exists)
            attach("\(name) Home Assistant connection setup")
            app.terminate()
        }
    }

    func testDiscoveryKeepsManualSetupAndRejectsInvalidAddressAndToken() throws {
        launch()
        openHomeAssistant()
        tap(app.buttons["ha-discover"])
        let discovered = app.buttons["ha-discovered-fixture-home"]
        XCTAssertTrue(discovered.waitForExistence(timeout: 10),
                      "The host must advertise the fixture using dns-sd before this test")
        tap(discovered)
        XCTAssertEqual(element("ha-server-address").value as? String, serverOrigin)
        attach("Bonjour discovers the fixture Home Assistant and selects its server address")

        fillConnection(address: "ftp://homeassistant.local:8123", token: validToken)
        tap(app.buttons["ha-connect"])
        expectStatus(containing: "origin")
        XCTAssertTrue(element("ha-server-address").exists)
        XCTAssertFalse(element("ha-server-origin").exists)
        XCTAssertEqual(try backendRequests(ending: "/setup/").count, 0,
                       "An invalid origin must not create a Charm connection")

        replace(element("ha-server-address"), with: serverOrigin)
        replace(element("ha-access-token"), with: "fixture-invalid-token")
        tap(app.buttons["ha-connect"])
        expectStatus(containing: "rejected the access token")
        XCTAssertTrue(element("ha-access-token").exists)
        XCTAssertFalse(element("ha-server-origin").exists)
        XCTAssertEqual(try backendRequests(ending: "/setup/").count, 0,
                       "Rejected Home Assistant credentials must not create a Charm connection")
        attach("Invalid Home Assistant token leaves recoverable setup")

        // Editing the URL clears the advertised identity. Selecting the result
        // again must restore it before account setup sends instance_id.
        tap(discovered)
        replace(element("ha-access-token"), with: validToken)
        tap(app.buttons["ha-connect"])
        expectConnected()
        let setup = try backendRequests(ending: "/setup/")
        XCTAssertEqual(setup.count, 1)
        let payload = try XCTUnwrap(setup.first?["payload"] as? [String: Any])
        XCTAssertEqual(payload["instance_id"] as? String, "fixture-home")
    }

    func testConnectImportsMixedInventoryAndFiltersByNameAndRoom() throws {
        launch()
        openHomeAssistant()
        connect()
        expectConnected()
        XCTAssertTrue((element("ha-server-origin").value as? String)?.contains(serverOrigin) == true)
        XCTAssertEqual(element("ha-device-count").value as? String, "2")
        XCTAssertEqual(element("ha-entity-count").value as? String, "3")

        for id in ["ha-device-device-bridge", "ha-device-device-empty",
                   "ha-entity-light.desk", "ha-entity-sensor.disabled",
                   "ha-entity-climate.unregistered"] {
            reveal(element(id))
        }
        attach("Mixed Home Assistant inventory includes disabled and unregistered entities")
        let syncs = try backendRequests(ending: "/sync/")
        XCTAssertFalse(syncs.isEmpty)
        XCTAssertTrue(syncs.allSatisfy {
            $0["path"] as? String == "/design-preview/charm/home-assistant/\(connectionID)/sync/"
        }, "Connection identifiers with letters must use the canonical lowercase backend route")
        let snapshot = try XCTUnwrap(syncs.first?["payload"] as? [String: Any])
        XCTAssertEqual((snapshot["devices"] as? [[String: Any]])?.count, 2)
        XCTAssertEqual((snapshot["entities"] as? [[String: Any]])?.count, 3)
        XCTAssertNil(snapshot["token"], "The Home Assistant credential must never enter account inventory")

        let search = element("ha-entity-search")
        reveal(search)
        replace(search, with: "thermostat")
        XCTAssertTrue(element("ha-entity-climate.unregistered").waitForExistence(timeout: 3))
        XCTAssertFalse(element("ha-entity-light.desk").exists)
        XCTAssertFalse(element("ha-entity-sensor.disabled").exists)
        attach("Inventory filtered by name")
        let keyboardDone = app.buttons["ha-keyboard-done"]
        XCTAssertTrue(keyboardDone.isHittable, "Home Assistant editing must expose a reachable Done control")
        keyboardDone.tap()
        XCTAssertFalse(app.keyboards.firstMatch.exists, "Done must dismiss the editing keyboard")

        replace(search, with: "Living room")
        XCTAssertTrue(element("ha-entity-light.desk").waitForExistence(timeout: 3))
        XCTAssertFalse(element("ha-entity-climate.unregistered").exists)
        replace(search, with: "")
        XCTAssertTrue(element("ha-entity-sensor.disabled").waitForExistence(timeout: 3))
    }

    func testSavedServerReconnectsAfterRelaunchAndCanBeChangedAndDisconnected() throws {
        launch()
        openHomeAssistant()
        connect()
        expectConnected()
        let setupCount = try backendRequests(ending: "/setup/").count
        app.terminate()

        // The account is intentionally reused: this exercises real Keychain restore.
        launch()
        openHomeAssistant()
        expectConnected()
        XCTAssertTrue((element("ha-server-origin").value as? String)?.contains(serverOrigin) == true)
        reveal(element("ha-entity-light.desk"))
        XCTAssertEqual(try backendRequests(ending: "/setup/").count, setupCount,
                       "Restoring saved credentials must not create another connection")
        attach("Saved Home Assistant server reconnects after relaunch")

        // SwiftUI Form can report the unscrolled frame as hittable after a
        // snapshot refresh. Return visibly to the management controls first.
        app.swipeDown()
        app.swipeDown()
        attach("Saved server controls before reconfigure")
        tap(app.buttons["ha-reconfigure"])
        let address = element("ha-server-address")
        XCTAssertTrue(address.waitForExistence(timeout: 5))
        XCTAssertEqual(address.value as? String, serverOrigin)
        replace(element("ha-access-token"), with: validToken)
        tap(app.buttons["ha-connect"])
        expectConnected()
        tap(app.buttons["ha-disconnect"])
        XCTAssertTrue(element("ha-server-address").waitForExistence(timeout: 5))
        XCTAssertFalse(element("ha-server-origin").exists)
        let settings = try backendRequests(ending: "/settings/")
        XCTAssertFalse(settings.isEmpty)
        XCTAssertTrue(settings.allSatisfy {
            $0["path"] as? String == "/design-preview/charm/home-assistant/\(connectionID)/settings/"
        }, "Disconnect must use the canonical lowercase connection settings route")
        attach("Disconnect returns to server setup")

        app.terminate()
        launch()
        openHomeAssistant()
        XCTAssertTrue(element("ha-server-address").waitForExistence(timeout: 5))
        XCTAssertFalse(element("ha-server-origin").exists,
                       "Disconnect must clear saved credentials across app launches")
    }

    func testBackendSetupFailureStaysDisconnectedAndCanRetry() throws {
        _ = try fixture("configure", payload: ["backend_mode": "setup_failure"])
        launch()
        openHomeAssistant()
        connect()
        expectStatus(containing: "fixture setup failure")
        XCTAssertTrue(element("ha-server-address").exists)
        XCTAssertFalse(element("ha-server-origin").exists)
        attach("Backend setup failure is visible and recoverable")

        _ = try fixture("configure", payload: ["backend_mode": "ok"])
        tap(app.buttons["ha-connect"])
        expectConnected()
        reveal(element("ha-entity-light.desk"))
    }

    func testInventorySyncFailureIsVisibleAndCanRecoverWithoutLosingServer() throws {
        _ = try fixture("configure", payload: ["backend_mode": "sync_failure"])
        launch()
        openHomeAssistant()
        connect()
        expectStatus(containing: "fixture sync failure")
        XCTAssertTrue(element("ha-server-origin").exists,
                      "A failed inventory upload must preserve the authenticated home server")
        attach("Inventory sync failure shows the saved server and recovery action")

        _ = try fixture("configure", payload: ["backend_mode": "ok"])
        tap(app.buttons["ha-retry-sync"])
        expectConnected()
        reveal(element("ha-entity-sensor.disabled"))
        reveal(element("ha-device-device-empty"))
        XCTAssertEqual(try backendRequests(ending: "/setup/").count, 1,
                       "Retrying inventory import must reuse the existing connection")
    }

    func testForegroundBridgeSendsCommandAndReportsServiceAcceptance() throws {
        // Register a real fixture login first, then change the installation ID
        // as a reinstall does while a controller credential remains available.
        launch(extra: ["--charm-preview-home-assistant-mismatched-installation"])
        openHomeAssistant()
        connect()
        expectConnected()
        let setup = try backendRequests(ending: "/setup/")
        XCTAssertEqual(setup.count, 2, "A rejected setup should be retried exactly once after registration")
        XCTAssertEqual(setup.compactMap { $0["controller_authenticated"] as? Bool }, [false, true])
        XCTAssertTrue(setup.allSatisfy { $0["session_authenticated"] as? Bool == true })
        let recovered = try fixture("status")
        XCTAssertEqual(recovered["mobile_registrations"] as? Int, 2,
                       "Expected initial login registration and one controller repair")
        XCTAssertEqual(recovered["controller_auth_rejections"] as? Int, 1)
        let commandID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        _ = try fixture("configure", payload: ["commands": [[
            "id": commandID, "entity_id": "light.desk", "domain": "light",
            "service": "turn_on", "data": ["brightness": 128]
        ]]])

        let deadline = Date().addingTimeInterval(10)
        var receipts = [[String: Any]]()
        while Date() < deadline {
            receipts = try backendRequests(ending: "/commands/\(commandID)/")
            if receipts.contains(where: { ($0["payload"] as? [String: Any])?["observation"] != nil }) {
                break
            }
            RunLoop.current.run(until: Date().addingTimeInterval(0.25))
        }
        XCTAssertEqual(receipts.compactMap { ($0["payload"] as? [String: Any])?["status"] as? String },
                       ["started", "accepted", "accepted"],
                       "The bridge must persist acceptance before the optional state feedback upgrade")
        let all = try fixture("requests")["requests"] as? [[String: Any]] ?? []
        let serviceCalls = all.filter { ($0["kind"] as? String) == "ha" &&
            ($0["path"] as? String) == "/api/services/light/turn_on" }
        XCTAssertEqual(serviceCalls.count, 1, "One command must produce one Home Assistant service request")
        let sent = try XCTUnwrap(serviceCalls.first?["payload"] as? [String: Any])
        XCTAssertEqual(sent["entity_id"] as? String, "light.desk")
        XCTAssertEqual(sent["brightness"] as? Int, 128)
        let firstAccepted = try XCTUnwrap(receipts.first { ($0["payload"] as? [String: Any])?["status"] as? String == "accepted" })
        XCTAssertNil((firstAccepted["payload"] as? [String: Any])?["observation"],
                     "Slow target reads must not delay the initial acceptance receipt")
        let accepted = try XCTUnwrap(receipts.last { ($0["payload"] as? [String: Any])?["status"] as? String == "accepted" })
        let observation = try XCTUnwrap((accepted["payload"] as? [String: Any])?["observation"] as? [String: Any])
        XCTAssertEqual(observation["entity_id"] as? String, "light.desk")
        XCTAssertEqual(observation["state"] as? String, "on")
        XCTAssertEqual(observation["after_service"] as? Bool, true)
        XCTAssertEqual((observation["attributes"] as? [String: Any])?["brightness"] as? Int, 128)
        XCTAssertLessThanOrEqual(observation["age_seconds"] as? Double ?? 99, 5)
        let reads = all.filter { $0["kind"] as? String == "ha" && $0["path"] as? String == "/api/states/light.desk" }
        XCTAssertEqual(reads.count, 1, "Accepted commands must read their exact target once for fresh feedback")
        let phoneRequests = all.filter { ($0["kind"] as? String) == "backend" &&
            ($0["path"] as? String)?.hasSuffix("/setup/") != true }
        XCTAssertFalse(phoneRequests.isEmpty)
        let canonicalPrefix = "/design-preview/charm/home-assistant/\(connectionID)/"
        XCTAssertTrue(phoneRequests.allSatisfy {
            guard let path = $0["path"] as? String else { return false }
            return path.hasPrefix(canonicalPrefix) && path == path.lowercased()
        }, "Sync, polling and command identifiers must retain canonical lowercase UUID paths")
        XCTAssertTrue(phoneRequests.allSatisfy { $0["controller_authenticated"] as? Bool == true &&
            $0["session_authenticated"] as? Bool == true },
            "Sync, polling and command receipts must use the registered account controller")
        let registrations = all.filter { ($0["path"] as? String) == "/account/mobile-session/" }
        XCTAssertEqual(registrations.count, 2, "Successful foreground requests must not trigger repeated registration")
        let installations = registrations.compactMap {
            ($0["payload"] as? [String: Any])?["matter_installation_id"] as? String
        }
        XCTAssertEqual(Set(installations).count, 2, "The fixture must exercise a changed installation identifier")
        reveal(element("ha-entity-light.desk"))
        XCTAssertTrue(element("ha-entity-light.desk").label.hasSuffix("on"),
                      "The connected inventory must show fresh Home Assistant feedback")
        attach("Reinstalled controller repaired authentication and read back the fixture light state")
    }

    func testLiveStatesPreserveTransitionsRecoverBaselineAndKeepAcceptanceWhenReadFails() throws {
        launch()
        openHomeAssistant()
        connect()
        expectConnected()
        waitForFixture { requests in
            requests.contains { ($0["path"] as? String)?.hasSuffix("/states/") == true &&
                ($0["payload"] as? [String: Any])?["baseline"] as? Bool == true }
        }
        // No state_changed event occurs during this interval. Same-socket
        // baselines must keep unchanged entities fresh beyond the 30 s window.
        RunLoop.current.run(until: Date().addingTimeInterval(31))
        let refreshed = try backendRequests(ending: "/states/").filter {
            ($0["payload"] as? [String: Any])?["baseline"] as? Bool == true
        }
        XCTAssertGreaterThanOrEqual(refreshed.count, 3,
                                    "Unchanged entities need initial and periodic fresh state baselines")
        let latestBaseline = try XCTUnwrap(refreshed.last?["payload"] as? [String: Any])
        let latestStates = try XCTUnwrap(latestBaseline["states"] as? [[String: Any]])
        XCTAssertTrue(latestStates.contains { $0["entity_id"] as? String == "light.desk" && $0["state"] as? String == "off" })
        XCTAssertTrue(latestStates.allSatisfy { ($0["age_seconds"] as? Double ?? 99) <= 5 })
        let changes = ["on", "off", "on"].map {
            ["entity_id": "light.desk", "state": $0, "attributes": ["brightness": 42]] as [String: Any]
        }
        _ = try fixture("configure", payload: ["emit_states": changes])
        waitForFixture { requests in
            let states = requests.filter { ($0["path"] as? String)?.hasSuffix("/states/") == true &&
                ($0["payload"] as? [String: Any])?["baseline"] as? Bool == false }
                .flatMap { ($0["payload"] as? [String: Any])?["states"] as? [[String: Any]] ?? [] }
            return states.compactMap { $0["state"] as? String } == ["on", "off", "on"]
        }
        let before = try backendRequests(ending: "/states/").filter {
            ($0["payload"] as? [String: Any])?["baseline"] as? Bool == true
        }.count
        _ = try fixture("configure", payload: ["close_event_sockets": true])
        waitForFixture { requests in
            requests.filter { ($0["path"] as? String)?.hasSuffix("/states/") == true &&
                ($0["payload"] as? [String: Any])?["baseline"] as? Bool == true }.count > before
        }
        // A read failure does not undo service acceptance or cause a replay.
        let commandID = "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff"
        _ = try fixture("configure", payload: ["state_read_mode": "failure", "commands": [[
            "id": commandID, "entity_id": "light.desk", "domain": "light", "service": "turn_off", "data": [:]
        ]]])
        waitForFixture { requests in
            requests.contains { ($0["path"] as? String)?.hasSuffix("/commands/\(commandID)/") == true &&
                ($0["payload"] as? [String: Any])?["status"] as? String == "accepted" }
        }
        let receipts = try backendRequests(ending: "/commands/\(commandID)/")
        XCTAssertEqual(receipts.compactMap { ($0["payload"] as? [String: Any])?["status"] as? String }, ["started", "accepted"])
        XCTAssertNil((receipts.last?["payload"] as? [String: Any])?["observation"])
        let all = try fixture("requests")["requests"] as? [[String: Any]] ?? []
        XCTAssertEqual(all.filter { $0["path"] as? String == "/api/services/light/turn_off" }.count, 1)
        XCTAssertEqual(all.filter { $0["path"] as? String == "/api/states/light.desk" }.count, 1)
        reveal(element("ha-entity-light.desk"))
        XCTAssertTrue(element("ha-entity-light.desk").label.hasSuffix("off"),
                      "Live state events continue independently of the failed read-back request")
        attach("Ordered live feedback reconnects and never retries an accepted service")
    }

    private func waitForFixture(_ predicate: ([[String: Any]]) -> Bool,
                                file: StaticString = #filePath, line: UInt = #line) {
        let deadline = Date().addingTimeInterval(10)
        repeat {
            if let requests = try? fixture("requests")["requests"] as? [[String: Any]], predicate(requests) { return }
            RunLoop.current.run(until: Date().addingTimeInterval(0.1))
        } while Date() < deadline
        XCTFail("Fixture did not receive the expected bridge request", file: file, line: line)
    }

    private func launch(extra: [String] = [], fromDrawer: Bool = false) {
        app = XCUIApplication()
        app.launchArguments = ["--charm-preview-home-assistant-network",
                               fromDrawer ? "--charm-preview-home" : "--charm-preview-settings",
                               extra.contains("--charm-preview-dark") ? "--charm-preview-dark" : "--charm-preview-light"] + extra
        if !extra.contains("--charm-preview-arabic") {
            app.launchArguments.append("--charm-preview-english")
        }
        if fromDrawer { app.launchArguments.append("--charm-preview-drawer-open") }
        app.launchEnvironment["CHARM_HA_FIXTURE_ACCOUNT"] = account
        app.launch()
    }

    private func openHomeAssistant() {
        tap(app.buttons["settings-systems-link"])
        tap(app.buttons["systems-home-assistant-link"])
        XCTAssertTrue(element("ha-server-address").waitForExistence(timeout: 5) ||
                      element("ha-server-origin").waitForExistence(timeout: 5))
    }

    private func fillConnection(address: String, token: String) {
        replace(element("ha-server-address"), with: address)
        replace(element("ha-access-token"), with: token)
    }

    private func connect() {
        fillConnection(address: serverOrigin, token: validToken)
        tap(app.buttons["ha-connect"])
    }

    private func expectConnected(file: StaticString = #filePath, line: UInt = #line) {
        let appeared = element("ha-server-origin").waitForExistence(timeout: 12)
        let status = element("ha-status")
        let detail = status.exists ? status.label : "No Home Assistant status is visible."
        XCTAssertTrue(appeared,
                      "Authenticated Home Assistant server did not appear. \(detail)", file: file, line: line)
        guard appeared else { return }
        expectStatus(containing: "Inventory synced", file: file, line: line)
        reveal(element("ha-server-origin"), file: file, line: line)
    }

    private func expectStatus(containing text: String, file: StaticString = #filePath,
                              line: UInt = #line) {
        let status = element("ha-status")
        reveal(status, file: file, line: line)
        let predicate = NSPredicate(format: "exists == true AND label CONTAINS[c] %@", text)
        let result = XCTWaiter.wait(for: [XCTNSPredicateExpectation(predicate: predicate,
                                                                  object: status)], timeout: 12)
        let detail = status.exists ? status.label : "No Home Assistant status is visible."
        XCTAssertEqual(result, .completed, "Expected status containing '\(text)', got '\(detail)'",
                       file: file, line: line)
    }

    private func element(_ identifier: String) -> XCUIElement {
        app.descendants(matching: .any).matching(identifier: identifier).firstMatch
    }

    private func reveal(_ target: XCUIElement, file: StaticString = #filePath, line: UInt = #line) {
        if target.waitForExistence(timeout: 2), target.isHittable { return }
        // Swiping from screen centre can hit the keyboard rather than the Form.
        // Keep it open while an editable target is already reachable.
        dismissKeyboardIfPresent()
        if target.exists, target.isHittable { return }
        for _ in 0..<7 {
            app.swipeUp()
            if target.exists, target.isHittable { return }
        }
        for _ in 0..<9 {
            app.swipeDown()
            if target.exists, target.isHittable { return }
        }
        XCTFail("Cannot reach \(target.identifier)", file: file, line: line)
    }

    private func dismissKeyboardIfPresent() {
        let done = app.buttons["ha-keyboard-done"]
        if app.keyboards.firstMatch.exists, done.exists, done.isHittable {
            done.tap()
        }
    }

    private func tap(_ target: XCUIElement, file: StaticString = #filePath, line: UInt = #line) {
        reveal(target, file: file, line: line)
        XCTAssertTrue(target.isEnabled, "\(target.identifier) is disabled", file: file, line: line)
        target.tap()
    }

    private func tapSwitchThumb(_ target: XCUIElement, rightToLeft: Bool) {
        // SwiftUI exposes the full labeled row as a switch. Its center is the
        // empty space between the label and the actual UISwitch thumb.
        let inner = target.descendants(matching: .switch).firstMatch
        if inner.exists, inner.isHittable {
            inner.tap()
        } else {
            target.coordinate(withNormalizedOffset:
                CGVector(dx: rightToLeft ? 0.12 : 0.88, dy: 0.5)).tap()
        }
    }

    private func replace(_ field: XCUIElement, with text: String) {
        reveal(field)
        field.tap()
        let current = field.value as? String ?? ""
        let isPlaceholder = current == field.placeholderValue
        if !current.isEmpty, !isPlaceholder {
            var selectedAll = false
            if field.elementType == .textField {
                field.press(forDuration: 1.1)
                for selectAll in [app.menuItems["Select All"], app.buttons["Select All"]] {
                    if selectAll.waitForExistence(timeout: 0.6), selectAll.isHittable {
                        selectAll.tap()
                        selectedAll = true
                        break
                    }
                }
            }
            if selectedAll {
                field.typeText(XCUIKeyboardKey.delete.rawValue)
            } else {
                // A centre tap can place the cursor within a URL. All fixture
                // values fit the field, so its trailing edge places it at end.
                field.coordinate(withNormalizedOffset: CGVector(dx: 0.98, dy: 0.5)).tap()
                field.typeText(String(repeating: XCUIKeyboardKey.delete.rawValue, count: current.count))
            }
        }
        if !text.isEmpty { field.typeText(text) }
        if field.elementType == .textField {
            let actual = field.value as? String ?? ""
            XCTAssertTrue(actual == text || (text.isEmpty && actual == field.placeholderValue),
                          "Field replacement failed for \(field.identifier): '\(actual)'")
        }
    }

    private func attach(_ name: String) {
        let attachment = XCTAttachment(screenshot: app.screenshot())
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }

    private func backendRequests(ending suffix: String) throws -> [[String: Any]] {
        let response = try fixture("requests")
        let requests = response["requests"] as? [[String: Any]] ?? []
        return requests.filter {
            ($0["kind"] as? String) == "backend" &&
            ($0["path"] as? String)?.hasSuffix(suffix) == true
        }
    }

    private func fixture(_ endpoint: String, payload: [String: Any]? = nil) throws -> [String: Any] {
        let url = URL(string: fixtureOrigin + "/__fixture/" + endpoint)!
        var request = URLRequest(url: url)
        request.timeoutInterval = 5
        if let payload {
            request.httpMethod = "POST"
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = try JSONSerialization.data(withJSONObject: payload)
        }
        let done = expectation(description: "Fixture \(endpoint)")
        var data: Data?
        var response: URLResponse?
        var failure: Error?
        URLSession.shared.dataTask(with: request) { result, received, error in
            data = result
            response = received
            failure = error
            done.fulfill()
        }.resume()
        wait(for: [done], timeout: 6)
        if let failure { throw failure }
        let status = try XCTUnwrap(response as? HTTPURLResponse)
        XCTAssertEqual(status.statusCode, 200, "Simulator fixture must be running on port 19084")
        return try JSONSerialization.jsonObject(with: XCTUnwrap(data)) as? [String: Any] ?? [:]
    }
}
