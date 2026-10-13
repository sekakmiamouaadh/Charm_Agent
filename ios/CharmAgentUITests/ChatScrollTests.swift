import XCTest

final class ChatScrollTests: XCTestCase {
    func testSendingFocusesNewMessageAndDismissesKeyboard() {
        let app = XCUIApplication()
        app.launchArguments = ["--charm-preview-english", "--charm-preview-chat-scroll"]
        app.launch()

        let voice = app.buttons["Return to voice"]
        let send = app.buttons["Send message"]
        XCTAssertTrue(voice.waitForExistence(timeout: 5))
        XCTAssertTrue(send.exists)
        XCTAssertLessThanOrEqual(abs(voice.frame.width - send.frame.width), 3,
                                 "The chat voice control should match the send control")
        XCTAssertLessThanOrEqual(abs(voice.frame.height - send.frame.height), 3,
                                 "The chat voice control should match the composer height")

        let composer = app.textFields["message-composer"]
        XCTAssertTrue(composer.waitForExistence(timeout: 5))
        composer.tap()
        composer.typeText("Newest test message")
        app.buttons["Send message"].tap()

        let newest = app.staticTexts["Newest test message"]
        XCTAssertTrue(newest.waitForExistence(timeout: 5))
        for _ in 0..<5 { app.swipeUp() }
        XCTAssertTrue(newest.isHittable,
                      "The newest message must remain visible at the end of the chat")
        XCTAssertFalse(app.keyboards.firstMatch.exists,
                       "The keyboard should dismiss when the message is sent")
    }
}
