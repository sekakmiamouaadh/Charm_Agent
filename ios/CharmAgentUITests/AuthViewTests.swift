import XCTest

final class AuthViewTests: XCTestCase {
    func testEmailEntryKeepsTheEnteredValue() {
        let app = XCUIApplication()
        app.launchArguments = ["--charm-preview-auth", "--charm-preview-dark", "--charm-preview-english"]
        app.launch()

        let email = app.textFields["auth-email"]
        XCTAssertTrue(email.waitForExistence(timeout: 5))
        XCTAssertNotEqual(email.placeholderValue as? String, "name@example.com")
        let emptyAttachment = XCTAttachment(screenshot: app.screenshot())
        emptyAttachment.name = "Dark sign-in with neutral email hint"
        emptyAttachment.lifetime = .keepAlways
        add(emptyAttachment)
        email.tap()
        email.typeText("name@example.com")
        XCTAssertEqual(email.value as? String, "name@example.com")

        let attachment = XCTAttachment(screenshot: app.screenshot())
        attachment.name = "Dark sign-in with filled email"
        attachment.lifetime = .keepAlways
        add(attachment)
    }

    func testSignUpAndBackToSignIn() {
        let app = XCUIApplication()
        app.launchArguments = ["--charm-preview-auth", "--charm-preview-dark", "--charm-preview-english"]
        app.launch()

        let switchMode = app.buttons["auth-switch-mode"]
        XCTAssertTrue(switchMode.waitForExistence(timeout: 5))
        switchMode.tap()
        XCTAssertTrue(app.staticTexts["Make yourself at home."].waitForExistence(timeout: 5))
        XCTAssertTrue(app.textFields["auth-email"].exists)
        switchMode.tap()
        XCTAssertTrue(app.staticTexts["Welcome home."].waitForExistence(timeout: 5))
    }
}
