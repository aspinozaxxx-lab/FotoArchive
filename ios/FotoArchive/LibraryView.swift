import SwiftUI

struct LibraryView: View {
    @EnvironmentObject private var account: Account
    @Environment(\.scenePhase) private var phase
    @StateObject private var gallery: Gallery
    @StateObject private var phone: Gallery
    @StateObject private var queue: TransferQueue
    @State private var tab = 0
    @State private var confirm = false
    init(api: ArchiveAPI) {
        _gallery = StateObject(wrappedValue: Gallery(api: api))
        _phone = StateObject(wrappedValue: Gallery(api: api, phone: true))
        _queue = StateObject(wrappedValue: TransferQueue(api: api))
    }
    var body: some View {
        TabView(selection: $tab) {
            CatalogPane(gallery: gallery, confirm: $confirm)
                .tabItem { Label("Архив", systemImage: "photo.on.rectangle.angled") }.tag(0)
            CatalogPane(gallery: phone, confirm: $confirm)
                .tabItem { Label("С iPhone", systemImage: "iphone") }.tag(1)
            TransferView(queue: queue) { tab = 1 }
                .tabItem { Label("Передача", systemImage: "arrow.up.circle") }.tag(2)
                .badge(queue.pendingCount)
        }
        .onChange(of: queue.revision) { _, _ in
            if tab == 1 && phone.selected == nil { phone.apply(Query()) }
        }
        .onChange(of: tab) { _, value in
            if value == 1 { phone.apply(Query()) }
        }
        .onChange(of: phase) { _, phase in if phase == .active { queue.checkNew() } }
        .onAppear { queue.checkNew() }
        .onDisappear { queue.pause() }
        .confirmationDialog("Завершить сеанс?", isPresented: $confirm) {
            Button("Выйти", role: .destructive) { queue.pause(); account.disconnect() }
            Button("Отмена", role: .cancel) {}
        }
    }
}

