#if FA_FIXTURE && DEBUG && targetEnvironment(simulator)
import Photos
import SwiftUI

/// Only built by test.sh for the simulator. Only two newly created JPEGs
/// are read. A user device can never enter this code path.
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
            guard let asset = PHAsset.fetchAssets(withLocalIdentifiers:[localID],options:nil).firstObject,
                  let entry = try await AuditItem.inspect(asset,cloud:false).entry else {
                message = "Cannot read original"; return
            }
            let reply: AuditReply = try await api.post("phone/check",["items":[entry]])
            guard reply.results == [.inbox] else { message = "Cannot confirm original"; return }
            let copy = try await Upload(api: api, cellular: false).transfer(localID) { _,_ in }
            guard !copy else { message = "Original bytes changed"; return }
            let size = CGSize(width: 83, height: 65)
            let jpeg = UIGraphicsImageRenderer(size: size).jpegData(withCompressionQuality: 0.94) { context in
                UIColor.orange.setFill()
                context.fill(CGRect(origin: .zero, size: size))
            }
            let path = files.directory.appendingPathComponent("audit.jpg")
            try jpeg.write(to: path)
            let fresh = Exported(directory: files.directory, files: [path])
            guard let other = try await fresh.save(video:false),
                  let photo = PHAsset.fetchAssets(withLocalIdentifiers:[other],options:nil).firstObject,
                  let newEntry = try await AuditItem.inspect(photo, cloud:false).entry else {
                message = "Cannot read new asset"; return
            }
            let before: AuditReply = try await api.post("phone/check",["items":[newEntry]])
            guard before.results == [.missing] else { message = "Missing asset matched"; return }
            let stored = try await Upload(api:api,cellular:false).transfer(other) { _,_ in }
            guard stored, let reread = try await AuditItem.inspect(photo,cloud:false).entry else {
                message = "Cannot send new asset"; return
            }
            let after: AuditReply = try await api.post("phone/check",["items":[reread]])
            message = after.results == [.inbox] ? "OK" : "Unconfirmed upload"
        } catch { message = (error as NSError).domain + " \( (error as NSError).code )" }
    }
}
#endif
