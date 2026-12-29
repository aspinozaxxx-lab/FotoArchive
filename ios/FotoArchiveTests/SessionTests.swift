import XCTest
import UIKit
import SwiftUI
import AVFoundation
import Photos
@testable import FotoArchive

final class SessionTests: XCTestCase {
    struct Fixture: Decodable { let pin, password: String; let disposable: Bool }

    @MainActor
    func testRealHTTPSAndResumption() async throws {
        guard let file = Bundle(for: Self.self).url(forResource: "Fixture", withExtension: "json") else {
            throw XCTSkip("Run bash test.sh with FA_INTEGRATION=1 for the loopback server.")
        }
        let fixture = try JSONDecoder().decode(Fixture.self, from: Data(contentsOf: file))
        #if targetEnvironment(simulator)
        if fixture.disposable {
            let folder = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]
            try Data().write(to: folder.appendingPathComponent("FixtureReady"))
            let ready = folder.appendingPathComponent("FixturePhotosReady")
            for _ in 0..<120 {
                if FileManager.default.fileExists(atPath: ready.path) { break }
                try await Task.sleep(for: .milliseconds(250))
            }
            XCTAssertTrue(FileManager.default.fileExists(atPath: ready.path))
        }
        #endif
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
        #if targetEnvironment(simulator)
        // Only a throwaway CI simulator may add a new asset to Photos.
        // Never enumerate a personal library, even when running locally.
        if fixture.disposable {
            let auth = PHPhotoLibrary.authorizationStatus(for: .readWrite)
            let add = PHPhotoLibrary.authorizationStatus(for: .addOnly)
            print("test server Photos access", auth.rawValue, add.rawValue)
            XCTAssertEqual(auth, .authorized)
            XCTAssertEqual(add, .authorized)
            if auth == .authorized && add == .authorized {
                let saved = try await fileOnServer.save(video: false)
                let identifier = try XCTUnwrap(saved)
                let fresh = try await upload.transfer(identifier) { _,_ in }
                XCTAssertFalse(fresh, "PhotoKit must round-trip the exact original")
                print("test server PhotoKit round trip OK")
            }
        }
        #endif
        let motion = try await Exported.fetch(video, from: api)
        defer { motion.clear() }
        let paired = try Material.scan(file: motion.files[0], name: "Pair.MOV", role: "motion")
        let liveCreated = try await upload.push([material, paired], captured: nil) { _,_ in }
        XCTAssertTrue(liveCreated)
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
