#if FA_FIXTURE && DEBUG && targetEnvironment(simulator)
import Photos
import SwiftUI

/// Only built by test.sh for the simulator. The one fixture JPEG is the
/// only asset opened. A user device can never enter this code path.
struct PhotoKitTest: View {
    @State private var message = "Preparing"
    var body: some View {
        Color.black.ignoresSafeArea().overlay {
            Text(message).foregroundStyle(.white).accessibilityIdentifier("PhotoKitResult")
        }.task { await run() }
    }
    private func run() async {
        let config = ProcessInfo.processInfo.environment
        guard let pin = config["FA_TMP_CERT"], let password = config["FA_TMP_PASSWORD"] else {
            message = "No test server"; return
        }
        let status = await PHPhotoLibrary.requestAuthorization(for: .readWrite)
        guard status == .authorized else { message = "Permission \(status.rawValue)"; return }
        do {
            let api = ArchiveAPI(try Endpoint("127.0.0.1:8743", pin: pin))
            defer { api.close() }
            let _: ArchiveAccount = try await api.post("login", Login(user: "test", password: password))
            let page: Page = try await api.get("/api/phone")
            guard let item = page.items.first(where: { !$0.isLive && !$0.isVideo }) else {
                message = "No test JPEG"; return
            }
            let files = try await Exported.fetch(item, from: api)
            defer { files.clear() }
            guard let localID = try await files.save(video: false) else {
                message = "Missing local identifier"; return
            }
            let copy = try await Upload(api: api, cellular: false).transfer(localID) { _,_ in }
            message = copy ? "Original bytes changed" : "OK"
        } catch { message = (error as NSError).domain + " \( (error as NSError).code )" }
    }
}
#endif
