import Foundation
import Photos
import CryptoKit

struct Part: Codable {
    let filename, role, sha256: String
    let size: Int
}
struct Manifest: Encodable {
    let files: [Part]
    var captured_at: String?
}
struct Receipt: Decodable {
    let upload_id: String
    let complete: Bool
    let offsets: [String: Int]
    let chunk_size: Int
}
struct NextOffset: Decodable { let offset: Int }
struct Finish: Encodable { let upload_id: String }
struct UploadConfirmation: Decodable { let complete: Bool; let id: Int }
struct Material {
    let part: Part
    let file: URL
    static func scan(file: URL, name: String, role: String) throws -> Material {
        let handle = try FileHandle(forReadingFrom: file)
        defer { try? handle.close() }
        var hash = SHA256()
        var size = 0
        while let block = try handle.read(upToCount: 1024 * 1024), !block.isEmpty {
            try Task.checkCancellation()
            hash.update(data: block)
            size += block.count
        }
        guard size > 0 else { throw ArchiveError.message("Оригинал пуст.") }
        return Material(part: Part(filename: name, role: role, sha256: hash.finalize().hex, size: size), file: file)
    }
}

struct Upload {
    let api: ArchiveAPI
    let cellular: Bool
    typealias Progress = @Sendable (String, Double) -> Void

    static func originals(_ asset: PHAsset) throws -> [(String,PHAssetResource)] {
        let resources = PHAssetResource.assetResources(for: asset)
        let mainType: PHAssetResourceType = asset.mediaType == .video ? .video : .photo
        guard let main = resources.first(where: { $0.type == mainType }) else {
            throw ArchiveError.message("Не удалось получить оригинал.")
        }
        var resourcesToCopy: [(String, PHAssetResource)] = [("main", main)]
        if asset.mediaSubtypes.contains(.photoLive) || resources.contains(where: { $0.type == .pairedVideo }) {
            guard let motion = resources.first(where: { $0.type == .pairedVideo }) else {
                throw ArchiveError.message("Не удалось получить видео для Live Photo.")
            }
            resourcesToCopy.append(("motion", motion))
        }
        return resourcesToCopy
    }

    func transfer(_ localID: String, progress: @escaping Progress) async throws -> Bool {
        let options = PHFetchOptions()
        options.includeHiddenAssets = true
        options.includeAllBurstAssets = true
        guard let asset = PHAsset.fetchAssets(withLocalIdentifiers: [localID], options: options).firstObject else {
            throw ArchiveError.message("Нет доступа к оригиналу. Проверьте выбор снимков в настройках «Фото».")
        }
        let resourcesToCopy = try Self.originals(asset)
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent("FA-upload-" + UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: folder) }
        var list = [Material]()
        for (role, resource) in resourcesToCopy {
            try Task.checkCancellation()
            progress("Подготовка · " + resource.originalFilename, 0)
            let file = folder.appendingPathComponent(role)
            let options = PHAssetResourceRequestOptions()
            options.isNetworkAccessAllowed = true
            try await withCheckedThrowingContinuation { (token: CheckedContinuation<Void, Error>) in
                PHAssetResourceManager.default().writeData(for: resource, toFile: file, options: options) { failure in
                    if let failure { token.resume(throwing: failure) }
                    else { token.resume() }
                }
            }
            try Task.checkCancellation()
            let material = try Material.scan(file: file, name: resource.originalFilename, role: role)
            list.append(material)
        }
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.dateFormat = "yyyy-MM-dd'T'HH:mm:ss"
        return try await push(list, captured: asset.creationDate.map { formatter.string(from: $0) }, progress: progress)
    }

    /// Returns true for a fresh import and false for a previously completed pair.
    func push(_ files: [Material], captured: String?, progress: @escaping Progress) async throws -> Bool {
        let metadata = Manifest(files: files.map(\.part), captured_at: captured)
        let total = files.reduce(0) { $0 + $1.part.size }
        guard total > 0 else { throw ArchiveError.message("Нет файлов для отправки.") }
        var lastFailure: Error = URLError(.badServerResponse)
        for attempt in 0..<4 {
            try Task.checkCancellation()
            if attempt > 0 { try await Task.sleep(for: .seconds(attempt)) }
            do {
                let state: Receipt = try await api.post("phone/begin", metadata, cellular: cellular)
                guard state.upload_id.count == 64, state.upload_id.allSatisfy(\.isHexDigit),
                      (1...4*1024*1024).contains(state.chunk_size) else { throw URLError(.badServerResponse) }
                if state.complete { return false }
                var sent = 0
                for file in files {
                    let part = file.part
                    guard var offset = state.offsets[part.role], (0...part.size).contains(offset) else {
                        throw URLError(.badServerResponse)
                    }
                    let h = try FileHandle(forReadingFrom: file.file)
                    defer { try? h.close() }
                    try h.seek(toOffset: UInt64(offset))
                    while offset < part.size {
                        try Task.checkCancellation()
                        let chunk = min(state.chunk_size, part.size - offset)
                        guard let bytes = try h.read(upToCount: chunk), !bytes.isEmpty else { throw URLError(.cannotOpenFile) }
                        let path = "/api/phone/chunk/\(state.upload_id)/\(part.role)?offset=\(offset)"
                        let reply = try await api.send(bytes, path: path, cellular: cellular)
                        let next = try JSONDecoder().decode(NextOffset.self, from: reply)
                        guard next.offset == offset + bytes.count else { throw URLError(.badServerResponse) }
                        offset = next.offset
                        progress(part.filename, Double(sent + offset) / Double(total))
                    }
                    sent += part.size
                }
                progress("Проверка оригинала", 1)
                let result: UploadConfirmation = try await api.post("phone/finish", Finish(upload_id: state.upload_id), cellular: cellular)
                guard result.complete else { throw URLError(.badServerResponse) }
                return true
            } catch ArchiveError.status(let status) where [409, 429, 502, 503, 504].contains(status) {
                lastFailure = ArchiveError.status(status)
            } catch let error as URLError where [.networkConnectionLost,.timedOut,.notConnectedToInternet].contains(error.code) {
                lastFailure = error
            }
        }
        throw lastFailure
    }
}
