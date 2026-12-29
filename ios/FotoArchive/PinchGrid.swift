import SwiftUI
import UIKit
import AVFoundation
import Combine

// The web mosaic repeats every four rows. Store only this period, even for
// very large libraries. A phase lets a pinch reflow around the touched tile.
struct PinchPattern {
    let columns: Int
    let mosaic: Bool
    let width: CGFloat
    let pitch: CGFloat
    let tiles: [CGRect]
    private(set) var phase = 0

    static func clamp(_ value: Int) -> Int { min(20, max(1, value)) }

    static func zoom(start: Int, scale: CGFloat, current: Int) -> Int {
        guard scale.isFinite, scale > 0 else { return current }
        let desired = min(20, max(1, CGFloat(start) / scale))
        // Do not oscillate when a gesture rests just on a rounding boundary.
        return abs(desired - CGFloat(current)) < 0.58 ? current : Int(desired.rounded())
    }

    init(width: CGFloat, columns: Int, mosaic: Bool) {
        let n = Self.clamp(columns)
        self.columns = n
        self.width = width
        self.mosaic = mosaic
        let gap: CGFloat = n > 8 ? 1 : (n > 5 ? 2 : 3)
        let step = max(gap+1, (width - gap) / CGFloat(n))
        pitch = step
        var used = Array(repeating: false, count: 4*n)
        var rects: [CGRect] = []
        for y in 0..<4 {
            for x in 0..<n where !used[y*n+x] {
                let big = mosaic && n >= 3 && ((y == 0 && x == 0) || (y == 2 && x == n-2))
                let tall = mosaic && n >= 5 && ((y == 0 && x == n-2) || (y == 2 && x == 1))
                let w = big ? 2 : 1, h = big || tall ? 2 : 1
                for j in y..<y+h {
                    for i in x..<x+w { used[j*n+i] = true }
                }
                rects.append(CGRect(x: gap + CGFloat(x)*step, y: CGFloat(y)*step,
                                    width: CGFloat(w)*step-gap, height: CGFloat(h)*step-gap))
            }
        }
        tiles = rects
    }

    func resized(to width: CGFloat) -> PinchPattern {
        var p = PinchPattern(width: width,columns: columns,mosaic: mosaic)
        p.phase = phase
        return p
    }

    var period: CGFloat { pitch*4 }
    var origin: CGFloat { tiles[phase].minY }

    func frame(_ index: Int) -> CGRect {
        let pos = index + phase
        return tiles[pos % tiles.count].offsetBy(dx: 0, dy: CGFloat(pos / tiles.count)*period - origin)
    }

    func height(_ count: Int) -> CGFloat {
        guard count > 0 else { return 0 }
        let previous = (count - 1 + phase) % tiles.count
        var bottom: CGFloat = 0
        for i in max(0, count-1-previous)..<count { bottom = max(bottom, frame(i).maxY) }
        return bottom
    }

    func candidates(in rect: CGRect, count: Int) -> Range<Int> {
        guard count > 0, rect.minY.isFinite, rect.maxY.isFinite else { return 0..<0 }
        let last = CGFloat((count+phase)/tiles.count+1)
        func block(_ y: CGFloat) -> Int {
            Int(min(last,max(-1,floor((y+origin)/period))))
        }
        let a = max(0,block(rect.minY)*tiles.count-phase)
        let b = min(count,(block(rect.maxY)+1)*tiles.count-phase)
        return a..<max(a,b)
    }

    // At a row boundary prefer the phase
    // with the smallest leading gap. The source order is never permuted.
    mutating func align(index: Int, x: CGFloat) {
        var best = CGFloat.infinity
        for shift in tiles.indices {
            let frame = tiles[(index+shift) % tiles.count]
            let distance = max(0, frame.minX-x, x-frame.maxX)
            if distance < best {
                best = distance
                phase = shift
                if best == 0 { break }
            }
        }
    }

    func offset(index: Int, fraction: CGFloat, screenY: CGFloat,
                count: Int, viewport: CGFloat, extra: CGFloat) -> CGFloat {
        let f = frame(index)
        let y = f.minY + f.height*fraction - screenY
        return min(max(0, height(count)+extra-viewport), max(0, y))
    }

    func pageLimit(visibleHeight: CGFloat) -> Int {
        min(160, max(72, Int(ceil(visibleHeight/pitch)) * columns))
    }
}

private final class ArchiveGridLayout: UICollectionViewLayout {
    var pattern = PinchPattern(width: 1, columns: 3, mosaic: false)
    var count = 0
    var footer: CGFloat = 0
    var end: CGFloat = 0
    var changedSize: (() -> Void)?

