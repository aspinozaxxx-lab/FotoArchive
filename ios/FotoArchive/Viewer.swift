import SwiftUI
import Photos
import UniformTypeIdentifiers

struct Exported: Identifiable {
    let id = UUID()
    let directory: URL
    let files: [URL]
    func clear() { try? FileManager.default.removeItem(at: directory) }
    static func fetch(_ item: Asset, from api: ArchiveAPI) async throws -> Self {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent("FA-share-" + UUID().uuidString)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false)
        do {
            let name = (item.filename as NSString).lastPathComponent
            guard !name.isEmpty, name != ".", name != ".." else { throw URLError(.badURL) }
            let main = directory.appendingPathComponent(name)
            try await api.download(item.path("original"), to: main)
            var urls = [main]
            if item.isLive {
                let clip = main.deletingPathExtension().appendingPathExtension("MOV")
                try await api.download(item.path("original", motion: true), to: clip)
                urls.append(clip)
            }
            return Self(directory: directory, files: urls)
        } catch {
            try? FileManager.default.removeItem(at: directory)
            throw error
        }
    }
    @discardableResult
    func save(video: Bool) async throws -> String? {
        let status = await PHPhotoLibrary.requestAuthorization(for: .addOnly)
        guard status == .authorized || status == .limited else {
            throw ArchiveError.message("Откройте настройки iPhone и разрешите добавление в «Фото».")
        }
        final class Saved: @unchecked Sendable { var id: String? }
        let saved = Saved()
        try await PHPhotoLibrary.shared().performChanges {
            let request = PHAssetCreationRequest.forAsset()
            request.addResource(with: video ? .video : .photo, fileURL: files[0], options: nil)
            if files.count == 2 { request.addResource(with: .pairedVideo, fileURL: files[1], options: nil) }
            saved.id = request.placeholderForCreatedAsset?.localIdentifier
        }
        return saved.id
    }
}

struct ShareSheet: UIViewControllerRepresentable {
    let export: Exported
    func makeUIViewController(context: Context) -> UIActivityViewController {
        let activity = UIActivityViewController(activityItems: export.files, applicationActivities: nil)
        activity.completionWithItemsHandler = { _,_,_,_ in export.clear() }
        return activity
    }
    func updateUIViewController(_ controller: UIActivityViewController, context: Context) {}
}

