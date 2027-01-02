import Photos
import SwiftUI
import CryptoKit

/// PhotoKit sends chunks in order. Never buffer a complete movie to compare it.
private final class ResourceHasher: @unchecked Sendable {
    private var hash = SHA256()
    private var length = 0
    private var request: PHAssetResourceDataRequestID?
    private var cancelled = false
    private let lock = NSLock()
    private func register(_ id: PHAssetResourceDataRequestID) {
        lock.lock(); request = id; let stop = cancelled; lock.unlock()
        if stop { PHAssetResourceManager.default().cancelDataRequest(id) }
    }
    private func cancel() {
        lock.lock(); cancelled = true; let id = request; lock.unlock()
        if let id { PHAssetResourceManager.default().cancelDataRequest(id) }
    }
    func read(_ resource: PHAssetResource, role: String, cloud: Bool) async throws -> Fingerprint {
        try await withTaskCancellationHandler(operation: {
            try Task.checkCancellation()
            return try await withCheckedThrowingContinuation { token in
                let options = PHAssetResourceRequestOptions()
                options.isNetworkAccessAllowed = cloud
                let id = PHAssetResourceManager.default().requestData(for:resource,options:options) { [self] data in
                    lock.lock(); defer { lock.unlock() }
                    guard !cancelled else { return }
                    hash.update(data:data)
                    length += data.count
                } completionHandler: { [self] error in
                    lock.lock(); defer { lock.unlock() }
                    if cancelled { token.resume(throwing:CancellationError()) }
                    else if let error { token.resume(throwing:error) }
                    else if length == 0 || length > 128 * 1024 * 1024 * 1024 {
                        token.resume(throwing:ArchiveError.message("Неподдерживаемый размер оригинала"))
                    } else { token.resume(returning:Fingerprint(role:role,sha256:hash.finalize().hex,size:length)) }
                }
                register(id)
            }
        }, onCancel: { self.cancel() })
    }
}

struct Fingerprint: Encodable {
    let role, sha256: String
    let size: Int
}
struct AuditEntry: Encodable {
    let files: [Fingerprint]
}
enum Presence: String, Decodable { case archive, inbox, missing, unavailable }
struct AuditReply: Decodable { let results: [Presence] }
struct AuditItem: Identifiable {
    let id: String
    let name: String
    let video: Bool
    let live: Bool
    let hidden: Bool
    let extra: Bool
    var reason = ""
    var entry: AuditEntry?

    static func inspect(_ asset: PHAsset, cloud: Bool) async throws -> AuditItem {
        let resources = PHAssetResource.assetResources(for:asset)
        var row = AuditItem(id:asset.localIdentifier,name:resources.first?.originalFilename ?? "Оригинал",
                            video:asset.mediaType == .video, live:asset.mediaSubtypes.contains(.photoLive),
                            hidden:asset.isHidden, extra:resources.contains {
                                $0.type != .photo && $0.type != .video && $0.type != .pairedVideo
                            })
        do {
            var files = [Fingerprint]()
            for (role,resource) in try Upload.originals(asset) {
                try Task.checkCancellation()
                files.append(try await ResourceHasher().read(resource,role:role,cloud:cloud))
            }
            row.entry = AuditEntry(files:files)
        } catch {
            try Task.checkCancellation()
            row.reason = cloud ? "Не удалось прочитать оригинал или одну из его частей." : "Оригинал недоступен. Возможно, потребуется загрузка из iCloud."
        }
        return row
    }
}

private enum MediaSnapshot {
    static func assets() async throws -> PHFetchResult<PHAsset> {
        try Task.checkCancellation()
        let access = PHPhotoLibrary.authorizationStatus(for:.readWrite)
        guard access == .authorized || access == .limited else { throw ArchiveError.message("Нет доступа к «Фото».") }
        let options = PHFetchOptions()
        options.includeAllBurstAssets = true
        options.includeHiddenAssets = true
        options.includeAssetSourceTypes = [.typeUserLibrary,.typeCloudShared,.typeiTunesSynced]
        options.predicate = NSPredicate(format:"mediaType == %d OR mediaType == %d",PHAssetMediaType.image.rawValue,PHAssetMediaType.video.rawValue)
        options.sortDescriptors = [NSSortDescriptor(key:"creationDate",ascending:false)]
        return PHAsset.fetchAssets(with:options)
    }
    static func same(_ items: PHFetchResult<PHAsset>) async throws -> Bool {
        let latest = try await assets()
        guard latest.count == items.count else { return false }
        for index in 0..<items.count {
            try Task.checkCancellation()
            let a = items.object(at:index), b = latest.object(at:index)
            if a.localIdentifier != b.localIdentifier || a.modificationDate != b.modificationDate { return false }
        }
        return true
    }
}

