import SwiftUI
import MapKit

struct SortOrder: View {
    @Binding var query: Query
    var body: some View {
        Picker("Порядок", selection:$query.sort) {
            Text("По дате · сначала новые").tag("newest")
            Text("По дате · сначала старые").tag("oldest")
            Text("По релевантности").tag("relevance").disabled(!query.ranked)
            Text("По имени").tag("name")
            Text("По добавлению").tag("added")
        }
    }
}

struct ProcessingView: View {
    let api: ArchiveAPI
    @State private var values: [String:Int]?
    @State private var error = ""
    @Environment(\.dismiss) var dismiss
    var body: some View {
        NavigationStack {
            List {
                if let values {
                    ForEach(["total","metadata","embeddings","faces","captions","errors"],id:\.self) { key in
                        let titles = ["total":"Найдено файлов","metadata":"В каталоге","embeddings":"Поиск",
                                      "faces":"Проверено на лица","captions":"Описания","errors":"Ошибки"]
                        LabeledContent(titles[key] ?? key,value:values[key,default:0].formatted())
                    }
                } else if error.isEmpty { ProgressView() }
                else { Text(error) }
            }
            .navigationTitle("Обработка").toolbar { Button("Готово") { dismiss() } }
            .task {
                do { values = try await api.get("/api/status") }
                catch { self.error = error.localizedDescription }
            }
        }.presentationDetents([.medium,.large])
    }
}
struct AlbumExport: View {
    let api: ArchiveAPI
    let album: NamedItem
    @State private var saving: Task<Void,Never>?
    @State private var share: Exported?
    @State private var error = ""
    @Environment(\.dismiss) var dismiss
    var body: some View {
        NavigationStack {
            List {
                Section {
                    Button("Оригиналы") { download("original") }
                    Button("Фото в JPEG и исходные видео") { download("jpeg") }
                } header: { Text(album.name) }
                  footer: { Text("В ZIP войдёт вся подборка, включая свёрнутые стопки. Если файл недоступен, он будет указан в отчёте внутри ZIP.") }
                  .disabled(saving != nil)
                if saving != nil {
                    ProgressView("Загрузка подборки…")
                    Button("Отменить") { saving?.cancel() }
                }
                if !error.isEmpty { Text(error).foregroundStyle(.orange) }
            }.navigationTitle("Скачать подборку").navigationBarTitleDisplayMode(.inline)
                .toolbar { Button("Закрыть") { dismiss() } }
        }.onDisappear { saving?.cancel() }
        .sheet(item:$share) { ShareSheet(export:$0) }
    }
    private func download(_ mode: String) {
        guard saving == nil else { return }
        error = ""
        saving = Task {
            defer { saving = nil }
            let folder = FileManager.default.temporaryDirectory.appendingPathComponent("FA-share-" + UUID().uuidString)
            do {
                try FileManager.default.createDirectory(at:folder,withIntermediateDirectories:false)
                let safe = String(album.name.prefix(70)).replacingOccurrences(of:"/",with:"-").replacingOccurrences(of:":",with:"-")
                let file = folder.appendingPathComponent(safe + ".zip")
                try await api.download("/download/\(album.id)/\(mode).zip", to:file)
                try Task.checkCancellation()
                share = Exported(directory:folder,files:[file])
            } catch {
                try? FileManager.default.removeItem(at:folder)
                if !Task.isCancelled { self.error = error.localizedDescription }
            }
        }
    }
}

struct Timeline: View {
    @Binding var query: Query
    let start, end: Date
    let buckets: [MonthCount]
    @State private var drag: (Int,Int,Int)?
    private var calendar: Calendar { Calendar(identifier:.gregorian) }
    private var days: Int { max(1,calendar.dateComponents([.day],from:start,to:end).day ?? 1) }
    private func index(_ value:String, _ fallback:Int) -> Int {
        guard let date = DateRow.formatter.date(from:value) else { return fallback }
        return max(0,min(days,calendar.dateComponents([.day],from:start,to:date).day ?? fallback))
    }
    private func update(_ lo:Int,_ hi:Int) {
        let f = DateRow.formatter
        query.date_from = f.string(from:calendar.date(byAdding:.day,value:lo,to:start) ?? start)
        query.date_to = f.string(from:calendar.date(byAdding:.day,value:hi,to:start) ?? end)
    }
    var body: some View {
        GeometryReader { geo in
            let width = max(1,geo.size.width-24)
            let lo = index(query.date_from,0), hi = index(query.date_to,days)
            let x = 12 + width * CGFloat(lo) / CGFloat(days)
            let y = 12 + width * CGFloat(hi) / CGFloat(days)
            ZStack(alignment:.topLeading) {
                Canvas { ctx, size in
                    let peak = Double(max(1,buckets.map(\.count).max() ?? 1))
                    for bucket in buckets {
                        guard let month = bucket.month else { continue }
                        let pos = 12 + width * CGFloat(index(month+"-01",0)) / CGFloat(days)
                        let h = CGFloat(sqrt(Double(bucket.count) / peak))*29
                        let rect = CGRect(x:pos,y:31-h,width:max(1,width*25/CGFloat(days)),height:h)
                        ctx.fill(Path(rect),with:.color(pos >= x && pos <= y ? Color.glacier.opacity(0.7) : .gray.opacity(0.45)))
                    }
                }
                Capsule().fill(.white.opacity(0.14)).frame(width:width,height:5).offset(x:12,y:39)
                Capsule().fill(Color.glacier).frame(width:max(1,y-x),height:5).offset(x:x,y:39)
                ForEach([0,1],id:\.self) { n in
                    Circle().fill(.white).shadow(color:.teal.opacity(0.6),radius:3).frame(width:22,height:22)
                        .position(x:n==0 ? x:y,y:41)
                }
            }
            .contentShape(Rectangle())
            .gesture(DragGesture(minimumDistance:1).onChanged { v in
                if drag == nil {
                    let p = v.startLocation.x
                    let edge = (p > x+16 && p < y-16) ? 0 : (abs(p-x) < abs(p-y) || (x==y && v.translation.width<0) ? -1:1)
                    drag = (lo,hi,edge)
                }
                guard let (l,r,edge) = drag else { return }
                let delta = Int((v.translation.width*CGFloat(days)/width).rounded())
                if edge == 0 {
                    let shift = min(days-r,max(-l,delta))
                    update(l+shift,r+shift)
                } else if edge < 0 { update(max(0,min(r,l+delta)),r) }
                else { update(l,max(l,min(days,r+delta))) }
            }.onEnded { _ in drag = nil })
        }.frame(height:58)
    }
}