struct Viewer: View {
    @ObservedObject var gallery: Gallery
    @Environment(\.dismiss) var dismiss
    @State private var active: Int
    @State private var details: Asset?
    @State private var share: Exported?
    @State private var info = false
    @State private var live = true
    @State private var action: Task<Void, Never>?
    @State private var notice = ""
    @State private var enlarged = false
    @State private var saveCollection = false
    @State private var hideControls = false
    @State private var hit: String?
    @AppStorage("showFaceBoxes") private var showBoxes = true
    @AppStorage("catalogMode") private var mode = 0
    @State private var faceAction = false
    init(gallery: Gallery, item: Asset) {
        self.gallery = gallery
        _active = State(initialValue: item.id)
    }
    var index: Int? { gallery.rows.firstIndex(where: { $0.id == active }) }
    var current: Asset? { index.map { gallery.rows[$0] } }
    var body: some View {
        ZStack {
            Color.black.ignoresSafeArea()
            if let item = current, let index {
                VStack(spacing: 0) {
                    if !hideControls { header(item) }
                    ZStack {
                        if item.isVideo || (item.isLive && live) {
                            Playback(api: gallery.api, item: item).id(item.id)
                                .frame(maxWidth: .infinity, maxHeight: .infinity)
                        } else {
                            ZoomPhoto(api: gallery.api, item: item, enlarged: $enlarged,
                                      faces: details?.id == item.id ? details?.faces ?? [] : [],
                                      boxes: showBoxes, choose: { key in hit = key }) {
                                withAnimation(.easeOut(duration: 0.18)) { hideControls.toggle() }
                            }.id(item.id)
                        }
                    }
                    .contentShape(Rectangle())
                    .simultaneousGesture(DragGesture(minimumDistance: 28).onEnded { v in
                        guard !enlarged else { return }
                        let x = v.translation.width, y = v.translation.height
                        if abs(x) > 60 && abs(x) > 1.5 * abs(y) {
                            step(x < 0 ? 1 : -1)
                        } else if y > 115 && y > abs(x)*2 { dismiss() }
                    })
                    if !hideControls {
                        if mode == 2 || !gallery.phone { film(index) }
                        controls(item, index)
                    }
                }
            } else {
                Button("Вернуться в архив") { dismiss() }
            }
        }
        .task(id: active) {
            details = nil
            guard let item = current, let index else { return }
            if index >= gallery.rows.count - 6 { gallery.next() }
            await withTaskGroup(of: Void.self) { group in
                for other in gallery.rows[max(0,index-2)..<min(gallery.rows.count,index+3)] where other.id != item.id && !other.isVideo {
                    let api = gallery.api
                    group.addTask(priority: .utility) { _ = try? await api.image(other.path("preview")) }
                }
                let loaded: Asset? = try? await gallery.api.get(item.path("details"))
                if !Task.isCancelled { details = loaded }
            }
        }
        .onDisappear {
            action?.cancel()
            if !faceAction, let current { gallery.anchor = current.id }
        }
        .sheet(item: $share) { ShareSheet(export: $0) }
        .sheet(isPresented: $info) { if let item = details ?? current { Metadata(item: item) } }
        .sheet(isPresented: $saveCollection) {
            if let item = current { CollectView(gallery: gallery, items: [item]) }
        }
        .confirmationDialog("Выбрано лицо",isPresented:Binding(get:{ hit != nil },set:{ if !$0 { hit = nil } }),
                            titleVisibility:.visible, presenting:hit) { key in
            if gallery.picking != nil {
                Button("Добавить пример и вернуться") {
                    afterViewer { gallery.finishPicking(key) }
                }
            } else {
                Button("Найти фото с этим человеком") {
                    afterViewer { gallery.filterFaces([key]) }
                }
                if !gallery.query.examples.isEmpty && !gallery.query.examples.contains(key) {
                    Button("Добавить к примерам этого человека") {
                        afterViewer { gallery.filterFaces(gallery.query.examples + [key],no:gallery.query.rejected) }
                    }.disabled(gallery.query.examples.count >= 128)
                }
                ForEach((gallery.nav?.people ?? []).filter { gallery.query.people.contains($0.id) }) { person in
                    Button("Уточнить · " + person.name) {
                        afterViewer { Task { await gallery.editPerson(person.id,extra:key) } }
                    }
                }
                Button("Уточнить и сохранить человека") {
                    afterViewer { gallery.review = FaceDraft(yes:[key]) }
                }
            }
            Button("Отмена",role:.cancel) {}
        }
        .alert("FotoArchive", isPresented: Binding(get: { !notice.isEmpty }, set: { if !$0 { notice = "" } })) {
            Button("Хорошо") { notice = "" }
        } message: { Text(notice) }
    }
    private func afterViewer(_ perform: @escaping @MainActor () -> Void) {
        faceAction = true
        dismiss()
        Task { @MainActor in
            try? await Task.sleep(for:.milliseconds(420))
            perform()
        }
    }
    private func film(_ index: Int) -> some View {
        ScrollViewReader { reader in
            ScrollView(.horizontal,showsIndicators:false) {
                LazyHStack(spacing:4) {
                    ForEach(gallery.rows[max(0,index-18)..<min(gallery.rows.count,index+19)]) { item in
                        Button {
                            if let spot = gallery.rows.firstIndex(where:{ $0.id == item.id }) { step(spot-index) }
                        } label: {
                            RemotePhoto(api:gallery.api,path:item.path("tiny"))
                                .frame(width:42,height:42).clipShape(.rect(cornerRadius:5))
                                .overlay { RoundedRectangle(cornerRadius:5).stroke(item.id == active ? Color.glacier : Color.clear,lineWidth:2) }
                        }.id(item.id).accessibilityLabel(item.filename)
                    }
                }.padding(.horizontal,8)
            }
            .frame(height:46)
            .onChange(of:active,initial:true) { _,id in reader.scrollTo(id,anchor:.center) }
        }
    }
    private func header(_ item: Asset) -> some View {
        HStack {
            Button { dismiss() } label: { Image(systemName: "xmark").frame(width: 42, height: 44) }
                .accessibilityLabel("Закрыть")
            VStack(spacing: 3) {
                Text(item.filename).font(.subheadline.bold()).lineLimit(1).truncationMode(.middle)
                Text(item.date).font(.caption).foregroundStyle(.secondary)
            }.frame(maxWidth: .infinity)
            if item.isLive {
                Button { live.toggle(); enlarged = false } label: {
                    Image(systemName: live ? "livephoto" : "livephoto.slash").frame(width: 38, height: 44)
                }.accessibilityLabel("Live Photo")
            }
            if !item.isPhone && !item.isVideo {
                Button {
                    if item.isLive && live { live = false; showBoxes = true }
                    else { showBoxes.toggle() }
                } label: {
                    Image(systemName:"viewfinder").foregroundStyle(showBoxes && !(live && item.isLive) ? Color.glacier : .gray)
                        .frame(width:38,height:44)
                }.accessibilityLabel(item.isLive && live ? "Показать лица на фото" : "Рамки лиц")
            }
            Button { info = true } label: { Image(systemName: "info.circle").frame(width: 42, height: 44) }
                .accessibilityLabel("Сведения")
        }.padding(.horizontal, 4)
    }
    private func controls(_ item: Asset, _ index: Int) -> some View {
        HStack(spacing:4) {
            Button { step(-1) } label: { Image(systemName: "chevron.left").frame(width: 44, height: 44) }
                .disabled(index == 0).accessibilityLabel("Назад")
            Spacer()
            if action != nil {
                Button { action?.cancel() } label: { HStack { ProgressView(); Text("Отмена").font(.footnote) } }
            } else {
                if !item.isPhone {
                    Button { afterViewer { gallery.similar(item) } } label: {
                        Image(systemName:"sparkle.magnifyingglass").frame(width:44,height:44)
                    }.accessibilityLabel("Найти похожие фото")
                }
                Button { export(item, mode: .share) } label: { Image(systemName: "square.and.arrow.up").frame(width: 44, height: 44) }
                    .accessibilityLabel("Поделиться оригиналом")
                Menu {
                    Button("Сохранить в «Фото»", systemImage: "square.and.arrow.down") { export(item, mode: .save) }
                    if !item.isVideo {
                        Button("Скопировать снимок", systemImage: "doc.on.doc") { export(item, mode: .copy) }
                    }
                    if !item.isPhone {
                        Button("В подборку", systemImage: "rectangle.stack.badge.plus") { saveCollection = true }
                    }
                } label: { Image(systemName: "ellipsis.circle").frame(width: 44, height: 44) }
                .accessibilityLabel("Действия")
            }
            Spacer()
            Button { step(1) } label: { Image(systemName: "chevron.right").frame(width: 44, height: 44) }
                .disabled(index + 1 >= gallery.rows.count && !gallery.more)
                .accessibilityLabel("Вперёд")
        }.font(.title3).padding(.horizontal, 10)
    }
    private func step(_ delta: Int) {
        guard let index else { return }
        let dest = index + delta
        if gallery.rows.indices.contains(dest) {
            enlarged = false; hideControls = false; live = true
            active = gallery.rows[dest].id
        } else if dest == gallery.rows.count && gallery.more {
            gallery.next()
            Task {
                await gallery.wait()
                if self.index == index && gallery.rows.indices.contains(dest) { step(delta) }
            }
        }
    }
    private enum Output { case save, copy, share }
    private func export(_ item: Asset, mode: Output) {
        guard action == nil else { return }
        action = Task {
            defer { action = nil }
            do {
                if mode == .copy {
                    let image = try await gallery.api.image(item.path("preview"))
                    try Task.checkCancellation()
                    UIPasteboard.general.setItems([[UTType.image.identifier: image]], options: [.localOnly: true])
                    notice = "Снимок скопирован"
                    return
                }
                let files = try await Exported.fetch(item, from: gallery.api)
                if Task.isCancelled { files.clear(); return }
                if mode == .save {
                    defer { files.clear() }
                    try await files.save(video: item.isVideo)
                    notice = "Оригинал сохранён в «Фото»"
                } else { share = files }
            } catch { if !Task.isCancelled { notice = error.localizedDescription } }
        }
    }
}

