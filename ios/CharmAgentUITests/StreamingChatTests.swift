import Network
import XCTest

final class StreamingChatTests: XCTestCase {
    private var listener: NWListener?

    override func tearDown() {
        listener?.cancel()
        listener = nil
        super.tearDown()
    }

    func testFirstNetworkTextAppearsBeforeTheServerFinishes() throws {
        let ready = expectation(description: "Local SSE server is listening")
        let queue = DispatchQueue(label: "net.charmtechnology.streaming-test")
        let server = try NWListener(using: .tcp, on: NWEndpoint.Port(rawValue: 19083)!)
        listener = server
        server.stateUpdateHandler = { state in
            if case .ready = state { ready.fulfill() }
        }
        server.newConnectionHandler = { connection in
            connection.start(queue: queue)
            connection.receive(minimumIncompleteLength: 1, maximumLength: 65_536) { _, _, _, _ in
                let first = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream; charset=utf-8\r\nCache-Control: no-cache\r\nConnection: close\r\n\r\nevent: start\ndata: {\"thinking\":false}\n\nevent: text\ndata: {\"delta\":\"Hello from \"}\n\n"
                connection.send(content: Data(first.utf8), completion: .contentProcessed { _ in
                    queue.asyncAfter(deadline: .now() + 4) {
                        let second = "event: text\ndata: {\"delta\":\"the live stream.\"}\n\n"
                        connection.send(content: Data(second.utf8), completion: .contentProcessed { _ in
                            queue.asyncAfter(deadline: .now() + 1) {
                                let detail = "{\"detail\":{\"reply_status\":\"complete\",\"messages\":[{\"role\":\"user\",\"text\":\"Test a live reply\"},{\"role\":\"assistant\",\"text\":\"Hello from the live stream.\"}]}}"
                                let complete = "event: complete\ndata: \(detail)\n\n"
                                connection.send(content: Data(complete.utf8), completion: .contentProcessed { _ in
                                    connection.cancel()
                                })
                            }
                        })
                    }
                })
            }
        }
        server.start(queue: queue)
        wait(for: [ready], timeout: 5)

        let app = XCUIApplication()
        app.launchArguments = ["--charm-preview-english", "--charm-preview-network-stream"]
        app.launch()

        let start = app.buttons["start-network-stream-test"]
        XCTAssertTrue(start.waitForExistence(timeout: 5))
        start.tap()

        let reply = app.staticTexts["assistant-reply"]
        XCTAssertTrue(reply.waitForExistence(timeout: 5))
        let firstChunk = expectation(for: NSPredicate(
            format: "label CONTAINS %@ AND label != %@", "Hello from", "Hello from the live stream."
        ), evaluatedWith: reply)
        wait(for: [firstChunk], timeout: 3)
        XCTAssertFalse(reply.label.contains("the live stream"),
                       "The complete answer appeared before the delayed SSE chunk arrived")

        let complete = expectation(for: NSPredicate(
            format: "label == %@", "Hello from the live stream."
        ), evaluatedWith: reply)
        wait(for: [complete], timeout: 9)
    }
    func testStopKeepsPartialAnswerAndPreventsDelayedText() throws {
        let ready = expectation(description: "Local SSE server is listening")
        let queue = DispatchQueue(label: "net.charmtechnology.stop-test")
        let server = try NWListener(using: .tcp, on: NWEndpoint.Port(rawValue: 19083)!)
        listener = server
        server.stateUpdateHandler = { state in
            if case .ready = state { ready.fulfill() }
        }
        server.newConnectionHandler = { connection in
            connection.start(queue: queue)
            connection.receive(minimumIncompleteLength: 1, maximumLength: 65_536) { _, _, _, _ in
                let first = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream; charset=utf-8\r\nCache-Control: no-cache\r\nConnection: close\r\n\r\nevent: text\ndata: {\"delta\":\"This answer starts here\"}\n\n"
                connection.send(content: Data(first.utf8), completion: .contentProcessed { _ in
                    queue.asyncAfter(deadline: .now() + 3) {
                        let late = "event: text\ndata: {\"delta\":\" but should not continue\"}\n\n"
                        connection.send(content: Data(late.utf8), completion: .contentProcessed { _ in
                            connection.cancel()
                        })
                    }
                })
            }
        }
        server.start(queue: queue)
        wait(for: [ready], timeout: 5)

        let app = XCUIApplication()
        app.launchArguments = ["--charm-preview-english", "--charm-preview-network-stream"]
        app.launch()
        let start = app.buttons["start-network-stream-test"]
        XCTAssertTrue(start.waitForExistence(timeout: 5))
        start.tap()
        let reply = app.staticTexts["assistant-reply"]
        let firstChunk = expectation(for: NSPredicate(format: "label CONTAINS %@",
                                                        "This answer starts here"), evaluatedWith: reply)
        wait(for: [firstChunk], timeout: 5)
        let stop = app.buttons["Stop response"]
        XCTAssertTrue(stop.exists)
        stop.tap()
        XCTAssertFalse(stop.exists)
        XCTAssertFalse(reply.label.contains("should not continue"))
        sleep(4)
        XCTAssertTrue(reply.label.contains("This answer starts here"))
        XCTAssertFalse(reply.label.contains("should not continue"))
    }

}
