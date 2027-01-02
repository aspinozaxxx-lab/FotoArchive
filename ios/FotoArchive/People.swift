import SwiftUI

struct PersonRecord: Codable {
    let id, name: String
    let examples, rejected: [String]
    let cover: String?
    enum CodingKeys: String, CodingKey { case id, name, examples, rejected, cover }
    // A null cover is part of the server's optimistic concurrency token.
    func encode(to encoder: Encoder) throws {
        var c = encoder.container(keyedBy: CodingKeys.self)
        try c.encode(id, forKey: .id)
        try c.encode(name, forKey: .name)
        try c.encode(examples, forKey: .examples)
        try c.encode(rejected, forKey: .rejected)
        try c.encode(cover, forKey: .cover)
    }
}
struct FaceDraft: Identifiable {
    let id = UUID()
    var name = ""
    var yes: [String] = []
    var no: [String] = []
    var previous: PersonRecord?
    var choices: [String:Int] = [:]
    mutating func decide(_ key: String, _ choice: Int) {
        if choice == 1 && yes.count >= 128 && !yes.contains(key) { return }
        if choice == -1 && no.count >= 1024 && !no.contains(key) { return }
        yes.removeAll { $0 == key }; no.removeAll { $0 == key }
        if choice == 1 { yes.append(key) }
        if choice == -1 { no.append(key) }
        choices[key] = choice
    }
}

extension Gallery {
    func filterFaces(_ ids: [String], no: [String] = []) {
        var q = query
        q.faces(ids, excluding: no)
        selected = nil
        apply(q)
    }
    func editPerson(_ id: String, extra: String? = nil) async {
        do {
            let item: PersonRecord = try await api.post("person", ["id":id])
            var draft = FaceDraft(name: item.name, yes: item.examples, no: item.rejected, previous: item)
            if let extra { draft.decide(extra, 1) }
            review = draft
        } catch { self.error = error.localizedDescription }
    }
    func pickExample(_ draft: FaceDraft) {
        returnScope = query
        picking = draft
        var q = query
        q.clearSearch()
        apply(q)
    }
    func finishPicking(_ id: String? = nil) {
        guard var draft = picking else { return }
        if let id { draft.decide(id, 1) }
        picking = nil
        if let scope = returnScope { apply(scope) }
        returnScope = nil
        review = draft
    }
}

