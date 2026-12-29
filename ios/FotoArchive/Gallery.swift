import SwiftUI

@MainActor
final class Gallery: ObservableObject {
    let api: ArchiveAPI
    let phone: Bool
    @Published private(set) var rows: [Asset] = []
    @Published private(set) var query = Query()
    @Published private(set) var files: Int?
    @Published private(set) var loading = false
    @Published private(set) var more = false
    @Published private(set) var needsContinuation = false
    @Published var error = ""
    @Published var nav: Navigation?
    @Published var selected: Asset?
    @Published var anchor: Int?
    @Published var points = [PlacePoint]()
    @Published var review: FaceDraft?
    @Published var picking: FaceDraft?
    var returnScope: Query?
    private var running: Task<Void, Never>?
    private var generation = UUID()
    private var seen = Set<Int>()
    private var offset = 0

    init(api: ArchiveAPI, phone: Bool = false) { self.api = api; self.phone = phone }
    func start() {
        if files == nil && !loading { apply(query) }
    }
    func navigate() async {
        guard !phone else { return }
        do { nav = try await api.get("/api/navigation") }
        catch { if !Task.isCancelled { self.error = error.localizedDescription } }
    }
    func apply(_ value: Query, keep: Asset? = nil) {
        running?.cancel()
        generation = UUID()
        let ticket = generation
        var normalized = value
        normalized.normalize()
        query = normalized; loading = true; error = ""; needsContinuation = false
        if keep == nil { points = [] }
        let first = keep.flatMap { item in rows.firstIndex { $0.id == item.id } } ?? 0
        if keep == nil {
            rows.removeAll(keepingCapacity: true)
            files = nil; offset = 0; more = false; seen = []; anchor = nil
        }
        // An expanded stack changes only its own page and what follows.
        // Reuse the prefix so opening one deep in a year doesn't reload every prior page.
        let start = keep == nil ? 0 : max(first - 8, 0)
        let prefix = Array(rows.prefix(start))
        running = Task {
            do {
                let page = try await request(start)
                guard ticket == generation, !Task.isCancelled else { return }
                seen = Set(prefix.map(\.id))
                rows = prefix + page.items.filter { seen.insert($0.id).inserted }
                updatePage(page)
                if let keep {
                    anchor = rows.first(where: { $0.stack_key == keep.stack_key })?.id ?? keep.id
                }
            } catch {
                if ticket == generation && !Task.isCancelled { self.error = error.localizedDescription }
            }
            if ticket == generation { loading = false }
        }
    }
    func next(limit: Int = 72) {
        guard !loading, more else { return }
        let ticket = generation
        error = ""; loading = true; needsContinuation = false
        running = Task {
            do {
                let page = try await request(offset, limit: limit)
                guard ticket == generation, !Task.isCancelled else { return }
                let additional = page.items.filter { seen.insert($0.id).inserted }
                rows.append(contentsOf: additional)
                updatePage(page)
            } catch {
                if ticket == generation && !Task.isCancelled { self.error = error.localizedDescription }
            }
            if ticket == generation { loading = false }
        }
    }
    func wait() async { await running?.value }
    private func updatePage(_ page: Page) {
        // "more" is for unfinished ranked searches. Ordinary archive results
        // are already materialized and use the number of cards (not files).
        offset = page.offset + page.items.count
        files = page.files
        if let values = page.points { points = values }
        more = page.more || offset < page.total
        needsContinuation = page.items.isEmpty && more
    }
    private func request(_ start: Int, limit: Int = 72) async throws -> Page {
        let size = max(1,min(160,limit))
        if phone { return try await api.get("/api/phone?offset=\(start)&limit=\(size)") }
        var body = query
        body.offset = start; body.limit = size
        return try await api.post("page", body)
    }
    func toggleStack(_ item: Asset) {
        guard let key = item.stack_key, !loading else { return }
        var fresh = query
        if fresh.expanded.contains(key) { fresh.expanded.removeAll { $0 == key } }
        else { fresh.expanded.append(key) }
        let first = rows.first { $0.stack_key == key } ?? item
        apply(fresh, keep: first)
    }
    func similar(_ item: Asset) {
        selected = nil
        var fresh = query
        fresh.clearSearch()
        fresh.similar = item.id
        fresh.sort = "relevance"
        apply(fresh)
    }
}

struct RemotePhoto: View {
    let api: ArchiveAPI
    let path: String
    var fit = false
    @State private var image: UIImage?
    @State private var failed = false
    @State private var retry = 0
    var body: some View {
        ZStack {
            if let image {
                Image(uiImage: image).resizable().aspectRatio(contentMode: fit ? .fit : .fill)
            } else if failed {
                Button { retry += 1 } label: { Image(systemName: "arrow.clockwise").padding(12) }
                    .accessibilityLabel("Повторить загрузку")
            } else if fit { ProgressView() }
        }
        .task(id: path + "#" + String(retry)) {
            image = nil; failed = false
            do {
                let photo = try await api.image(path)
                if !Task.isCancelled { image = photo }
            } catch { if !Task.isCancelled { failed = true } }
        }
    }
}

struct GridPage: View {
    @ObservedObject var gallery: Gallery
    let mosaic: Bool
    let choosing: Bool
    @Binding var marked: Set<Int>
    var body: some View {
        PinchGrid(gallery: gallery, mosaic: mosaic, choosing: choosing, marked: $marked)
            .overlay {
                if gallery.rows.isEmpty && gallery.loading { ProgressView() }
                else if gallery.rows.isEmpty && gallery.error.isEmpty && !gallery.needsContinuation {
                    ContentUnavailableView(gallery.phone ? "Пока нет снимков" : "Ничего не найдено",
                        systemImage: gallery.phone ? "iphone.and.arrow.forward" : "photo.on.rectangle",
                        description: Text(gallery.phone ? "Выберите оригиналы в разделе «Передача»." : "Измените запрос или фильтры."))
                }
            }
            .onAppear { gallery.start() }
            .fullScreenCover(item: $gallery.selected) { item in Viewer(gallery: gallery, item: item) }
    }
}
