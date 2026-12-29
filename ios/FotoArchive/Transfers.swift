import SwiftUI
import PhotosUI
import Photos
import Network
import CryptoKit

@MainActor
final class TransferQueue: ObservableObject {
    @Published private(set) var pending = [String]()
    @Published private(set) var automatic = false
    @Published private(set) var wifiOnly = true
    @Published private(set) var phase = ""
    @Published private(set) var fraction = 0.0
    @Published private(set) var running = false
    @Published private(set) var completed = 0
    @Published private(set) var skipped = 0
    @Published private(set) var revision = 0
    @Published var warning = ""
    let audit: LibraryAudit
    private let api: ArchiveAPI
    private let key: String
    private var worker: Task<Void, Never>?
    private var scan: Task<Void, Never>?
    private var generation = UUID()
    private var hasWifi = false
    private let monitor = NWPathMonitor()
    var pendingCount: Int { pending.count }
    private var defaults: UserDefaults { .standard }

    init(api: ArchiveAPI) {
        self.api = api
        self.audit = LibraryAudit(api:api)
        let config = api.endpoint
        let account = UserDefaults.standard.string(forKey: "FAAccount") ?? ""
        key = SHA256.hash(data: Data((config.origin.absoluteString + "|" + config.pin + "|" + account).utf8)).hex
        pending = defaults.stringArray(forKey: key + ".queue") ?? []
        automatic = defaults.object(forKey: key + ".since") != nil
        wifiOnly = !defaults.bool(forKey: key + ".cellular")
        monitor.pathUpdateHandler = { [weak self] path in
            let wifi = path.status == .satisfied && (path.usesInterfaceType(.wifi) || path.usesInterfaceType(.wiredEthernet))
            Task { @MainActor in
                guard let self else { return }
                self.hasWifi = wifi
                if !wifi && self.wifiOnly && self.running {
                    self.pause()
                    self.phase = "Ожидание Wi-Fi"
                } else if wifi && self.phase == "Ожидание Wi-Fi" { self.resume() }
                if !wifi && self.wifiOnly && self.audit.running { self.audit.pause() }
            }
        }
        monitor.start(queue: DispatchQueue(label: "archive.wifi"))
    }
    deinit { monitor.cancel(); worker?.cancel(); scan?.cancel() }

    func access() async -> Bool {
        let auth = await PHPhotoLibrary.requestAuthorization(for: .readWrite)
        guard auth == .authorized || auth == .limited else {
            warning = "Разрешите доступ к выбранным снимкам в настройках iPhone → Фото → FotoArchive."
            return false
        }
        return true
    }
    func setWifi(_ value: Bool) {
        wifiOnly = value
        defaults.set(!value, forKey: key + ".cellular")
        if running || phase == "Ожидание Wi-Fi" { pause(); resume() }
        audit.pause()
    }
    func startAudit(resume: Bool, cloud: Bool) async {
        guard await access() else { return }
        guard !wifiOnly || hasWifi else { warning = "Подключите iPhone к Wi-Fi для сверки."; return }
        warning = ""
        audit.begin(resume:resume,cloud:cloud,cellular:!wifiOnly)
    }
    func setAuto(_ value: Bool) async {
        if value {
            guard await access() else { return }
            defaults.set(Date(), forKey: key + ".since")
        } else {
            scan?.cancel()
            defaults.removeObject(forKey: key + ".since")
        }
        automatic = value
    }
    func checkNew() {
        guard automatic, let since = defaults.object(forKey: key + ".since") as? Date else { return }
        let end = Date()
        scan?.cancel()
        scan = Task {
            let ids = await Self.recent(since: since, through: end)
            guard !Task.isCancelled, automatic, let ids else { return }
            enqueue(ids, start: phase != "Приостановлено")
            defaults.set(end, forKey: key + ".since")
        }
    }
    private nonisolated static func recent(since: Date, through end: Date) async -> [String]? {
        let access = PHPhotoLibrary.authorizationStatus(for: .readWrite)
        guard access == .authorized || access == .limited else { return nil }
        let options = PHFetchOptions()
        options.predicate = NSPredicate(format: "creationDate > %@ AND creationDate <= %@ AND (mediaType == %d OR mediaType == %d)",
                                        since as NSDate, end as NSDate, PHAssetMediaType.image.rawValue, PHAssetMediaType.video.rawValue)
        let result = PHAsset.fetchAssets(with: options)
        var ids = [String]()
        result.enumerateObjects { asset, _, _ in ids.append(asset.localIdentifier) }
        return ids
    }
    private func persist() { defaults.set(pending, forKey: key + ".queue") }
    func enqueue(_ ids: [String], start: Bool = true) {
        guard !ids.isEmpty else { return }
        var previous = Set(pending)
        pending += ids.filter { previous.insert($0).inserted }
        persist()
        if start { resume() }
    }
    func pause() {
        audit.pause()
        generation = UUID()
        worker?.cancel(); worker = nil
        scan?.cancel()
        running = false
        if !pending.isEmpty { phase = "Приостановлено" }
    }
    func clear() {
        pause()
        pending = []; persist()
        fraction = 0; phase = ""; warning = ""
    }
    func skipFirst() {
        guard !running, !pending.isEmpty else { return }
        pending.removeFirst(); persist(); warning = ""; phase = ""
        if !pending.isEmpty { resume() }
    }
    func resume() {
        guard !pending.isEmpty, !running else { return }
        warning = ""
        guard !wifiOnly || hasWifi else { phase = "Ожидание Wi-Fi"; return }
        generation = UUID()
        let token = generation
        running = true
        worker = Task {
            while let id = pending.first, !Task.isCancelled {
                fraction = 0
                phase = "Подготовка оригинала"
                do {
                    let uploader = Upload(api: api, cellular: !wifiOnly)
                    let created = try await uploader.transfer(id) { [weak self] name, amount in
                        Task { @MainActor in
                            guard let self, self.generation == token && self.pending.first == id else { return }
                            self.fraction = amount; self.phase = name
                        }
                    }
                    guard !Task.isCancelled && generation == token else { return }
                    if created { completed += 1 } else { skipped += 1 }
                    pending.removeFirst(); persist(); revision += 1
                    audit.uploaded(id)
                } catch {
                    guard !Task.isCancelled && generation == token else { return }
                    phase = "Приостановлено"; warning = error.localizedDescription
                    break
                }
            }
            if generation == token {
                running = false; worker = nil
                if pending.isEmpty { phase = "Передача завершена"; fraction = 1 }
            }
        }
    }
}

