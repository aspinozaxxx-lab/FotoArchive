import XCTest
@testable import FotoArchive

final class ContractTests: XCTestCase {
    func testAddressAndOrigin() throws {
        let service = try Endpoint("EXAMPLE.test:8743/", pin: "")
        let api = ArchiveAPI(service)
        XCTAssertEqual(service.origin.absoluteString, "https://example.test:8743")
        XCTAssertThrowsError(try Endpoint("http://example.test", pin: ""))
        XCTAssertThrowsError(try Endpoint("example.test", pin: "deadbeef"))
        XCTAssertThrowsError(try Endpoint("u:p@example.test", pin: ""))
        XCTAssertThrowsError(try service.url("//different.test/file"))
        let req = try api.request("/api/phone/chunk/a/main?offset=9", method: "PUT", cellular: false)
        XCTAssertEqual(req.value(forHTTPHeaderField: "Origin"), service.origin.absoluteString)
        XCTAssertEqual(req.value(forHTTPHeaderField: "X-FotoArchive"), "1")
        XCTAssertEqual(req.value(forHTTPHeaderField: "Content-Type"), "application/octet-stream")
        XCTAssertFalse(req.allowsCellularAccess)
    }
    func testArchiveContractAndLive() throws {
        let data = Data(#"{"items":[{"id":1000000000002,"version":1,"filename":"На озере.HEIC","media_kind":"photo","live_id":1000000000003,"live_version":1,"stack_expanded":0,"captured_at":"2002-03-01T04:05:06"}],"total":1,"files":1,"more":false,"offset":0}"#.utf8)
        let item = try JSONDecoder().decode(Page.self, from: data).items[0]
        XCTAssertTrue(item.isLive && item.isPhone)
        XCTAssertEqual(item.date, "01.03.2002")
        XCTAssertEqual(item.path("original", motion: true), "/media/original/1000000000003/1")
        XCTAssertEqual(item.path("preview"), "/media/preview/1000000000002/1")
        var q = Query()
        q.search("лето")
        q.toggle("a")
        q.toggle("b")
        XCTAssertEqual(q.people, ["a", "b"])
        XCTAssertTrue(q.q.isEmpty)
        q.search("море")
        XCTAssertTrue(q.people.isEmpty)
    }
}
