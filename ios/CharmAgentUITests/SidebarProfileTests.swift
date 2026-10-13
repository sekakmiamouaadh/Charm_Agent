import XCTest

final class SidebarProfileTests: XCTestCase {
    func testSavedChatOpensFromWholeRowAndReturnsToVoice() {
        let app = XCUIApplication()
        app.launchArguments = ["--charm-preview-english", "--charm-preview-home", "--charm-preview-history",
                               "--charm-preview-thread",
                               "--charm-preview-drawer-open"]
        app.launch()

        let saved = app.buttons["recent-chat-preview-chat"]
        XCTAssertTrue(saved.waitForExistence(timeout: 5))
        saved.coordinate(withNormalizedOffset: CGVector(dx: 0.82, dy: 0.5)).tap()
        let compactVoice = app.buttons["Return to voice"]
        let composer = app.textFields["message-composer"]
        XCTAssertTrue(compactVoice.waitForExistence(timeout: 5))
        XCTAssertTrue(composer.exists)
        let compactWidth = compactVoice.frame.width
        XCTAssertLessThan(compactVoice.frame.maxX, composer.frame.minX)
        XCTAssertLessThan(abs(compactVoice.frame.midY - composer.frame.midY), 36)
        composer.tap()
        composer.typeText("hello")
        XCTAssertTrue(app.buttons["Send message"].isEnabled)
        compactVoice.tap()
        let fullVoice = app.buttons["Start voice"]
        XCTAssertTrue(fullVoice.waitForExistence(timeout: 5))
        XCTAssertGreaterThan(fullVoice.frame.width, compactWidth * 2)
        XCTAssertTrue(app.staticTexts["Start voice when you’re ready."].exists)
        XCTAssertFalse(app.staticTexts["Hi, I'm Charm, your AI home assistant. Tap Start voice when you're ready."].exists)
        XCTAssertTrue(app.buttons["Conversation"].waitForExistence(timeout: 5))
        app.buttons["Conversation"].tap()
        XCTAssertTrue(app.buttons["Return to voice"].waitForExistence(timeout: 5))
        XCTAssertEqual(app.textFields["message-composer"].value as? String, "hello")
        XCTAssertTrue(app.buttons["Open menu"].exists)
    }

    func testProfileRowOpensAccountRepeatedlyFromEmptyArea() {
        let app = XCUIApplication()
        app.launchArguments = ["--charm-preview-english", "--charm-preview-home", "--charm-preview-drawer-open"]
        app.launch()

        for attempt in 0..<4 {
            let profile = app.buttons["profile-settings-button"]
            XCTAssertTrue(profile.waitForExistence(timeout: 5), "Profile missing on attempt \(attempt)")
            // The space between the name and chevron must be tappable too.
            profile.coordinate(withNormalizedOffset: CGVector(dx: 0.84, dy: 0.5)).tap()
            XCTAssertTrue(app.staticTexts["PREFERENCES"].waitForExistence(timeout: 5),
                          "Account did not open on attempt \(attempt)")
            app.buttons["Close account"].tap()
            XCTAssertTrue(app.buttons["Open menu"].waitForExistence(timeout: 5))
            app.buttons["Open menu"].tap()
        }
    }
}