struct CatalogPane: View {
    @ObservedObject var gallery: Gallery
    @Binding var confirm: Bool
    @State private var search = ""
    @State private var filters = false
    @State private var processing = false
    @State private var map = false
    @State private var choosing = false
    @State private var collecting = false
    @State private var marked: Set<Int> = []
    @State private var export: NamedItem?
    @AppStorage("catalogMode") private var mode = 0
    @AppStorage("mosaic") private var mosaic = false
    @FocusState private var editing: Bool
    private var order: Binding<Query> {
        Binding(get:{ gallery.query },set:{ value in
            var next = value; next.expanded = []
            gallery.apply(next)
        })
    }
    private var compact: Bool { mode == 1 && !gallery.phone && gallery.picking == nil }
    private func submit() {
        var next = gallery.query
        next.search(search)
        if !next.q.isEmpty { next.sort = "relevance" }
        gallery.apply(next)
        editing = false
    }
    private func reset() { search = ""; map = false; gallery.apply(Query()); editing = false }
    var body: some View {
        VStack(spacing:5) {
            header
            if !gallery.phone {
                if !compact { searchBar }
                if !compact || gallery.query.ranked || gallery.query.filtersOn { tags }
            }
            if choosing {
                HStack {
                    Text("Выбрано · \(marked.count) / 500").font(.caption.monospacedDigit())
                    Spacer()
                    Button("В подборку") { collecting = true }.disabled(marked.isEmpty)
                    Button("Готово") { choosing = false; marked = [] }
                }.padding(.horizontal,12)
            }
            GeometryReader { geo in
                VStack(spacing:0) {
                    if map { PlaceMap(gallery:gallery,shown:$map,filters:$filters,available:geo.size.height*0.76) }
                    GridPage(gallery: gallery, mosaic:mosaic, choosing:choosing, marked:$marked)
                }
            }
        }
        .background { Aurora() }
        .task { if gallery.nav == nil { await gallery.navigate() } }
        .onChange(of:gallery.query) { previous,next in
            search = next.q
            if previous.expanded == next.expanded { marked = [] }
        }
        .sheet(isPresented:$filters) {
            FilterView(gallery:gallery,query:gallery.query) { value in
                search = value.q
                gallery.apply(value)
            }
        }
        .sheet(item:$gallery.review) { draft in FaceReview(gallery:gallery,draft:draft) }
        .sheet(isPresented:$collecting) {
            CollectView(gallery:gallery,items:gallery.rows.filter { marked.contains($0.id) }) {
                choosing = false; marked = []
            }
        }
        .sheet(item:$export) { album in AlbumExport(api:gallery.api,album:album) }
        .sheet(isPresented:$processing) { ProcessingView(api:gallery.api) }
        .onChange(of:gallery.selected) { old,new in
            if !gallery.phone && mode == 2 && old != nil && new == nil { mode = 0 }
        }
    }
    private var header: some View {
        HStack(spacing:12) {
            if gallery.phone { Text("С iPhone").font(.title3.bold()) }
            else {
                Menu {
                    Button("Библиотека",systemImage:"books.vertical") { mode = 0 }
                    Button("Световой стол",systemImage:"rectangle.grid.3x2") { mode = 1 }
                    Button("Отбор",systemImage:"rectangle.stack.badge.checkmark") {
                        if let first = gallery.rows.first(where:{ $0.id == gallery.anchor }) ?? gallery.rows.first {
                            mode = 2; gallery.selected = first
                        }
                    }.disabled(gallery.rows.isEmpty)
                } label: {
                    HStack(spacing:4) {
                        Text(compact ? "Световой стол" : mode == 2 ? "Отбор" : "Библиотека")
                            .font(.headline).foregroundStyle(.white).lineLimit(1).minimumScaleFactor(0.75)
                        Image(systemName:"chevron.down").font(.caption2.weight(.bold))
                    }
                }
            }
            if let count = gallery.files {
                Text(count.formatted() + (gallery.query.ranked && gallery.more ? "+" : ""))
                    .font(.caption.monospacedDigit()).foregroundStyle(Color.glacier)
            }
            Spacer(minLength:0)
            if !gallery.phone {
                Menu { SortOrder(query:order).pickerStyle(.inline) } label: {
                    Image(systemName:gallery.query.sort == "relevance" ? "sparkles" : "arrow.up.arrow.down")
                        .frame(minWidth:32,minHeight:38)
                }.accessibilityLabel("Сортировка")
                Button { if map { closeMap() } else { map = true } } label: {
                    Image(systemName:map ? "map.fill":"map").frame(minWidth:30,minHeight:38)
                }.accessibilityLabel("Места")
            }
            Menu {
                if !gallery.phone {
                    Button(choosing ? "Снять выделение" : "Выбрать снимки", systemImage:"checkmark.circle") {
                        marked = []; choosing.toggle()
                    }
                    Button("Фильтры",systemImage:"slider.horizontal.3") { filters = true }
                    if !gallery.query.ranked {
                        Toggle("Стопки",isOn:order.stacks)
                    }
                    Menu("Скачать подборку",systemImage:"archivebox") {
                        ForEach(gallery.nav?.collections ?? []) { album in
                            Button(album.name+" · "+String(album.total ?? 0)) { export = album }
                        }
                    }.disabled(gallery.nav?.collections.isEmpty != false)
                    Button("Обработка",systemImage:"chart.bar") { processing = true }
                }
                Toggle("Мозаика",isOn:$mosaic)
                Button("Обновить",systemImage:"arrow.clockwise") {
                    gallery.apply(gallery.query)
                    Task { await gallery.navigate() }
                }
                Button("Выйти",systemImage:"rectangle.portrait.and.arrow.right",role:.destructive) { confirm = true }
            } label: { Image(systemName:"ellipsis.circle").font(.title3).frame(width:36,height:38) }
            .accessibilityLabel("Настройки архива")
        }.padding(.horizontal,12)
    }
    private func closeMap() {
        map = false
        if !gallery.query.geo_bounds.isEmpty { var q = gallery.query; q.geo_bounds = ""; gallery.apply(q) }
    }
    private var searchBar: some View {
        HStack(spacing:8) {
            HStack {
                Image(systemName:"magnifyingglass").foregroundStyle(.secondary)
                TextField("Поиск по смыслу",text:$search)
                    .focused($editing).submitLabel(.search).onSubmit(submit)
                if !search.isEmpty {
                    Button { search = ""; submit() } label: { Image(systemName:"xmark.circle.fill") }
                        .accessibilityLabel("Очистить запрос")
                }
            }.padding(9).background(.white.opacity(0.08),in:.rect(cornerRadius:13))
            Button { editing = false; filters = true } label: {
                Image(systemName:"slider.horizontal.3").frame(width:44,height:38)
                    .background(Color.glacier.opacity(gallery.query.filtersOn ? 0.30 : 0.09),in:.rect(cornerRadius:13))
            }.accessibilityLabel("Фильтры")
        }.padding(.horizontal,12)
    }
    @ViewBuilder private var tags: some View {
        if !compact {
            HStack {
                Picker("Показывать", selection:order.media_kind) {
                    Text("Все").tag("")
                    Text("Фото").tag("photo")
                    Text("Видео").tag("video")
                }.pickerStyle(.segmented)
                if gallery.query.filtersOn || gallery.query.ranked { Button("Сбросить",action:reset).font(.subheadline) }
            }.padding(.horizontal,12)
        }
        let q = gallery.query
        if q.filtersOn || q.ranked || gallery.picking != nil {
            ScrollView(.horizontal,showsIndicators:false) {
                HStack(spacing:8) {
                    if gallery.picking != nil {
                        Button("Выберите лицо · Вернуться к уточнению") { gallery.finishPicking() }
                    } else {
                        if !q.examples.isEmpty {
                            Button { gallery.review = FaceDraft(yes:q.examples,no:q.rejected) } label: {
                                HStack { FaceCrop(api:gallery.api,key:q.examples[0],side:24); Text("Уточнить · \(q.examples.count)") }
                            }
                            Button("Сбросить лицо",systemImage:"xmark") { gallery.filterFaces([]) }
                        }
                        ForEach((gallery.nav?.people ?? []).filter { q.people.contains($0.id) }) { person in
                            Button(person.name + " · Уточнить") { Task { await gallery.editPerson(person.id) } }
                            Button { var next = q; next.toggle(person.id); gallery.apply(next) } label: {
                                Image(systemName:"xmark.circle.fill")
                            }.accessibilityLabel("Снять фильтр · " + person.name)
                        }
                    }
                    if q.similar != 0 { Button("Похожие кадры ×") { gallery.filterFaces([]) } }
                    if let album = gallery.nav?.collections.first(where:{ $0.id==q.collection_id }) {
                        Button("Скачать · " + album.name) { export = album }
                    }
                    ForEach(Array(labels.enumerated()),id:\.offset) { _,tag in
                        Button(tag.0 + " ×") { tag.1() }
                    }
                    if compact { Button("Сбросить",action:reset) }
                }.buttonStyle(.bordered).font(.caption).padding(.horizontal,12)
            }.frame(height:36)
        }
    }
    private var labels: [(String,() -> Void)] {
        let q = gallery.query
        var tags: [(String,() -> Void)] = []
        let fields: [WritableKeyPath<Query,String>] = [\.folder,\.camera,\.extension,\.date_from,\.date_to,\.place,\.q]
        for key in fields where !q[keyPath:key].isEmpty {
            tags.append((q[keyPath:key], { var fresh = q; fresh[keyPath:key] = ""; gallery.apply(fresh) }))
        }
        if q.has_gps { tags.append(("С GPS",{ var fresh=q; fresh.has_gps=false; gallery.apply(fresh) })) }
        if q.unknown_date { tags.append(("Без даты",{ var fresh=q; fresh.unknown_date=false; gallery.apply(fresh) })) }
        if !q.geo_bounds.isEmpty { tags.append(("Область карты",closeMap)) }
        if !q.collection_id.isEmpty { tags.append(("Выйти из подборки",{ var fresh=q; fresh.collection_id=""; gallery.apply(fresh) })) }
        return tags
    }
}