@MainActor
final class LibraryAudit: ObservableObject {
    @Published private(set) var running = false
    @Published private(set) var finished = false
    @Published private(set) var limited = false
    @Published private(set) var total = 0
    @Published private(set) var done = 0
    @Published private(set) var inArchive = 0
    @Published private(set) var inInbox = 0
    @Published private(set) var missing: [AuditItem] = []
    @Published private(set) var issues: [AuditItem] = []
    @Published private(set) var extras: [AuditItem] = []
    @Published private(set) var sent = 0
    @Published private(set) var message = ""
    @Published private(set) var date: Date?
    @Published private(set) var phase = ""
    private let api: ArchiveAPI
    private var worker: Task<Void,Never>?
    private var generation = UUID()
    private var snapshot: PHFetchResult<PHAsset>?
    private var uploadedIDs = Set<String>()
    private var remaining = Set<String>()
    var canResume: Bool { snapshot != nil && !finished && !running }
    var pending: [AuditItem] { missing.filter { !uploadedIDs.contains($0.id) } }
    var confirmed: Bool {
        finished && !limited && total > 0 && done == total && inInbox + inArchive == total && extras.isEmpty
    }
    init(api: ArchiveAPI) { self.api = api }
    func uploaded(_ id: String) {
        if remaining.remove(id) != nil { uploadedIDs.insert(id); sent += 1 }
    }
    func pause() {
        guard running else { return }
        generation = UUID()
        worker?.cancel(); worker = nil
        running = false; phase = "Проверка приостановлена"
    }
    func begin(resume: Bool, cloud: Bool, cellular: Bool) {
        guard !running else { return }
        if !resume || !canResume {
            total = 0; done = 0; inArchive = 0; inInbox = 0
            extras = []; sent = 0; missing = []; issues = []; snapshot = nil
            uploadedIDs = []; remaining = []; date = nil
            limited = PHPhotoLibrary.authorizationStatus(for:.readWrite) != .authorized
        }
        generation = UUID()
        let token = generation
        running = true; finished = false; message = ""; phase = "Читаю список снимков…"
        worker = Task {
            defer { if generation == token { running = false; worker = nil } }
            do {
                let items: PHFetchResult<PHAsset>
                if let snapshot { items = snapshot } else { items = try await MediaSnapshot.assets() }
                try Task.checkCancellation()
                self.snapshot = items; total = items.count
                while done < total {
                    var batch = [AuditItem]()
                    var bytes = 0
                    while done+batch.count < total && batch.count < 24 && bytes < 128*1024*1024 {
                        try Task.checkCancellation()
                        phase = "Читаю оригинал · \(done+batch.count+1) из \(total)"
                        let entry = try await AuditItem.inspect(items.object(at:done+batch.count),cloud:cloud)
                        try Task.checkCancellation()
                        bytes += entry.entry?.files.reduce(0) { $0+$1.size } ?? 0
                        batch.append(entry)
                    }
                    let entries = batch.compactMap(\.entry)
                    var states = [Presence]()
                    if !entries.isEmpty {
                        phase = "Сверяю с сервером · \(done+1)–\(done+batch.count)"
                        let reply: AuditReply = try await api.post("phone/check",["items":entries],cellular:cellular)
                        try Task.checkCancellation()
                        guard entries.count == reply.results.count else { throw URLError(.badServerResponse) }
                        states = reply.results
                    }
                    for row in batch { record(row,row.entry == nil ? .unavailable : states.removeFirst()) }
                }
                phase = "Проверяю изменения медиатеки…"
                let same = try await MediaSnapshot.same(items)
                try Task.checkCancellation()
                limited = limited || PHPhotoLibrary.authorizationStatus(for:.readWrite) != .authorized
                self.snapshot = nil
                date = Date()
                finished = same
                phase = same ? "Проверка завершена" : "Медиатека изменилась. Проверьте заново."
            } catch {
                if token == generation && !Task.isCancelled {
                    phase = "Проверка не завершена"
                    self.message = error.localizedDescription
                }
            }
        }
    }
    private func record(_ item: AuditItem, _ status: Presence) {
        var row = item
        row.entry = nil
        if row.extra { extras.append(row) }
        switch status {
        case .archive: inArchive += 1
        case .inbox: inInbox += 1
        case .missing: missing.append(row); remaining.insert(row.id)
        case .unavailable:
            if row.reason.isEmpty { row.reason = "Сервер не подтвердил содержимое оригинала." }
            issues.append(row)
        }
        done += 1
    }
}