struct FaceRegions: View {
    let faces: [Face]
    let visible: Bool
    var choose: ((String) -> Void)?
    var body: some View {
        GeometryReader { geo in
            ForEach(faces.filter { $0.box.count == 4 }.sorted { area($0) > area($1) }) { face in
                let box = face.box.map { CGFloat($0) }
                let rect = CGRect(x: box[0]*geo.size.width, y: box[1]*geo.size.height,
                                  width: max(1, (box[2]-box[0])*geo.size.width),
                                  height: max(1, (box[3]-box[1])*geo.size.height))
                RoundedRectangle(cornerRadius: 4)
                    .strokeBorder(visible ? Color.glacier : Color.clear, lineWidth: 1.5)
                    .frame(width: rect.width, height: rect.height)
                    .contentShape(Rectangle())
                    .onTapGesture { choose?(face.id) }
                    .accessibilityLabel("Найти фото с этим человеком")
                    .accessibilityAddTraits(.isButton)
                    .position(x: rect.midX,y: rect.midY)
            }
        }.allowsHitTesting(choose != nil)
    }
    private func area(_ f: Face) -> Double {
        (f.box[2]-f.box[0]) * (f.box[3]-f.box[1])
    }
}
struct FaceCrop: View {
    let api: ArchiveAPI
    let key: String
    var side: CGFloat = 66
    var body: some View {
        RemotePhoto(api: api, path: "/portrait/" + key)
            .frame(width: side,height: side)
            .clipShape(.rect(cornerRadius: side * 0.18))
    }
}
struct FaceContext: View {
    let api: ArchiveAPI
    let face: Face
    @Environment(\.dismiss) var dismiss
    @State private var image: UIImage?
    @State private var failed = false
    var body: some View {
        NavigationStack {
            ZStack {
                if let image {
                    Image(uiImage: image).resizable().scaledToFit()
                        .overlay { FaceRegions(faces: [face], visible: true) }
                } else if failed { Text("Кадр недоступен") }
                else { ProgressView() }
            }
            .navigationTitle("Лицо в кадре").navigationBarTitleDisplayMode(.inline)
            .toolbar { Button("Готово") { dismiss() } }
        }.task {
            guard let id = face.asset_id, let version = face.file_version else { failed = true; return }
            let url = face.timestamp_ms == nil ? "/media/preview/\(id)/\(version)" : "/face-frame/" + face.id
            do { image = try await api.image(url) } catch { failed = true }
        }
    }
}
struct FaceReview: View {
    struct Save: Encodable {
        let id, name: String
        let examples, rejected: [String]
        let previous: PersonRecord?
    }
    struct Suggestions: Decodable { let items: [Face] }
    struct Suggest: Encodable {
        let excluded: [String]
        let person: String
        let scope: Query
        enum CodingKeys: String, CodingKey { case excluded, person }
        func encode(to encoder: Encoder) throws {
            var c = encoder.container(keyedBy: CodingKeys.self)
            try c.encode(excluded,forKey:.excluded)
            try c.encode(person,forKey:.person)
            try scope.encode(to:encoder)
        }
    }
    @ObservedObject var gallery: Gallery
    @State var draft: FaceDraft
    @State private var previous: [FaceDraft] = []
    @State private var seen: [String] = []
    @State private var options: [Face] = []
    @State private var loading = false
    @State private var saving = false
    @State private var context: Face?
    @State private var error = ""
    @State private var request = 0
    @Environment(\.dismiss) var dismiss
    private var name: String { draft.name.trimmingCharacters(in: .whitespacesAndNewlines) }
    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    examples
                    suggestions
                    Divider()
                    TextField("Имя человека",text:$draft.name).textFieldStyle(.roundedBorder)
                    Button(draft.previous == nil ? "Сохранить человека" : "Сохранить изменения") { save() }
                        .disabled(name.isEmpty || name.count > 120 || draft.yes.isEmpty)
                    if !error.isEmpty { Text(error).font(.footnote).foregroundStyle(.orange) }
                }.padding()
            }
            .disabled(saving)
            .safeAreaInset(edge:.bottom) {
                Button {
                    dismiss()
                    gallery.filterFaces(draft.yes,no:draft.no)
                } label: { Text(draft.yes.isEmpty ? "Сбросить фильтр" : "Применить фильтр").frame(maxWidth:.infinity) }
                    .buttonStyle(.borderedProminent).foregroundStyle(Color.ink).padding().background(.ultraThinMaterial)
                    .disabled(saving)
            }
            .navigationTitle("Уточнить фильтр").navigationBarTitleDisplayMode(.inline)
            .toolbar { Button("Закрыть") { dismiss() }.disabled(saving) }
            .background { Aurora() }
        }
        .interactiveDismissDisabled(saving)
        .sheet(item:$context) { FaceContext(api:gallery.api,face:$0) }
        .task(id:request) { await propose() }
    }
    @ViewBuilder private var examples: some View {
        HStack {
            Text("Примеры · \(draft.yes.count)").font(.headline)
            Spacer()
            Button("Отменить шаг") { if let last = previous.popLast() { draft = last } }
                .disabled(previous.isEmpty)
        }
        ScrollView(.horizontal, showsIndicators: false) {
            LazyHStack {
                Button {
                    dismiss()
                    gallery.pickExample(draft)
                } label: {
                    Label("Из каталога", systemImage: "plus").font(.footnote)
                        .frame(width: 92, height: 66).background(.white.opacity(0.08), in: .rect(cornerRadius: 12))
                }.disabled(draft.yes.count >= 128)
                ForEach(draft.yes,id: \.self) { key in
                    Button { decide(key,0) } label: {
                        FaceCrop(api: gallery.api,key: key).overlay(alignment: .topTrailing) {
                            Image(systemName: "xmark.circle.fill").foregroundStyle(.white,.black.opacity(0.7))
                        }
                    }.accessibilityLabel("Убрать пример")
                }
            }
        }
        if !draft.no.isEmpty {
            Button("Снять исключения · \(draft.no.count)") {
                remember()
                for key in draft.no { draft.choices.removeValue(forKey: key) }
                draft.no = []
            }
        }
    }
    @ViewBuilder private var suggestions: some View {
        Text("Это тот же человек?").font(.headline)
        if loading { ProgressView("Подбираю лица…") }
        else if options.isEmpty {
            Text("Новых примеров нет. Можно выбрать другой ракурс из каталога.").foregroundStyle(.secondary)
        } else {
            ForEach(options) { face in
                HStack {
                    Button { context = face } label: {
                        FaceCrop(api: gallery.api,key: face.id, side: 78)
                    }.accessibilityLabel("Открыть кадр")
                    VStack(alignment:.leading,spacing:6) {
                        Text(face.inside_filter == true ? "Слабое совпадение" : "За границей поиска")
                            .font(.caption).foregroundStyle(.secondary)
                        HStack(spacing:4) {
                            choice("Тот же",face.id,1)
                            choice("Другой",face.id,-1)
                            choice("Пропустить",face.id,0)
                        }
                    }
                }
            }
        }
        Button("Предложить ещё") { request += 1 }.disabled(loading || draft.yes.isEmpty)
    }
    private func propose() async {
        guard !draft.yes.isEmpty else { return }
        loading = true; error = ""
        defer { loading = false }
        do {
            var scope = gallery.query
            scope.clearSearch()
            scope.examples = draft.yes
            let exclude = draft.no + Array(seen.filter { !draft.no.contains($0) }.suffix(max(0,1536-draft.no.count)))
            let data = Suggest(excluded:exclude,person:draft.previous?.id ?? "",scope:scope)
            let response: Suggestions = try await gallery.api.post("suggestions", data)
            try Task.checkCancellation()
            options = response.items.filter { !draft.yes.contains($0.id) && !draft.no.contains($0.id) }
            seen = Array((seen + options.map(\.id)).suffix(1536))
        } catch { if !Task.isCancelled { self.error = error.localizedDescription } }
    }
    private func choice(_ label: String,_ id: String,_ value: Int) -> some View {
        Button(label) { decide(id,value) }.font(.caption.weight(.medium)).buttonStyle(.bordered)
            .controlSize(.small).lineLimit(1).minimumScaleFactor(0.7)
            .tint(draft.choices[id] == value ? (value == -1 ? Color.orange : Color.glacier) : .secondary)
            .disabled((value == 1 && draft.yes.count >= 128) || (value == -1 && draft.no.count >= 1024))
    }
    private func remember() {
        previous.append(draft)
        if previous.count > 50 { previous.removeFirst() }
    }
    private func decide(_ key: String,_ choice: Int) { remember(); draft.decide(key,choice) }
    private func save() {
        saving = true
        Task {
            defer { saving = false }
            do {
                let data = Save(id:draft.previous?.id ?? "",name:name,examples:draft.yes,rejected:draft.no,previous:draft.previous)
                let saved: PersonRecord = try await gallery.api.post("save-person",data)
                await gallery.navigate()
                var next = gallery.query
                if !next.people.contains(saved.id) { next.clearSearch(); next.people = [saved.id] }
                dismiss()
                gallery.apply(next)
            } catch ArchiveError.status(409) { error = "Человек уже изменён. Откройте уточнение заново." }
            catch { self.error = error.localizedDescription }
        }
    }
}
