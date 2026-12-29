import XCTest
import UIKit
import SwiftUI
import AVFoundation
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
        } catch { XCTAssertTrue(error is URLError, error.localizedDescription) }
        do {
            let _: Page = try await api.get("/api/phone")
            XCTFail("Accepted an anonymous reader")
        } catch ArchiveError.status(401) {}
        print("test server accepted the TLS connection")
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
        XCTAssertTrue(gallery.more)
        gallery.next()
        await gallery.wait()
        XCTAssertEqual(gallery.rows.count, 144)
        XCTAssertTrue(gallery.more)
        gallery.next()
        await gallery.wait()
        XCTAssertEqual(Set(gallery.rows.map(\.id)).count, 149)
        XCTAssertFalse(gallery.more)
        query.media_kind = "video"
        gallery.apply(query)
        await gallery.wait()
        let video = try XCTUnwrap(gallery.rows.first)
        XCTAssertTrue(video.isVideo)
        let loader = PlaybackLoader(api: api, item: video)
        let media = loader.makeAsset(id: video.id)
        let duration = try await media.load(.duration)
        XCTAssertEqual(duration.seconds, 3, accuracy: 0.1)
        let generator = AVAssetImageGenerator(asset: media)
        let result = try await generator.image(at: CMTime(seconds: 2, preferredTimescale: 600))
        XCTAssertEqual(result.image.width, 480)
        loader.stop()
        print("test server video frame decoded")
        query.media_kind = "photo"
        query.folder = "2003"
        gallery.apply(query)
        await gallery.wait()
        let first = try XCTUnwrap(gallery.rows.first)
        print("test server read gallery")
        let thumb = try await api.image(first.path("thumb"))
        XCTAssertGreaterThan(thumb.size.width, 100)
        try await renderScreens(api: api, gallery: gallery, item: first)
        print("test server rendered screens")
        let original = try await Exported.fetch(first, from: api)
        defer { original.clear() }
        let material = try Material.scan(file: original.files[0], name: first.filename, role: "main")
        let spec = Manifest(files: [material.part])
        let audit = AuditEntry(files:[Fingerprint(role:"main",sha256:material.part.sha256,size:material.part.size)])
        let absent = AuditEntry(files:[Fingerprint(role:"main",sha256:String(repeating:"0",count:64),size:material.part.size)])
        let before: AuditReply = try await api.post("phone/check",["items":[audit,absent]])
        XCTAssertEqual(before.results,[.archive,.missing])
        let dense = try await api.image(first.path("tiny"))
        XCTAssertLessThanOrEqual(max(dense.size.width,dense.size.height),88)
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
        let after: AuditReply = try await api.post("phone/check",["items":[audit]])
        XCTAssertEqual(after.results,[.inbox])
        let inbox: Page = try await api.get("/api/phone")
        XCTAssertEqual(inbox.files, 1)
        let item = try XCTUnwrap(inbox.items.first)
        let fileOnServer = try await Exported.fetch(item, from: api)
        defer { fileOnServer.clear() }
        XCTAssertEqual(try Data(contentsOf: fileOnServer.files[0]), bytes)
        let motion = try await Exported.fetch(video, from: api)
        defer { motion.clear() }
        let paired = try Material.scan(file: motion.files[0], name: "Pair.MOV", role: "motion")
        let liveCreated = try await upload.push([material, paired], captured: nil) { _,_ in }
        XCTAssertTrue(liveCreated)
        let pair = AuditEntry(files:audit.files+[Fingerprint(role:"motion",sha256:paired.part.sha256,size:paired.part.size)])
        let verified: AuditReply = try await api.post("phone/check",["items":[pair]])
        XCTAssertEqual(verified.results,[.inbox])
        let pairs: Page = try await api.get("/api/phone")
        let live = try XCTUnwrap(pairs.items.first(where: { $0.isLive }))
        let both = try await Exported.fetch(live, from: api)
        defer { both.clear() }
        XCTAssertEqual(both.files.count, 2)
        XCTAssertEqual(try Data(contentsOf: both.files[0]), bytes)
        XCTAssertEqual(try Data(contentsOf: both.files[1]), try Data(contentsOf: motion.files[0]))
        let silent = PlaybackLoader(api: api, item: live)
        let clip = silent.makeAsset(id: live.id)
        let length = try await clip.load(.duration)
        XCTAssertEqual(length.seconds, 3, accuracy: 0.2)
        silent.stop()
        print("test server Live pair OK")
        print("test server upload complete")
        let _: NoBody = try await api.post("logout", NoBody())
        do {
            _ = try await api.data(api.request(item.path("original")))
            XCTFail("Session still active after sign-out")
        } catch ArchiveError.status(401) {}
    }

    @MainActor
    private func renderScreens(api: ArchiveAPI, gallery: Gallery, item: Asset) async throws {
        let scene = try XCTUnwrap(UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }.first)
        let overlay = UIWindow(windowScene: scene)
        let account = Account()
        account.address = ""; account.user = ""; account.pin = ""
        let folder = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]
        defer { overlay.isHidden = true }
        @MainActor func capture<V: View>(_ root: V, file: String) async throws {
            let host = UIHostingController(rootView: root.environmentObject(account).tint(.glacier)
                .preferredColorScheme(.dark).environment(\.locale, Locale(identifier: "ru_RU")))
            overlay.rootViewController = host
            overlay.makeKeyAndVisible()
            try await Task.sleep(for: .seconds(2))
            if file == "Gallery.png" {
                // The first cell was primed by the contract test. Verify every
                // visible tile, including the ones that must come over HTTPS.
                @MainActor func tiles(_ view: UIView) -> [UICollectionViewCell] {
                    if let list = view as? UICollectionView {
                        let cells = list.visibleCells.filter {
                            $0.accessibilityIdentifier?.hasPrefix("grid.asset.") == true
                        }
                        if !cells.isEmpty { return cells }
                    }
                    return view.subviews.flatMap { tiles($0) }
                }
                var counts = (loaded:0, visible:0)
                for _ in 0..<120 {
                    let visible = tiles(host.view).filter { view in
                        let rect = view.convert(view.bounds, to:host.view)
                        return view.window != nil && rect.intersects(host.view.bounds) && !view.isHidden
                    }
                    let loaded = visible.filter { cell in
                        cell.contentView.subviews.compactMap { $0 as? UIImageView }.first?.image != nil
                    }.count
                    counts = (loaded,visible.count)
                    if counts.visible >= 3 && counts.loaded == counts.visible { break }
                    try await Task.sleep(for:.milliseconds(100))
                }
                print("test server visible thumbnails",counts.loaded,counts.visible)
                XCTAssertGreaterThanOrEqual(counts.visible,3)
                XCTAssertEqual(counts.loaded,counts.visible)
            }
            let image = UIGraphicsImageRenderer(bounds: overlay.bounds).image { _ in
                overlay.drawHierarchy(in: overlay.bounds, afterScreenUpdates: true)
            }
            let data = try XCTUnwrap(image.pngData())
            XCTAssertGreaterThan(data.count, 10000)
            try data.write(to: folder.appendingPathComponent(file))
        }
        try await capture(ZStack { Aurora(); LoginView() }, file: "Login.png")
        try await capture(LibraryView(api: api), file: "Gallery.png")
        try await capture(Viewer(gallery: gallery, item: item), file: "Viewer.png")
        try await capture(TransferView(queue: TransferQueue(api: api), openInbox: {}), file: "Transfer.png")
    }
}
