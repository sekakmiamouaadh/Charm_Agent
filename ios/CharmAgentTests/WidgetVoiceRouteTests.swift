import XCTest
@testable import CharmAgent

@MainActor
final class WidgetVoiceRouteTests: XCTestCase {
    func testOnlyExplicitVoiceStartLinkRequestsRecording() {
        XCTAssertTrue(AppModel.isWidgetVoiceStartURL(
            URL(string: "charm://voice?action=start")!
        ))
        XCTAssertFalse(AppModel.isWidgetVoiceStartURL(URL(string: "charm://voice")!))
        XCTAssertFalse(AppModel.isWidgetVoiceStartURL(URL(string: "charm://chat?action=start")!))
        XCTAssertFalse(AppModel.isWidgetVoiceStartURL(URL(string: "charm://voice?action=end")!))
    }
}
