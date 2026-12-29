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
    @AppStorage("columns") var columns = 3
    @FocusState private var editing: Bool

    private func submit() {
        var next = gallery.query
        next.search(search)
        gallery.apply(next)
        editing = false
    }
    private func reset() { search = ""; gallery.apply(Query()); editing = false }
    var body: some View {
        VStack(spacing: 8) {
            HStack(spacing: 10) {
                Text(gallery.phone ? "С iPhone" : "Фотоархив").font(.title2.bold())
                if let count = gallery.files {
                    Text(count, format: .number).font(.footnote.weight(.medium)).monospacedDigit()
                        .foregroundStyle(Color.glacier)
                }
                Spacer()
                Menu {
                    Picker("Миниатюры в ряд", selection: $columns) {
                        ForEach(2...6, id: \.self) { Text("\($0) в ряд").tag($0) }
                    }
                    Button("Обновить", systemImage: "arrow.clockwise") {
                        gallery.apply(gallery.query)
                        Task { await gallery.navigate() }
                    }
                    Button("Выйти", systemImage: "rectangle.portrait.and.arrow.right", role: .destructive) { confirm = true }
                } label: { Image(systemName: "ellipsis.circle").font(.title3).padding(5) }
                .accessibilityLabel("Настройки архива")
            }.padding(.horizontal, 14)
            if !gallery.phone {
                HStack(spacing: 8) {
                    HStack {
                        Image(systemName: "magnifyingglass").foregroundStyle(.secondary)
                        TextField("Поиск по смыслу", text: $search)
                            .focused($editing).submitLabel(.search).onSubmit(submit)
                        if !search.isEmpty {
                            Button { search = ""; submit() } label: { Image(systemName: "xmark.circle.fill") }
                                .accessibilityLabel("Очистить запрос")
                        }
                    }
                    .padding(11).background(.white.opacity(0.08), in: .rect(cornerRadius: 14))
                    Button { editing = false; filters = true } label: {
                        Image(systemName: "slider.horizontal.3").font(.headline)
                            .frame(width: 44, height: 42)
                            .background(Color.glacier.opacity(gallery.query.filtersOn ? 0.30 : 0.09), in: .rect(cornerRadius: 14))
                    }.accessibilityLabel("Фильтры")
                }.padding(.horizontal, 12)
                HStack {
                    Picker("Показывать", selection: Binding(get: { gallery.query.media_kind }, set: { value in
                        var next = gallery.query
                        next.media_kind = value; next.expanded = []
                        gallery.apply(next)
                    })) {
                        Text("Все").tag("")
                        Text("Фото").tag("photo")
                        Text("Видео").tag("video")
                    }.pickerStyle(.segmented)
                    if gallery.query.filtersOn || gallery.query.ranked {
                        Button("Сбросить", action: reset).font(.subheadline)
                    }
                }.padding(.horizontal, 12)
                if !scope.isEmpty {
                    Text(scope).font(.caption).lineLimit(1).frame(maxWidth: .infinity, alignment: .leading)
                        .padding(.horizontal, 15).foregroundStyle(Color.glacier)
                }
            }
            GridPage(gallery: gallery)
        }
        .background { Aurora() }
        .task { if gallery.nav == nil { await gallery.navigate() } }
        .onChange(of: gallery.query.q) { _, value in search = value }
        .sheet(isPresented: $filters) {
            FilterView(gallery: gallery, query: gallery.query) { value in
                search = value.q
                gallery.apply(value)
            }
        }
    }
    var scope: String {
        let q = gallery.query
        var parts = [q.folder, q.camera, q.extension, q.date_from, q.date_to]
        if q.unknown_date { parts.append("Дата неизвестна") }
        if q.similar != 0 { parts.append("Похожие снимки") }
        if let nav = gallery.nav {
            parts += nav.people.filter { q.people.contains($0.id) }.map(\.name)
            parts += nav.collections.filter { q.collection_id == $0.id }.map(\.name)
        }
        return parts.filter { !$0.isEmpty }.joined(separator: "  ·  ")
    }
}

struct FilterView: View {
    @ObservedObject var gallery: Gallery
    @State var query: Query
    let choose: (Query) -> Void
    @Environment(\.dismiss) var dismiss
    var body: some View {
        NavigationStack {
            Form {
                Section {
                    NavigationLink {
                        FolderPicker(folders: gallery.nav?.folders ?? [], selected: $query.folder)
                    } label: {
                        LabeledContent("Папка", value: query.folder.isEmpty ? "Все" : query.folder)
                    }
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
                            Button {
                                query.toggle(person.id)
                            } label: {
                                HStack {
                                    Text(person.name).foregroundStyle(.white)
                                    Spacer()
                                    Image(systemName: query.people.contains(person.id) ? "checkmark.circle.fill" : "circle")
                                }
                            }.disabled(query.people.count >= 8 && !query.people.contains(person.id))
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
                        DateRow(name: "С", value: $query.date_from)
                        DateRow(name: "По", value: $query.date_to)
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
                    if !query.ranked {
                        Toggle("Стопки", isOn: $query.stacks)
                        Picker("Порядок", selection: $query.sort) {
                            Text("Сначала новые").tag("newest")
                            Text("Сначала старые").tag("oldest")
                            Text("Имя файла").tag("name")
                            Text("Добавление").tag("added")
                        }
                    }
                }
                Button("Сбросить все фильтры") { query = Query() }
            }
            .navigationTitle("Фильтры").navigationBarTitleDisplayMode(.inline)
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