    override func prepare() {
        super.prepare()
        guard let cv = collectionView else { return }
        let width = cv.bounds.width
        if width > 0 && pattern.width != width {
            pattern = pattern.resized(to: width)
            changedSize?()
        }
        end = pattern.height(count)
    }

    override func shouldInvalidateLayout(forBoundsChange newBounds: CGRect) -> Bool {
        collectionView?.bounds.size != newBounds.size
    }

    override var collectionViewContentSize: CGSize {
        CGSize(width: pattern.width, height: end+footer+6)
    }

    override func layoutAttributesForItem(at path: IndexPath) -> UICollectionViewLayoutAttributes? {
        guard path.item < count else { return nil }
        let a = UICollectionViewLayoutAttributes(forCellWith: path)
        a.frame = pattern.frame(path.item)
        return a
    }

    override func layoutAttributesForSupplementaryView(ofKind kind: String, at path: IndexPath)
    -> UICollectionViewLayoutAttributes? {
        guard footer > 0, kind == UICollectionView.elementKindSectionFooter else { return nil }
        let a = UICollectionViewLayoutAttributes(forSupplementaryViewOfKind: kind, with: path)
        a.frame = CGRect(x: 0, y: end, width: pattern.width, height: footer)
        return a
    }

    override func layoutAttributesForElements(in rect: CGRect) -> [UICollectionViewLayoutAttributes]? {
        var result: [UICollectionViewLayoutAttributes] = []
        for i in pattern.candidates(in: rect, count: count) {
            let frame = pattern.frame(i)
            if frame.intersects(rect) {
                let a = UICollectionViewLayoutAttributes(forCellWith: IndexPath(item: i, section: 0))
                a.frame = frame
                result.append(a)
            }
        }
        if footer > 0, rect.maxY >= end, rect.minY <= end+footer,
           let a = layoutAttributesForSupplementaryView(ofKind: UICollectionView.elementKindSectionFooter,
                                                        at: IndexPath(item: 0, section: 0)) { result.append(a) }
        return result
    }
}

private let gridTint = UIColor(red: 0.30, green: 0.94, blue: 0.79, alpha: 1)

// Back pressure before URLSession: a very dense viewport can have 700+ views.
// Jobs are owned by visible cells, not by the model or the whole collection.
@MainActor private final class GridImages {
    private struct Job {
        weak var cell: ArchiveThumb?
        let key: UUID
        let path: String
        let api: ArchiveAPI
    }
    private var waiting: ArraySlice<Job> = []
    private var active: [UUID: Task<Void, Never>] = [:]

    func request(_ cell: ArchiveThumb, path: String, api: ArchiveAPI) {
        let key = UUID()
        cell.ticket = key
        waiting.append(Job(cell: cell, key: key, path: path, api: api))
        pump()
    }

    func cancel(_ key: UUID) {
        active[key]?.cancel()
        if waiting.count > 1200 { waiting = ArraySlice(waiting.filter { $0.cell?.ticket == $0.key }) }
    }

    private func pump() {
        while active.count < 6, !waiting.isEmpty {
            let job = waiting.removeFirst()
            if waiting.isEmpty { waiting = [] }
            guard job.cell?.ticket == job.key else { continue }
            active[job.key] = Task { [weak self] in
                defer { self?.active[job.key] = nil; self?.pump() }
                guard !Task.isCancelled, job.cell?.ticket == job.key else { return }
                let image = try? await job.api.image(job.path)
                guard !Task.isCancelled, let cell = job.cell, cell.ticket == job.key else { return }
                cell.accept(image)
            }
        }
    }

    func stop() {
        waiting.removeAll()
        active.values.forEach { $0.cancel() }
    }
}

private final class ArchiveThumb: UICollectionViewCell {
    let picture = UIImageView()
    private var media: UILabel?
    private var stack: UIButton?
    private var tick: UIImageView?
    private var retry: UIButton?
    private var failed = false
    private var expanded = false
    private var choosing = false
    private var marked = false
    private var item: Asset?
    private weak var api: ArchiveAPI?
    private weak var pool: GridImages?
    private var requested: String?
    private var visible = false
    var ticket: UUID?
    var onStack: ((Asset) -> Void)?
    private var hover: Task<Void, Never>?
    private var movie: AVPlayerLayer?
    private var looper: AVPlayerLooper?
    private var local: URL?