struct AuditSection: View {
    @ObservedObject var audit: LibraryAudit
    @ObservedObject var queue: TransferQueue
    @State private var cloud = false
    @State private var selection: Set<String> = []
    @State private var confirm = false
    @Environment(\.openURL) private var openURL
    var body: some View {
        Section {
            if !audit.running {
                Button {
                    Task { await queue.startAudit(resume:false,cloud:cloud) }
                } label: { Label(audit.phase.isEmpty ? "Проверить медиатеку" : "Проверить заново",systemImage:"checkmark.shield") }
                    .disabled(queue.running)
                Toggle("Загружать недоступные оригиналы из iCloud",isOn:$cloud).font(.footnote)
                if audit.canResume {
                    Button("Продолжить проверку") { Task { await queue.startAudit(resume:true,cloud:cloud) } }
                        .disabled(queue.running)
                }
            } else {
                ProgressView(value:Double(audit.done),total:Double(max(1,audit.total)))
                Button("Приостановить проверку") { audit.pause() }
            }
            if !audit.phase.isEmpty {
                Text(audit.phase).font(.subheadline)
                if let date = audit.date {
                    Text(date.formatted(date:.abbreviated,time:.shortened)).font(.caption).foregroundStyle(.secondary)
                }
                if !audit.message.isEmpty { Text(audit.message).foregroundStyle(.orange) }
                LabeledContent("Проверено",value:"\(audit.done) из \(audit.total)")
                LabeledContent("Основной архив",value:String(audit.inArchive))
                LabeledContent("С iPhone",value:String(audit.inInbox))
                if audit.limited {
                    Text("Открыт доступ только к выбранным фото. Остальная медиатека не проверена.").foregroundStyle(.orange)
                    Button("Настройки доступа") {
                        if let url = URL(string:UIApplication.openSettingsURLString) { openURL(url) }
                    }
                }
                if !audit.issues.isEmpty {
                    NavigationLink("Не проверено · \(audit.issues.count)") {
                        List(audit.issues) { item in AuditRow(item:item) }.navigationTitle("Не проверено")
                    }.foregroundStyle(.orange)
                }
                if !audit.extras.isEmpty {
                    NavigationLink("Есть дополнительные версии · \(audit.extras.count)") {
                        List(audit.extras) { item in AuditRow(item:item) }.navigationTitle("Дополнительные версии")
                    }.foregroundStyle(.orange)
                    Text("Правки, альтернативные файлы и служебные данные не проверялись.").font(.footnote).foregroundStyle(.orange)
                }
                if audit.confirmed { Label("Все доступные оригиналы совпали",systemImage:"checkmark.circle.fill").foregroundStyle(Color.glacier) }
                if !audit.missing.isEmpty && !audit.running {
                    NavigationLink("Не найдено при сверке · \(audit.missing.count)") {
                        missingList
                    }
                    if audit.sent > 0 { Text("Передано после сверки · \(audit.sent). Проверьте заново.").font(.footnote) }
                    if audit.pending.count > 0 {
                        Button("Добавить все недостающие · \(audit.pending.count)") {
                            selection = Set(audit.pending.map(\.id)); confirm = true
                        }
                    }
                }
            }
        } header: { Text("Сверка с архивом") } footer: {
            Text("По запросу сравниваются оригиналы фото и видео, включая обе части Live Photo и доступные скрытые снимки. На сервер уходят только размеры и контрольные суммы. Правки и альбомы «Фото» не копируются. Сверка ничего не удаляет.")
        }
        .confirmationDialog("Передать \(selection.count) в «С iPhone»?",isPresented:$confirm,titleVisibility:.visible) {
            Button("Передать оригиналы") { add() }
            Button("Отмена",role:.cancel) {}
        } message: { Text("В выборку входят все доступные недостающие файлы, в том числе скрытые, если они доступны. После передачи запустите сверку заново.") }
    }
    private var missingList: some View {
        List(audit.pending,selection:$selection) { item in
            AuditRow(item:item).tag(item.id)
        }
        .environment(\.editMode,.constant(.active))
        .navigationTitle("Не найдено")
        .onAppear { selection = [] }
        .safeAreaInset(edge:.bottom) {
            Button("Добавить выбранные · \(selection.count)") { add() }
                .buttonStyle(.borderedProminent).disabled(selection.isEmpty)
                .foregroundStyle(Color.ink).padding()
        }
    }
    private func add() {
        queue.enqueue(audit.pending.map(\.id).filter { selection.contains($0) })
        selection = []
    }
}
struct AuditRow: View {
    let item: AuditItem
    var body: some View {
        VStack(alignment:.leading,spacing:4) {
            Label(item.name,systemImage:item.video ? "video" : item.live ? "livephoto":"photo").lineLimit(1)
            if item.hidden { Text("Скрытое").foregroundStyle(.orange) }
            if !item.reason.isEmpty { Text(item.reason).font(.caption).foregroundStyle(.secondary) }
        }
    }
}