struct TransferView: View {
    @ObservedObject var queue: TransferQueue
    let openInbox: () -> Void
    @State private var choosing = false
    @State private var picks: [PhotosPickerItem] = []
    @State private var clear = false
    @State private var autoConfirm = false
    @Environment(\.openURL) private var openURL

    var body: some View {
        NavigationStack {
            List {
                Section {
                    Button {
                        Task { if await queue.access() { choosing = true } }
                    } label: {
                        Label("Выбрать фото и видео", systemImage: "photo.badge.plus")
                            .font(.headline).frame(maxWidth: .infinity).padding(.vertical, 12)
                    }.listRowBackground(Color.glacier.opacity(0.16))
                } footer: {
                    Text("В архив передаются оригиналы. Снимки остаются на iPhone.")
                }
                AuditSection(audit:queue.audit,queue:queue)
                if !queue.phase.isEmpty || queue.pendingCount > 0 || !queue.warning.isEmpty {
                    Section {
                        if !queue.phase.isEmpty { Text(queue.phase).font(.subheadline) }
                        if queue.running { ProgressView(value: queue.fraction) }
                        LabeledContent("Осталось", value: String(queue.pendingCount))
                        if queue.completed > 0 { LabeledContent("Загружено", value: String(queue.completed)) }
                        if queue.skipped > 0 { LabeledContent("Уже в архиве", value: String(queue.skipped)) }
                        if !queue.warning.isEmpty {
                            Text(queue.warning).foregroundStyle(.orange).font(.footnote)
                            Button("Настройки iPhone") {
                                if let settings = URL(string: UIApplication.openSettingsURLString) { openURL(settings) }
                            }
                        }
                        if queue.pendingCount > 0 {
                            if queue.running { Button("Приостановить") { queue.pause() } }
                            else {
                                Button("Продолжить") { queue.resume() }
                                if !queue.warning.isEmpty { Button("Пропустить этот файл") { queue.skipFirst() } }
                                Button("Очистить очередь", role: .destructive) { clear = true }
                            }
                        }
                        if queue.completed + queue.skipped > 0 { Button("Открыть «С iPhone»", action: openInbox) }
                    } header: { Text("Передача") }
                }
                Section {
                    Toggle("Только по Wi-Fi", isOn: Binding(get: { queue.wifiOnly }, set: queue.setWifi))
                    Toggle("Новые снимки автоматически", isOn: Binding(get: { queue.automatic }, set: { value in
                        if value { autoConfirm = true }
                        else { Task { await queue.setAuto(false) } }
                    }))
                    if queue.automatic { Button("Проверить новые снимки") { queue.checkNew() } }
                } footer: {
                    Text("После включения приложение проверяет новые фото и видео при возврате в FotoArchive. Для длительной передачи оставьте приложение открытым.")
                }
            }
            .scrollContentBackground(.hidden).background { Aurora() }
            .navigationTitle("Передача")
            .photosPicker(isPresented: $choosing, selection: $picks, maxSelectionCount: 250,
                          selectionBehavior: .ordered, matching: .any(of: [.images,.videos]),
                          preferredItemEncoding: .current, photoLibrary: .shared())
            .onChange(of: picks) { _, items in
                guard !items.isEmpty else { return }
                picks = []
                let ids = items.compactMap(\.itemIdentifier)
                queue.enqueue(ids)
                if ids.count != items.count {
                    queue.warning = "Для части снимков нет доступа к оригиналу. Измените выбор в настройках «Фото»."
                }
            }
            .confirmationDialog("Убрать все задания с этого iPhone?", isPresented: $clear) {
                Button("Очистить очередь", role: .destructive) { queue.clear() }
            } message: { Text("Файлы на iPhone и полученные оригиналы на сервере сохранятся.") }
            .confirmationDialog("Передавать новые снимки?", isPresented: $autoConfirm) {
                Button("Включить") { Task { await queue.setAuto(true) } }
                Button("Отмена", role: .cancel) {}
            } message: {
                Text("На выбранный сервер будут копироваться доступные приложению фото и видео, снятые после включения этой функции.")
            }
        }
    }
}