    override init(frame: CGRect) {
        super.init(frame: frame)
        backgroundColor = .clear
        contentView.clipsToBounds = true
        contentView.backgroundColor = UIColor.white.withAlphaComponent(0.065)
        picture.contentMode = .scaleAspectFill
        picture.clipsToBounds = true
        contentView.addSubview(picture)
        isAccessibilityElement = true
    }

    required init?(coder: NSCoder) { fatalError() }

    override func prepareForReuse() {
        super.prepareForReuse()
        disappear()
        item = nil
        requested = nil
        picture.image = nil
        onStack = nil
        accessibilityCustomActions = nil
        failed = false
        retry?.isHidden = true
    }

    func bind(_ asset: Asset, api: ArchiveAPI, pool: GridImages, expanded: Bool,
              choosing: Bool, marked: Bool) {
        if item?.id != asset.id || item?.version != asset.version || self.api !== api {
            cancelImage()
            stopMotion()
            picture.image = nil
            requested = nil
            failed = false
        }
        item = asset
        self.api = api
        self.pool = pool
        self.expanded = expanded
        self.choosing = choosing
        self.marked = marked
        accessibilityLabel = "\(asset.filename), \(asset.date)"
        accessibilityTraits = marked ? [.button, .selected] : [.button]
        accessibilityIdentifier = "grid.asset.\(asset.id)"
        setNeedsLayout()
    }

    func appear() {
        visible = true
        load()
    }

    func disappear() {
        visible = false
        cancelImage()
        stopMotion()
    }

    private func cancelImage() {
        if let key = ticket {
            ticket = nil
            pool?.cancel(key)
            requested = nil
        }
    }

    @objc private func retryImage() {
        requested = nil
        failed = false
        setNeedsLayout()
        load()
    }

    private func load() {
        guard visible, bounds.width > 0, let item, let api, let pool else { return }
        let key = item.path(bounds.width <= 64 ? "tiny" : "thumb")
        guard requested != key else { return }
        cancelImage()
        requested = key
        failed = false
        retry?.isHidden = true
        pool.request(self, path: key, api: api)
    }

    func accept(_ image: UIImage?) {
        ticket = nil
        if let image { picture.image = image }
        failed = image == nil
        if failed { setNeedsLayout() }
    }

    @objc private func toggleStack() {
        if let item { onStack?(item) }
    }

    private func control(_ selector: Selector) -> UIButton {
        let button = UIButton(type: .system)
        button.tintColor = .white
        button.backgroundColor = UIColor.black.withAlphaComponent(0.63)
        button.addTarget(self, action: selector, for: .touchUpInside)
        button.titleLabel?.font = .monospacedDigitSystemFont(ofSize: 11, weight: .semibold)
        contentView.addSubview(button)
        return button
    }