struct PlaceMap: View {
    @ObservedObject var gallery: Gallery
    @Binding var shown: Bool
    @Binding var filters: Bool
    static let home = MKCoordinateRegion(center:.init(latitude:55.65,longitude:37.7),
                                          span:.init(latitudeDelta:2.4,longitudeDelta:4.5))
    @State private var camera: MapCameraPosition = .region(home)
    @State private var follow = true
    @State private var visible = ""
    @State private var originalHeight: Double?
    @AppStorage("atlasHeight") private var height = 220.0
    var available: CGFloat
    static func bounds(_ r: MKCoordinateRegion) -> String {
        let x = r.center.longitude, y = r.center.latitude
        let w = min(180,r.span.longitudeDelta/2), h = r.span.latitudeDelta/2
        let west = w >= 179.99 ? -180 : max(-180,x-w)
        let east = w >= 179.99 ? 180 : min(180,x+w)
        return [west,max(-90,y-h),east,min(90,y+h)].map { String(format:"%.7f",locale:Locale(identifier:"en_US_POSIX"),$0) }.joined(separator:",")
    }
    private func zoom(_ point: PlacePoint) {
        let center = CLLocationCoordinate2D(latitude:point.latitude,longitude:point.longitude)
        let span = camera.region?.span ?? Self.home.span
        camera = .region(.init(center:center,span:.init(latitudeDelta:span.latitudeDelta/3,longitudeDelta:span.longitudeDelta/3)))
    }
    var body: some View {
        VStack(spacing:3) {
            Map(position:$camera, interactionModes:[.pan,.zoom]) {
                ForEach(Array(gallery.points.enumerated()),id:\.offset) { _,point in
                    Annotation("",coordinate:.init(latitude:point.latitude,longitude:point.longitude)) {
                        Button { zoom(point) } label: {
                            Text(point.count.formatted()).font(.caption2.bold()).padding(6)
                                .background((point.manual_count ?? 0)>0 ? Color.indigo : .teal,in:Capsule())
                                .foregroundStyle(.white)
                        }
                    }
                }
            }
            .onMapCameraChange(frequency:.onEnd) { context in
                visible = Self.bounds(context.region)
            }
            .onChange(of:gallery.query.geo_bounds) { before,after in
                if !before.isEmpty && after.isEmpty { follow = false }
            }
            .task(id: follow ? visible : "") {
                try? await Task.sleep(for:.milliseconds(220))
                guard !Task.isCancelled, !visible.isEmpty else { return }
                var q = gallery.query
                let bounds = follow ? visible : ""
                if q.geo_bounds != bounds { q.geo_bounds = bounds; q.expanded = []; gallery.apply(q) }
            }
            .overlay(alignment:.topTrailing) {
                HStack(spacing:14) {
                    Menu {
                        Toggle("В пределах карты",isOn:$follow)
                        Button("Подмосковье") { camera = .region(Self.home); follow = true }
                        Button("Весь мир") { camera = .rect(.world); follow = true }
                        Button("Найти место") { filters = true }
                    } label: { Image(systemName:"map").frame(width:35,height:35) }
                    Button {
                        shown = false
                        if !gallery.query.geo_bounds.isEmpty {
                            var q = gallery.query; q.geo_bounds = ""; gallery.apply(q)
                        }
                    } label: { Image(systemName:"xmark").frame(width:35,height:35) }.accessibilityLabel("Закрыть карту")
                }.background(.ultraThinMaterial,in:Capsule()).padding(6)
            }
            .frame(height:max(96,min(available,CGFloat(height))))
            Capsule().fill(Color.secondary).frame(width:62,height:4).padding(.vertical,6)
                .frame(maxWidth:.infinity).contentShape(Rectangle())
                .gesture(DragGesture(coordinateSpace:.global).onChanged { v in
                    if originalHeight == nil { originalHeight = height }
                    height = max(96,min(Double(available),(originalHeight ?? height)+Double(v.translation.height)))
                }.onEnded { _ in originalHeight = nil })
        }
    }
}