struct FilterView: View {
    @ObservedObject var gallery: Gallery
    @State var query: Query
    let choose: (Query) -> Void
    @Environment(\.dismiss) var dismiss
    @State private var counts: Counts?
    @State private var countsError = false
    private var countQuery: Query {
        var q = query
        q.clearSearch(); q.normalize(); q.sort = "newest"
        return q
    }
    var body: some View {
        NavigationStack {
            Form {
                Section {
                    NavigationLink {
                        FolderPicker(folders: counts?.folders ?? gallery.nav?.folders ?? [], selected: $query.folder)
                    } label: {
                        LabeledContent("Папка", value: query.folder.isEmpty ? "Все" : query.folder)
                    }
                    if let counts {
                        Text("Фото · \(counts.media["photo"] ?? 0)    Видео · \(counts.media["video"] ?? 0)").font(.caption).foregroundStyle(.secondary)
                    }
                    if countsError { Text("Не удалось обновить счётчики папок").font(.caption).foregroundStyle(.orange) }
                    if let nav = gallery.nav {
                        Picker("Подборка", selection: $query.collection_id) {
                            Text("Все").tag("")
                            ForEach(nav.collections) { Text($0.name).tag($0.id) }
                        }
                    }
                }
                if let people = gallery.nav?.people, !people.isEmpty {
                    Section {
                        ForEach(people) { person in
                            HStack {
                            Button {
                                query.toggle(person.id)
                            } label: {
                                HStack {
                                    Text(person.name).foregroundStyle(.white)
                                    Spacer()
                                    Image(systemName: query.people.contains(person.id) ? "checkmark.circle.fill" : "circle")
                                }
                            }.disabled(query.people.count >= 8 && !query.people.contains(person.id))
                            Button("Уточнить") {
                                dismiss()
                                Task {
                                    try? await Task.sleep(for:.milliseconds(400))
                                    await gallery.editPerson(person.id)
                                }
                            }.font(.caption)
                            }.buttonStyle(.borderless)
                        }
                        if query.people.count > 1 {
                            Picker("В кадре", selection: $query.any) {
                                Text("Все вместе").tag(false); Text("Кто-нибудь").tag(true)
                            }.pickerStyle(.segmented)
                        }
                    } header: { Text("Люди") } footer: {
                        if !query.people.isEmpty { Text("При поиске по людям текстовый запрос заменяется.") }
                    }
                }
                Section("Дата съёмки") {
                    Toggle("Только без даты", isOn: $query.unknown_date)
                    if !query.unknown_date {
                        if let bounds = gallery.nav?.bounds, bounds.count == 2,
                           let first = DateRow.formatter.date(from:bounds[0] ?? ""),
                           let last = DateRow.formatter.date(from:bounds[1] ?? ""), first < last {
                            Timeline(query:$query,start:first,end:last,buckets:counts?.dates ?? gallery.nav?.dates ?? [])
                        }
                        DateRow(name: "С", value: $query.date_from)
                        DateRow(name: "По", value: $query.date_to)
                        Button("Все даты") { query.date_from = ""; query.date_to = "" }
                        if invalid { Text("Начало должно быть раньше конца периода.").foregroundStyle(.orange) }
                    }
                }
                Section {
                    if let nav = gallery.nav {
                        Picker("Камера", selection: $query.camera) {
                            Text("Любая").tag("")
                            ForEach(nav.cameras, id: \.self) { Text($0).tag($0) }
                        }
                        Picker("Формат", selection: $query.extension) {
                            Text("Любой").tag("")
                            ForEach(nav.formats, id: \.self) { Text($0.uppercased()).tag($0) }
                        }
                    }
                    if !query.ranked { Toggle("Стопки", isOn: $query.stacks) }
                    SortOrder(query:$query)
                }
                Section("Место") {
                    TextField("Город или область",text:$query.place)
                    Toggle("Только с координатами",isOn:$query.has_gps)
                }
                Button("Сбросить все фильтры") { query = Query() }
            }
            .navigationTitle("Фильтры").navigationBarTitleDisplayMode(.inline)
            .task(id:countQuery) {
                guard !invalid else { return }
                do {
                    try await Task.sleep(for:.milliseconds(220))
                    let result: Counts = try await gallery.api.post("counts",countQuery)
                    if !Task.isCancelled { counts = result; countsError = false }
                } catch { if !Task.isCancelled { countsError = true } }
            }
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("Отмена") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Показать") {
                        if query.unknown_date { query.date_from = ""; query.date_to = "" }
                        query.expanded = []
                        choose(query); dismiss()
                    }.disabled(invalid)
                }
            }
        }
    }
    var invalid: Bool {
        !query.unknown_date && !query.date_to.isEmpty && query.date_from > query.date_to
    }
}

