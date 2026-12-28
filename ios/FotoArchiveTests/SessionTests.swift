import XCTest
import UIKit
@testable import FotoArchive

final class SessionTests: XCTestCase {
    struct Fixture: Decodable { let pin, password: String }

    @MainActor
    func testRealHTTPSAndResumption() async throws {
        guard let file = Bundle(for: Self.self).url(forResource: "Fixture", withExtension: "json") else {
            throw XCTSkip("Run bash test.sh with FA_INTEGRATION=1 for the loopback server.")
        }
        let fixture = try JSONDecoder().decode(Fixture.self, from: Data(contentsOf: file))
        let base = "https://127.0.0.1:8743"
        let api = ArchiveAPI(try Endpoint(base, pin: fixture.pin))
        defer { api.close() }
        let wrong = ArchiveAPI(try Endpoint(base, pin: String(repeating: "1", count: 64)))
        defer { wrong.close() }
        do {
            _ = try await wrong.data(wrong.request("/"))
            XCTFail("Accepted the wrong certificate")
        } catch { XCTAssertTrue(error is URLError) }
        do {
            let _: Page = try await api.get("/api/phone")
            XCTFail("Accepted an anonymous reader")
        } catch ArchiveError.status(401) {}
        let _: ArchiveAccount = try await api.post("login", Login(user: "test", password: fixture.password))
        let me: ArchiveAccount = try await api.get("/api/me")
        XCTAssertEqual(me.user, "test")
        let nav: Navigation = try await api.get("/api/navigation")
        XCTAssertEqual(nav.folders.first?.count, 149)
        let gallery = Gallery(api: api)
        var query = Query()
        query.stacks = false
        gallery.apply(query)
        await gallery.wait()
        XCTAssertTrue(gallery.error.isEmpty, gallery.error)
        XCTAssertEqual(gallery.rows.count, 72)
        gallery.next()
        await gallery.wait()
        gallery.next()
        await gallery.wait()
        XCTAssertEqual(Set(gallery.rows.map(\.id)).count, 149)
        XCTAssertFalse(gallery.more)
        query.media_kind = "video"
        gallery.apply(query)
        await gallery.wait()
        XCTAssertTrue(gallery.rows.isEmpty)
        query.media_kind = "photo"
        query.folder = "2003"
        gallery.apply(query)
        await gallery.wait()
        let first = try XCTUnwrap(gallery.rows.first)
        let thumb = try await api.image(first.path("thumb"))
        XCTAssertGreaterThan(thumb.size.width, 100)
        let original = try await Exported.fetch(first, from: api)
        defer { original.clear() }
        let material = try Material.scan(file: original.files[0], name: first.filename, role: "main")
        let spec = Manifest(files: [material.part])
        let start: Receipt = try await api.post("phone/begin", spec)
        let bytes = try Data(contentsOf: original.files[0])
        let path = "/api/phone/chunk/\(start.upload_id)/main?offset=0"
        _ = try await api.send(Data(bytes.prefix(83)), path: path, cellular: false)
        let check: Receipt = try await api.post("phone/begin", spec)
        XCTAssertEqual(check.offsets["main"], 83)
        let upload = Upload(api: api, cellular: false)
        let added = try await upload.push([material], captured: nil) { _,_ in }
        XCTAssertTrue(added)
        let twice = try await upload.push([material], captured: nil) { _,_ in }
        XCTAssertFalse(twice)
        let inbox: Page = try await api.get("/api/phone")
        XCTAssertEqual(inbox.files, 1)
        let item = try XCTUnwrap(inbox.items.first)
        let fileOnServer = try await Exported.fetch(item, from: api)
        defer { fileOnServer.clear() }
        XCTAssertEqual(try Data(contentsOf: fileOnServer.files[0]), bytes)
        let _: NoBody = try await api.post("logout", NoBody())
        do {
            _ = try await api.data(api.request(item.path("original")))
            XCTFail("Session still active after sign-out")
        } catch ArchiveError.status(401) {}
    }
}
