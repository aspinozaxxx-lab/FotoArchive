import AVFoundation
import UniformTypeIdentifiers
import SwiftUI
import AVKit

/// AVPlayer cannot rely on system cookies for a private URLSession. Feed it
/// bounded byte ranges through the same authenticated and pinned transport.
final class PlaybackLoader: NSObject, AVAssetResourceLoaderDelegate, @unchecked Sendable {
    let queue = DispatchQueue(label: "archive.playback")
    private let api: ArchiveAPI
    private let path: String
    private let type: UTType
    private var running: [ObjectIdentifier: Task<Void, Never>] = [:]

    init(api: ArchiveAPI, item: Asset) {
        self.api = api
        path = item.path(item.isLive ? "live" : "video")
        let ext = item.isLive ? "mp4" : (item.filename as NSString).pathExtension
        type = UTType(filenameExtension: ext) ?? .mpeg4Movie
    }
    func makeAsset(id: Int) -> AVURLAsset {
        let url = URL(string: "fotoarchive://media/\(id)")!
        let media = AVURLAsset(url: url)
        media.resourceLoader.setDelegate(self, queue: queue)
        return media
    }
    func resourceLoader(_ loader: AVAssetResourceLoader, shouldWaitForLoadingOfRequestedResource request: AVAssetResourceLoadingRequest) -> Bool {
        let key = ObjectIdentifier(request)
        running[key] = Task { [weak self] in
            guard let self else { return }
            defer { self.queue.async { self.running[key] = nil } }
            do {
                try await self.fill(request)
                if !Task.isCancelled && !request.isCancelled { request.finishLoading() }
            } catch {
                if !Task.isCancelled && !request.isCancelled { request.finishLoading(with: error) }
            }
        }
        return true
    }
    func resourceLoader(_ loader: AVAssetResourceLoader, didCancel request: AVAssetResourceLoadingRequest) {
        running.removeValue(forKey: ObjectIdentifier(request))?.cancel()
    }
    func stop() {
        queue.async {
            self.running.values.forEach { $0.cancel() }
            self.running.removeAll()
        }
    }
    private func fill(_ loading: AVAssetResourceLoadingRequest) async throws {
        let target = loading.dataRequest
        var position = max(target?.currentOffset ?? 0, target?.requestedOffset ?? 0)
        var end: Int64 = 2
        if let target {
            let (last, overflow) = target.requestedOffset.addingReportingOverflow(Int64(target.requestedLength))
            end = target.requestsAllDataToEndOfResource || overflow ? Int64.max : last
        }
        while position < end {
            try Task.checkCancellation()
            var req = try api.request(path)
            let upper = min(position + 1024 * 1024, end) - 1
            req.setValue("bytes=\(position)-\(upper)", forHTTPHeaderField: "Range")
            let (bytes, response) = try await api.data(req)
            try Task.checkCancellation()
            guard response.statusCode == 206,
                  let header = response.value(forHTTPHeaderField: "Content-Range"),
                  header.hasPrefix("bytes \(position)-"), let value = header.split(separator: "/").last,
                  let size = Int64(value), size > 0, !bytes.isEmpty else { throw URLError(.badServerResponse) }
            if let info = loading.contentInformationRequest {
                info.contentType = type.identifier
                info.contentLength = size
                info.isByteRangeAccessSupported = true
            }
            guard let target, !loading.isCancelled else { return }
            target.respond(with: bytes)
            position += Int64(bytes.count)
            end = min(end, size)
        }
    }
}

struct Playback: View {
    let api: ArchiveAPI
    let item: Asset
    @State private var loader: PlaybackLoader?
    @State private var player: AVQueuePlayer?
    @State private var loop: AVPlayerLooper?
    @State private var failure = false
    @State private var observation: NSKeyValueObservation?
    var body: some View {
        ZStack {
            if let player {
                if item.isLive { SilentPlayer(player: player).allowsHitTesting(false) }
                else { VideoPlayer(player: player) }
            } else { ProgressView() }
            if failure {
                ContentUnavailableView("Видео не открылось", systemImage: "play.slash",
                                       description: Text("Проверьте сеть или откройте оригинал через меню «Поделиться»."))
                .background(.black)
            }
        }.onAppear(perform: start).onDisappear(perform: stop)
    }
    private func start() {
        guard player == nil else { return }
        let source = PlaybackLoader(api: api, item: item)
        let asset = source.makeAsset(id: item.id)
        let next = AVPlayerItem(asset: asset)
        next.preferredForwardBufferDuration = 8
        let p = AVQueuePlayer()
        if item.isLive {
            p.isMuted = true
            loop = AVPlayerLooper(player: p, templateItem: next)
        } else {
            p.insert(next, after: nil)
        }
        failure = false
        observation = p.observe(\.currentItem?.status, options: [.initial, .new]) { player, _ in
            if player.currentItem?.status == .failed {
                DispatchQueue.main.async { failure = true }
            }
        }
        player = p; loader = source
        p.play()
    }
    private func stop() {
        observation?.invalidate(); observation = nil
        player?.pause(); loop?.disableLooping(); player?.removeAllItems()
        loader?.stop(); loader = nil; player = nil; loop = nil
    }
}

private struct SilentPlayer: UIViewRepresentable {
    let player: AVPlayer
    final class Surface: UIView {
        override class var layerClass: AnyClass { AVPlayerLayer.self }
    }
    func makeUIView(context: Context) -> Surface { Surface() }
    func updateUIView(_ uiView: Surface, context: Context) {
        (uiView.layer as? AVPlayerLayer)?.player = player
    }
}