    override func layoutSubviews() {
        super.layoutSubviews()
        guard let item else { return }
        let w = bounds.width, h = bounds.height, edge = min(w,h)
        guard edge > 0 else { return }
        picture.frame = contentView.bounds
        contentView.layer.cornerRadius = min(5, edge/20)
        contentView.layer.borderColor = gridTint.cgColor
        contentView.layer.borderWidth = marked ? min(3,edge/12) : 0
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        movie?.frame = picture.bounds
        CATransaction.commit()
        load()
        let compact = edge < 66
        let margin: CGFloat = compact ? 1 : 4
        var actions: [UIAccessibilityCustomAction] = []
        media?.isHidden = true
        if item.isLive || item.isVideo {
            if media == nil {
                let badge = UILabel()
                badge.textAlignment = .center
                badge.textColor = .white
                badge.backgroundColor = UIColor.black.withAlphaComponent(0.62)
                badge.clipsToBounds = true
                contentView.addSubview(badge)
                media = badge
            }
            if let badge = media {
                let seconds = max(0, item.duration_ms ?? 0)/1000
                let size: CGFloat = compact ? min(13, edge*0.42) : 20
                badge.isHidden = false
                badge.font = .monospacedDigitSystemFont(ofSize: size*0.56, weight: .semibold)
                badge.text = item.isLive ? (compact ? "◎" : "◎ LIVE") :
                    (compact ? "▶" : String(format: "▶ %d:%02d",seconds/60,seconds%60))
                badge.frame = CGRect(x: margin, y: h-margin-size,
                                     width: min(w-2*margin, compact ? size : badge.intrinsicContentSize.width+10),
                                     height: size)
                badge.layer.cornerRadius = size/2
                badge.adjustsFontSizeToFitWidth = true
            }
        }
        stack?.isHidden = true
        if let count = item.stack_count, count > 1, item.stack_key != nil {
            if stack == nil { stack = control(#selector(toggleStack)) }
            let title = expanded ? "Свернуть стопку" : "Раскрыть стопку"
            actions.append(UIAccessibilityCustomAction(name: title) { [weak self] _ in
                self?.toggleStack()
                return true
            })
            if let b = stack {
                b.isHidden = false
                let side = min(28,edge*0.47)
                let wide = compact ? side : min(w*0.65, 30+CGFloat(String(count).count)*7)
                b.setTitle(compact ? nil : " \(count)", for: .normal)
                let glyph = expanded ? "square.stack.3d.up.fill" : "square.stack"
                b.setImage(UIImage(systemName: glyph, withConfiguration:
                    UIImage.SymbolConfiguration(pointSize: min(13,side*0.54),weight: .semibold)), for: .normal)
                b.frame = CGRect(x: w-margin-wide, y: margin, width: wide, height: side)
                b.layer.cornerRadius = side/2
            }
        }
        tick?.isHidden = true
        if choosing && (marked || edge >= 52) {
            if tick == nil {
                let icon = UIImageView()
                icon.backgroundColor = UIColor.black.withAlphaComponent(0.35)
                contentView.addSubview(icon)
                tick = icon
            }
            let size = min(22,edge*0.42)
            tick?.isHidden = false
            tick?.image = UIImage(systemName: marked ? "checkmark.circle.fill" : "circle")
            tick?.tintColor = marked ? gridTint : .white
            tick?.frame = CGRect(x: margin,y: margin,width: size,height: size)
            tick?.layer.cornerRadius = size/2
        }
        retry?.isHidden = !failed
        if failed {
            if retry == nil { retry = control(#selector(retryImage)) }
            let side = min(38,edge*0.62)
            retry?.isHidden = false
            retry?.setImage(UIImage(systemName: "arrow.clockwise", withConfiguration:
                UIImage.SymbolConfiguration(pointSize: side*0.5)), for: .normal)
            retry?.frame = CGRect(x: (w-side)/2, y: (h-side)/2, width: side, height: side)
            retry?.layer.cornerRadius = side/2
            actions.append(UIAccessibilityCustomAction(name: "Повторить загрузку") { [weak self] _ in
                self?.retryImage()
                return true
            })
        }
        accessibilityCustomActions = actions
    }

    func playMotion() {
        guard let item, item.isLive, let api else { return }
        stopMotion()
        let path = item.path("hover")
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("FA-share-\(UUID()).mp4")
        hover = Task { [weak self] in
            do {
                try await api.download(path, to: url)
                try Task.checkCancellation()
                guard let self, self.visible, self.item?.id == item.id else { throw CancellationError() }
                self.local = url
                let player = AVQueuePlayer()
                player.isMuted = true
                self.looper = AVPlayerLooper(player: player, templateItem: AVPlayerItem(url: url))
                let layer = AVPlayerLayer(player: player)
                layer.videoGravity = .resizeAspectFill
                layer.frame = self.picture.bounds
                self.picture.layer.addSublayer(layer)
                self.movie = layer
                player.play()
            } catch { try? FileManager.default.removeItem(at: url) }
        }
    }

    func stopMotion() {
        hover?.cancel()
        hover = nil
        movie?.player?.pause()
        looper?.disableLooping()
        looper = nil
        movie?.player = nil
        movie?.removeFromSuperlayer()
        movie = nil
        if let local { try? FileManager.default.removeItem(at: local) }
        local = nil
    }
}


private final class ArchiveGridFooter: UICollectionReusableView {
    let label = UILabel()
    let button = UIButton(type: .system)
    let spinner = UIActivityIndicatorView(style: .medium)
    var action: (() -> Void)?

    override init(frame: CGRect) {
        super.init(frame: frame)
        label.numberOfLines = 2
        label.textAlignment = .center
        label.font = .preferredFont(forTextStyle: .footnote)
        label.textColor = .secondaryLabel
        button.tintColor = gridTint
        button.titleLabel?.font = .preferredFont(forTextStyle: .headline)
        button.addTarget(self, action: #selector(tapped), for: .touchUpInside)
        spinner.hidesWhenStopped = true
        for view in [label,button,spinner] { addSubview(view) }
    }
    required init?(coder: NSCoder) { fatalError() }
    @objc private func tapped() { action?() }

    func display(_ gallery: Gallery) {
        label.text = gallery.error
        button.isHidden = gallery.error.isEmpty && !gallery.needsContinuation
        button.setTitle(gallery.error.isEmpty ? "Продолжить поиск" : "Повторить", for: .normal)
        if gallery.loading && button.isHidden { spinner.startAnimating() }
        else { spinner.stopAnimating() }
        setNeedsLayout()
    }

    override func layoutSubviews() {
        super.layoutSubviews()
        spinner.center = CGPoint(x: bounds.midX,y: bounds.midY)
        label.frame = CGRect(x: 12, y: 2, width: max(1,bounds.width-24), height: max(0,bounds.height-48))
        button.frame = CGRect(x: 0,y: bounds.height-46,width: bounds.width,height: 44)
    }
}

private final class ArchiveGridView: UICollectionView {
    var onLayout: (() -> Void)?
    var moved: ((Bool) -> Void)?
    private var lastSize = CGSize.zero
    override func layoutSubviews() {
        super.layoutSubviews()
        if bounds.size != lastSize {
            lastSize = bounds.size
            onLayout?()
        }
    }
    override func didMoveToWindow() {
        super.didMoveToWindow()
        moved?(window != nil)
        onLayout?()
    }
}

struct PinchGrid: UIViewRepresentable {
    @ObservedObject var gallery: Gallery
    let mosaic: Bool
    let choosing: Bool
    @Binding var marked: Set<Int>
    @AppStorage("columns") private var columns = 3

    init(gallery: Gallery, mosaic: Bool, choosing: Bool, marked: Binding<Set<Int>>) {
        self.gallery = gallery
        self.mosaic = mosaic
        self.choosing = choosing
        self._marked = marked
    }

    func makeCoordinator() -> Coordinator { Coordinator(self) }

    func makeUIView(context: Context) -> UICollectionView {
        context.coordinator.makeCollection()
    }

    func updateUIView(_ cv: UICollectionView, context: Context) {
        context.coordinator.sync(self)
    }

    static func dismantleUIView(_ cv: UICollectionView, coordinator: Coordinator) {
        coordinator.stop()
    }

    @discardableResult
    nonisolated static func toggle(_ id: Int, in ids: inout Set<Int>) -> Bool {
        if ids.remove(id) != nil { return true }
        guard ids.count < 500 else { return false }
        ids.insert(id)
        return true
    }

    @MainActor final class Coordinator: NSObject, UICollectionViewDataSource, UICollectionViewDelegate,
                                       UIGestureRecognizerDelegate {
        private var owner: PinchGrid
        private weak var cv: UICollectionView?
        private let layout = ArchiveGridLayout()
        private let images = GridImages()
        private var rowsChanged = true
        private var subscription: AnyCancellable?
        private var priorQuery: Query?
        private var oldLast: Int?
        private var oldFirst: Int?
        private var priorChoosing = false
        private var priorMarked: Set<Int> = []
        private var pendingCheck = false
        private var lastTouchY: CGFloat = 0
        private var refresh: Task<Void,Never>?
        private weak var playing: ArchiveThumb?
        private weak var notice: UILabel?
        private var gallery: Gallery { owner.gallery }
        private struct Focus {
            let index: Int
            let id: Int
            let fraction: CGFloat
            let columns: Int
        }
        private var focus: Focus?

        init(_ value: PinchGrid) {
            owner = value
            super.init()
            observeRows()
        }

        private func observeRows() {
            subscription = gallery.$rows.sink { [weak self] _ in self?.rowsChanged = true }
        }

        func makeCollection() -> UICollectionView {
            let view = ArchiveGridView(frame: .zero, collectionViewLayout: layout)
            cv = view
            view.backgroundColor = .clear
            view.alwaysBounceVertical = true
            view.contentInsetAdjustmentBehavior = .never
            view.keyboardDismissMode = .onDrag
            view.indicatorStyle = .white
            view.isPrefetchingEnabled = false
            view.accessibilityIdentifier = "archive.grid"
            view.register(ArchiveThumb.self, forCellWithReuseIdentifier: "thumb")
            view.register(ArchiveGridFooter.self,forSupplementaryViewOfKind: UICollectionView.elementKindSectionFooter,
                          withReuseIdentifier: "footer")
            view.dataSource = self
            view.delegate = self
            view.panGestureRecognizer.maximumNumberOfTouches = 1
            let pinch = UIPinchGestureRecognizer(target: self, action: #selector(zoom(_:)))
            pinch.delegate = self
            view.addGestureRecognizer(pinch)
            let hold = UILongPressGestureRecognizer(target: self, action: #selector(press(_:)))
            hold.numberOfTouchesRequired = 1
            hold.minimumPressDuration = 0.30
            hold.delegate = self
            view.addGestureRecognizer(hold)
            let control = UIRefreshControl()
            control.tintColor = gridTint
            control.addTarget(self, action: #selector(refreshRows), for: .valueChanged)
            view.refreshControl = control
            view.moved = { [weak self] visible in
                guard let self, let cv = self.cv else { return }
                if !visible { self.images.stop() }
                for case let tile as ArchiveThumb in cv.visibleCells {
                    if visible { tile.appear() } else { tile.disappear() }
                }
            }
            view.onLayout = { [weak self] in self?.checkSoon() }
            layout.changedSize = { [weak self] in self?.checkSoon() }
            return view
        }

        func stop() {
            playing?.stopMotion()
            images.stop()
            refresh?.cancel()
            subscription?.cancel()
            cv?.delegate = nil
            cv?.dataSource = nil
            cv = nil
        }

        @objc private func refreshRows() {
            guard let cv else { return }
            refresh?.cancel()
            gallery.apply(gallery.query)
            let source = gallery
            refresh = Task { [weak cv] in
                await source.wait()
                if !Task.isCancelled { cv?.refreshControl?.endRefreshing() }
            }
        }

        private func next() {
            guard !gallery.loading, let cv else { return }
            gallery.next(limit: layout.pattern.pageLimit(visibleHeight: cv.bounds.height))
        }

        private func checkSoon() {
            guard !pendingCheck else { return }
            pendingCheck = true
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                self.pendingCheck = false
                self.checkViewport()
            }
        }

        private func checkViewport() {
            guard let cv, cv.window != nil, cv.bounds.height > 0, cv.bounds.width > 0,
                  gallery.selected == nil, layout.count == gallery.rows.count else { return }
            if let id = gallery.anchor, let i = gallery.rows.firstIndex(where: { $0.id == id }) {
                cv.layoutIfNeeded()
                cv.scrollToItem(at: IndexPath(item: i,section: 0), at: .centeredVertically, animated: false)
                if gallery.anchor == id { gallery.anchor = nil }
            }
            guard gallery.more, !gallery.loading, !gallery.needsContinuation,
                  gallery.error.isEmpty, cv.bounds.maxY + max(cv.bounds.height*0.42,layout.pattern.pitch*2) >= layout.end
            else { return }
            next()
        }

        private func bind(_ tile: ArchiveThumb, to index: Int) {
            guard gallery.rows.indices.contains(index) else { return }
            let item = gallery.rows[index]
            let hasStack = item.stack_key.map { gallery.query.expanded.contains($0) } ?? false
            tile.bind(item,api: gallery.api,pool: images,expanded: hasStack,choosing: owner.choosing,
                      marked: owner.choosing && owner.marked.contains(item.id))
            tile.onStack = { [weak self] asset in self?.gallery.toggleStack(asset) }
        }

        func sync(_ new: PinchGrid) {
            guard let cv else { return }
            let changedGallery = gallery !== new.gallery
            owner = new
            if changedGallery {
                cv.contentInset = .zero
                cv.refreshControl?.isEnabled = true
                observeRows()
                images.stop()
                focus = nil
            }
            let count = gallery.rows.count
            let old = layout.count
            let queryChanged = gallery.query != priorQuery
            let newRows = rowsChanged || changedGallery || old != count
            rowsChanged = false
            let appending = old > 0 && count > old && !changedGallery && !queryChanged
                && gallery.rows.first?.id == oldFirst && gallery.rows[old-1].id == oldLast && gallery.anchor == nil
            let reset = changedGallery || (newRows && !appending && gallery.anchor == nil)
            let changedMarks = priorChoosing != new.choosing || priorMarked != new.marked
            priorChoosing = new.choosing
            priorMarked = new.marked
            oldFirst = gallery.rows.first?.id
            oldLast = gallery.rows.last?.id
            priorQuery = gallery.query
            let footer: CGFloat = !gallery.error.isEmpty ? 96 :
                (gallery.needsContinuation || (gallery.loading && count > 0) ? 50 : 0)
            let footerChanged = footer != layout.footer
            layout.footer = footer
            let columns = focus == nil ? PinchPattern.clamp(owner.columns) : layout.pattern.columns
            let changeLayout = layout.pattern.columns != columns || layout.pattern.mosaic != new.mosaic
            if changeLayout || reset {
                let p = layout.pattern
                let middle = CGPoint(x: cv.bounds.midX,y: cv.bounds.midY)
                let index = !reset && old > 0 ? nearest(to: middle) : nil
                var next = PinchPattern(width: max(1,cv.bounds.width),columns: columns,mosaic: new.mosaic)
                if let index, index < count {
                    next.align(index: index, x: middle.x)
                }
                layout.pattern = next
                layout.invalidateLayout()
                if let index, index < count {
                    cv.contentOffset.y = next.offset(index: index,fraction: 0.5,screenY: cv.bounds.height/2,
                                                    count: count,viewport: cv.bounds.height,extra: footer+6)
                } else if reset && cv.refreshControl?.isRefreshing != true {
                    cv.setContentOffset(.zero,animated: false)
                }
                if p.columns != columns || reset { playing?.stopMotion() }
            }
            layout.count = count
            if appending {
                UIView.performWithoutAnimation {
                    cv.insertItems(at: (old..<count).map { IndexPath(item: $0, section: 0) })
                }
            } else if newRows {
                cv.reloadData()
            }
            if footerChanged || newRows { layout.invalidateLayout() }
            if changedMarks || queryChanged {
                for case let tile as ArchiveThumb in cv.visibleCells {
                    if let index = cv.indexPath(for: tile)?.item { bind(tile,to: index) }
                }
            }
            for case let footer as ArchiveGridFooter in
                cv.visibleSupplementaryViews(ofKind: UICollectionView.elementKindSectionFooter) {
                footer.display(gallery)
            }
            checkSoon()
        }

        func collectionView(_ collectionView: UICollectionView, numberOfItemsInSection section: Int) -> Int {
            layout.count
        }

        func collectionView(_ collectionView: UICollectionView, cellForItemAt path: IndexPath) -> UICollectionViewCell {
            let tile = collectionView.dequeueReusableCell(withReuseIdentifier: "thumb", for: path) as! ArchiveThumb
            bind(tile,to: path.item)
            return tile
        }

        func collectionView(_ collectionView: UICollectionView, willDisplay cell: UICollectionViewCell,
                            forItemAt indexPath: IndexPath) {
            if collectionView.window != nil { (cell as? ArchiveThumb)?.appear() }
        }

        func collectionView(_ collectionView: UICollectionView, didEndDisplaying cell: UICollectionViewCell,
                            forItemAt indexPath: IndexPath) {
            (cell as? ArchiveThumb)?.disappear()
        }

        func collectionView(_ collectionView: UICollectionView, viewForSupplementaryElementOfKind kind: String,
                            at indexPath: IndexPath) -> UICollectionReusableView {
            let footer = collectionView.dequeueReusableSupplementaryView(ofKind: kind,withReuseIdentifier: "footer",
                                                                          for: indexPath) as! ArchiveGridFooter
            footer.display(gallery)
            footer.action = { [weak self] in
                guard let self, !self.gallery.loading else { return }
                if self.gallery.needsContinuation || (!self.gallery.rows.isEmpty && self.gallery.more) {
                    self.next()
                } else {
                    self.gallery.apply(self.gallery.query)
                }
            }
            return footer
        }

        func collectionView(_ collectionView: UICollectionView, didSelectItemAt indexPath: IndexPath) {
            collectionView.deselectItem(at: indexPath,animated: false)
            guard focus == nil, gallery.rows.indices.contains(indexPath.item) else { return }
            let asset = gallery.rows[indexPath.item]
            if owner.choosing {
                var selection = owner.marked
                if PinchGrid.toggle(asset.id,in: &selection) { owner.marked = selection }
                else { show("Можно выбрать до 500 снимков") }
            } else { gallery.selected = asset }
        }

        func scrollViewDidScroll(_ scrollView: UIScrollView) {
            if gallery.more || gallery.anchor != nil { checkSoon() }
        }

        private func show(_ text: String) {
            guard let cv else { return }
            notice?.removeFromSuperview()
            let label = UILabel()
            label.font = .systemFont(ofSize: 14,weight: .semibold)
            label.text = text
            label.textAlignment = .center
            label.textColor = .white
            label.backgroundColor = UIColor.black.withAlphaComponent(0.82)
            label.layer.cornerRadius = 16
            label.clipsToBounds = true
            label.bounds.size = CGSize(width: min(cv.bounds.width,label.intrinsicContentSize.width+28),height: 34)
            label.center = CGPoint(x: cv.bounds.midX,y: cv.bounds.minY+30)
            cv.addSubview(label)
            notice = label
            UIAccessibility.post(notification: .announcement, argument: text)
            UIView.animate(withDuration: 0.2, delay: 1.4) { label.alpha = 0 } completion: { _ in
                label.removeFromSuperview()
            }
        }


        private func nearest(to point: CGPoint) -> Int? {
            guard let cv else { return nil }
            if let i = cv.indexPathForItem(at: point)?.item { return i }
            let area = CGRect(origin: point,size: .zero).insetBy(dx: -layout.pattern.pitch,dy: -layout.pattern.pitch)
            var distance = CGFloat.infinity
            var best: Int?
            for i in layout.pattern.candidates(in: area, count: layout.count) {
                let frame = layout.pattern.frame(i)
                let dx = max(0,frame.minX-point.x,point.x-frame.maxX)
                let dy = max(0,frame.minY-point.y,point.y-frame.maxY)
                if dx*dx+dy*dy < distance {
                    distance = dx*dx+dy*dy
                    best = i
                }
            }
            return best
        }

        func gestureRecognizerShouldBegin(_ gesture: UIGestureRecognizer) -> Bool {
            guard let cv else { return false }
            if gesture is UILongPressGestureRecognizer {
                guard !owner.choosing, let path = cv.indexPathForItem(at: gesture.location(in: cv)),
                      gallery.rows.indices.contains(path.item) else { return false }
                return gallery.rows[path.item].isLive
            }
            return !gallery.rows.isEmpty && cv.refreshControl?.isRefreshing != true
        }

        func gestureRecognizer(_ gesture: UIGestureRecognizer, shouldReceive touch: UITouch) -> Bool {
            if gesture is UIPinchGestureRecognizer { return true }
            var v = touch.view
            while let view = v, view !== cv {
                if view is UIControl { return false }
                v = view.superview
            }
            return true
        }

        @objc private func press(_ gesture: UILongPressGestureRecognizer) {
            guard let cv else { return }
            if gesture.state == .began, let path = cv.indexPathForItem(at: gesture.location(in: cv)),
               let cell = cv.cellForItem(at: path) as? ArchiveThumb {
                playing = cell
                cell.playMotion()
            } else if gesture.state != .changed {
                playing?.stopMotion()
                playing = nil
            }
        }

        @objc private func zoom(_ gesture: UIPinchGestureRecognizer) {
            guard let cv else { return }
            switch gesture.state {
            case .began:
                playing?.stopMotion()
                let pt = gesture.location(in: cv)
                guard let i = nearest(to: pt), gallery.rows.indices.contains(i) else { return }
                let rect = layout.pattern.frame(i)
                cv.refreshControl?.isEnabled = false
                lastTouchY = pt.y-cv.bounds.minY
                focus = Focus(index: i,id: gallery.rows[i].id,
                              fraction: min(1,max(0,(pt.y-rect.minY)/rect.height)),columns: layout.pattern.columns)
            case .changed:
                guard let focus, gesture.numberOfTouches == 2,
                      gallery.rows.indices.contains(focus.index), gallery.rows[focus.index].id == focus.id else { return }
                let pt = gesture.location(in: cv)
                let y = pt.y-cv.bounds.minY
                lastTouchY = y
                let n = PinchPattern.zoom(start: focus.columns,scale: gesture.scale,current: layout.pattern.columns)
                let changed = n != layout.pattern.columns
                if changed {
                    var p = PinchPattern(width: cv.bounds.width,columns: n,mosaic: owner.mosaic)
                    p.align(index: focus.index,x: pt.x)
                    layout.pattern = p
                    layout.invalidateLayout()
                    cv.layoutIfNeeded()
                }
                // Near either edge, keep the focal point until the fingers lift,
                // even if another page of dense thumbnails is still in flight.
                let rect = layout.pattern.frame(focus.index)
                let offset = rect.minY + rect.height*focus.fraction - y
                let insets = UIEdgeInsets(top: max(0,-offset),left: 0,
                                         bottom: max(0,offset+cv.bounds.height-cv.contentSize.height),right: 0)
                if cv.contentInset != insets { cv.contentInset = insets }
                cv.setContentOffset(CGPoint(x: 0,y: offset),animated: false)
                if changed { checkSoon() }
            case .ended, .failed, .cancelled:
                guard let active = focus else { return }
                focus = nil
                cv.contentInset = .zero
                cv.refreshControl?.isEnabled = true
                if gallery.rows.indices.contains(active.index), gallery.rows[active.index].id == active.id {
                    let offset = layout.pattern.offset(index: active.index,fraction: active.fraction,screenY: lastTouchY,
                                                        count: layout.count,viewport: cv.bounds.height,extra: layout.footer+6)
                    cv.setContentOffset(CGPoint(x: 0,y: offset),animated: !UIAccessibility.isReduceMotionEnabled)
                }
                let value = layout.pattern.columns
                if value != active.columns {
                    owner.columns = value
                    show("В ряду · \(value)")
                }
                checkSoon()
            default: break
            }
        }
    }
}