struct DateRow: View {
    let name: String
    @Binding var value: String
    static let formatter: DateFormatter = {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.dateFormat = "yyyy-MM-dd"
        return f
    }()
    var body: some View {
        HStack {
            if value.isEmpty {
                Button(name + " …") { value = Self.formatter.string(from: Date()) }
            } else {
                DatePicker(name, selection: Binding(get: { Self.formatter.date(from: value) ?? Date() },
                                                  set: { value = Self.formatter.string(from: $0) }), displayedComponents: .date)
                Button { value = "" } label: { Image(systemName: "xmark.circle.fill") }
                    .buttonStyle(.borderless).accessibilityLabel("Снять ограничение по дате")
            }
        }
    }
}

struct FolderPicker: View {
    let folders: [Folder]
    @Binding var selected: String
    @State private var filter = ""
    @Environment(\.dismiss) var dismiss
    private var paths: [(name: String, count: Int)] {
        var totals: [String: Int] = [:]
        for folder in folders {
            var name = ""
            for part in folder.name.split(separator: "/") {
                if !name.isEmpty { name += "/" }
                name += part
                totals[name, default: 0] += folder.count
            }
        }
        return totals.keys.filter { filter.isEmpty || $0.localizedCaseInsensitiveContains(filter) }
            .sorted().map { ($0, totals[$0, default: 0]) }
    }
    var body: some View {
        List {
            Button("Весь архив") { selected = ""; dismiss() }
            ForEach(paths, id: \.name) { pair in
                Button {
                    selected = pair.name; dismiss()
                } label: {
                    HStack {
                        Text(pair.name).foregroundStyle(.white)
                        Spacer()
                        Text(pair.count, format: .number).font(.caption)
                        if selected == pair.name { Image(systemName: "checkmark") }
                    }
                }
            }
        }
        .navigationTitle("Папки").searchable(text: $filter, prompt: "Год или название")
    }
}