struct ZoomPhoto: View {
    let api: ArchiveAPI
    let item: Asset
    @Binding var enlarged: Bool
    let faces: [Face]
    let boxes: Bool
    let choose: (String) -> Void
    var single: () -> Void
    @State private var zoom: CGFloat = 1
    @State private var last: CGFloat = 1
    @State private var offset = CGSize.zero
    @State private var start = CGSize.zero
    var body: some View {
        GeometryReader { geo in
            RemotePhoto(api: api, path: item.path("preview"), fit: true)
                .frame(width: geo.size.width, height: geo.size.height)
                .overlay {
                    if let width = item.width, let height = item.height, height > 0, width > 0 {
                        let scale = min(geo.size.width / CGFloat(width),geo.size.height / CGFloat(height))
                        FaceRegions(faces:faces,visible:boxes,choose:choose)
                            .frame(width:CGFloat(width)*scale,height:CGFloat(height)*scale)
                    }
                }
                .scaleEffect(zoom).offset(offset)
                .contentShape(Rectangle())
                .gesture(MagnifyGesture().onChanged { value in
                    zoom = min(max(last * value.magnification,1),6)
                    enlarged = zoom > 1
                }.onEnded { _ in
                    last = zoom
                    if zoom == 1 { reset() }
                })
                .simultaneousGesture(DragGesture().onChanged { value in
                    guard zoom > 1 else { return }
                    let mx = geo.size.width * (zoom-1)/2, my = geo.size.height * (zoom-1)/2
                    offset = CGSize(width: min(mx,max(-mx,start.width + value.translation.width)),
                                    height: min(my,max(-my,start.height + value.translation.height)))
                }.onEnded { _ in start = offset })
                .onTapGesture(count: 2) {
                    withAnimation(.snappy) {
                        if zoom > 1 { reset() }
                        else { enlarged = true; zoom = 2.5; last = zoom }
                    }
                }
                .onTapGesture { single() }
        }.clipped()
    }
    private func reset() { enlarged = false; zoom = 1; last = 1; offset = .zero; start = .zero }
}

