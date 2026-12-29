#if FA_FIXTURE && DEBUG && targetEnvironment(simulator)
import Photos
import Foundation

/// Only built by test.sh for the simulator. No enumeration of library assets.
enum PhotoKitTest {
    private struct Fixture: Decodable { let pin, password: String; let disposable: Bool }
    static func runIfRequested() async {
        guard ProcessInfo.processInfo.arguments.contains("--test-photos") else { return }
        let folder = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]
        let source = folder.appendingPathComponent("Disposable.json")
        let result = folder.appendingPathComponent("Result.txt")
        var message = "error"
        defer { try? (message + "\n").write(to: result, atomically: true, encoding: .utf8) }
        do {
            let config = try JSONDecoder().decode(Fixture.self, from: Data(contentsOf: source))
            try FileManager.default.removeItem(at: source)
            guard config.disposable else { return }
            let auth = PHPhotoLibrary.authorizationStatus(for: .readWrite)
            let add = PHPhotoLibrary.authorizationStatus(for: .addOnly)
            guard auth == .authorized && add == .authorized else {
                message = "Photos permissions: \(auth.rawValue), \(add.rawValue)"
                return
            }
            let api = ArchiveAPI(try Endpoint("127.0.0.1:8743", pin: config.pin))
            defer { api.close() }
            let _: ArchiveAccount = try await api.post("login", Login(user: "test", password: config.password))
            let page: Page = try await api.get("/api/phone")
            guard let item = page.items.first(where: { !$0.isLive && !$0.isVideo }) else {
                message = "No test JPEG"; return
            }
            let files = try await Exported.fetch(item, from: api)
            defer { files.clear() }
            guard let localID = try await files.save(video: false) else {
                message = "PhotoKit did not return a local identifier"; return
            }
            let copy = try await Upload(api: api, cellular: false).transfer(localID) { _,_ in }
            message = copy ? "Original bytes changed" : "OK PhotoKit round trip, identical JPEG"
        } catch { message = (error as NSError).domain + " \( (error as NSError).code )" }
    }
}
#endif