struct Metadata: View {
    let item: Asset
    var body: some View {
        NavigationStack {
            List {
                LabeledContent("Имя", value: item.filename)
                LabeledContent("Снято", value: item.date)
                if let path = item.folder { LabeledContent("Папка", value: path) }
                if let camera = item.camera, !camera.isEmpty { LabeledContent("Камера", value: camera) }
                if let place = item.user_place ?? item.geo_text, !place.isEmpty { LabeledContent("Место",value:place) }
                if let w = item.width, let h = item.height { LabeledContent("Размер", value: "\(w) × \(h)") }
                if let size = item.size { LabeledContent("Файл", value: ByteCountFormatter.string(fromByteCount: Int64(size), countStyle: .file)) }
                if let text = item.description, !text.isEmpty { Text(text).textSelection(.enabled) }
            }.navigationTitle("Сведения").navigationBarTitleDisplayMode(.inline)
        }.presentationDetents([.medium, .large]).presentationDragIndicator(.visible)
    }
}

struct CollectView: View {
    struct Choice: Encodable { let id, name: String; let items: [[Int]] }
    @ObservedObject var gallery: Gallery
    let items: [Asset]
    var done: () -> Void = {}
    @Environment(\.dismiss) var dismiss
    @State private var name = ""
    @State private var saving = false
    @State private var message = ""
    var body: some View {
        NavigationStack {
            Form {
                Section("Создать") {
                    TextField("Название подборки", text: $name)
                    Button("Создать и добавить") { save("") }.disabled(name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                }
                Section("Подборки") {
                    ForEach(gallery.nav?.collections ?? []) { album in
                        Button(album.name) { save(album.id) }
                    }
                }
                if !message.isEmpty { Text(message).foregroundStyle(.orange) }
            }.disabled(saving).navigationTitle("В подборку · \(items.count)")
                .toolbar { Button("Закрыть") { dismiss() } }
        }
    }
    func save(_ id: String) {
        saving = true
        Task {
            defer { saving = false }
            do {
                let _: NoBody = try await gallery.api.post("collect", Choice(id: id, name: id.isEmpty ? name : "", items: items.map { [$0.id,$0.version] }))
                await gallery.navigate()
                done()
                dismiss()
            } catch { message = error.localizedDescription }
        }
    }
}
