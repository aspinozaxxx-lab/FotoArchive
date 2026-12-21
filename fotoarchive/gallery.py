"""An infinite Qt gallery with bounded record, image and IO caches."""
from collections import OrderedDict
from PySide6.QtCore import QAbstractListModel, QModelIndex, QObject, QRunnable, Qt, QThreadPool, Signal
from PySide6.QtGui import QImage, QPixmap


class ImageSignals(QObject):
    ready = Signal(str, QImage)


class ImageTask(QRunnable):
    def __init__(self, key, signals):
        super().__init__()
        self.key, self.signals = key, signals

    def run(self):
        self.signals.ready.emit(self.key, QImage(self.key))


class PhotoModel(QAbstractListModel):
    AssetRole = Qt.UserRole + 1
    PixmapRole = Qt.UserRole + 2
    PROVIDED_ROLES = frozenset((Qt.DisplayRole, Qt.ToolTipRole, AssetRole, PixmapRole))
    pageRequested = Signal(int)
    assetsReady = Signal(int, int)
    countChanged = Signal()
    visualsReady = Signal()
    PAGE_SIZE = 200
    MAX_PAGES = 8

    def __init__(self):
        super().__init__()
        self.blocks = OrderedDict()
        self.pending = set()
        self.count = self.known_total = 0
        self.has_more = False
        self.cache = OrderedDict()
        self.failed = OrderedDict()
        self.geometry = {}
        self.identities = {}
        self.hover_thumbnail = None
        self.live_frame = None
        self.requested = set()
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(3)
        self.signals = ImageSignals()
        self.signals.ready.connect(self.loaded)

    def set_items(self, items):
        self.reset_result(items, len(items), False)

    def reset_result(self, items, total, has_more, offset=0, loaded_count=0, geometry_prefix=None, layout_geometry=None, layout_ids=None):
        self.pool.clear()
        self.requested.clear()
        self.failed.clear()
        self.beginResetModel()
        self.blocks.clear()
        self.identities = dict(enumerate(layout_ids or ()))
        self.geometry = {row: size for row, size in self.geometry.items()
                         if geometry_prefix is not None and row < geometry_prefix}
        if layout_geometry is not None:
            self.geometry = dict(enumerate(layout_geometry))
        self.hover_thumbnail = None
        self.live_frame = None
        self.pending.clear()
        self.count = min(total, max(offset + len(items), loaded_count))
        self.known_total, self.has_more = total, has_more
        if items:
            self.blocks[offset] = items
            self.remember_ids(offset,items)
            self.geometry.update((offset+i,(a.get('width',4),a.get('height',3))) for i,a in enumerate(items))
        self.endResetModel()
        self.countChanged.emit()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else self.count

    def request_page(self, offset):
        offset = offset // self.PAGE_SIZE * self.PAGE_SIZE
        if offset not in self.pending and len(self.pending) < 4:
            self.pending.add(offset)
            self.pageRequested.emit(offset)

    def canFetchMore(self, parent=QModelIndex()):
        offset = self.count // self.PAGE_SIZE * self.PAGE_SIZE
        return not parent.isValid() and offset not in self.pending and (self.count < self.known_total or self.has_more)

    def fetchMore(self, parent=QModelIndex()):
        if self.canFetchMore(parent):
            self.request_page(self.count)

    def remember_ids(self, offset, items):
        for i, asset in enumerate(items,offset):
            if 'id' in asset and 'version' in asset:
                self.identities[i] = (asset['id'],asset['version'])

    def accept_page(self, offset, items, total, has_more, layout_geometry=None, layout_ids=None):
        self.pending.discard(offset)
        self.known_total, self.has_more = total, has_more
        new_count = max(self.count, offset + len(items))
        if layout_geometry is not None:
            self.geometry.update(enumerate(layout_geometry))
        # RowsInserted can synchronously ask the delegate for cell sizes. Make
        # dimensions and records available before publishing the new row count.
        self.blocks[offset] = items
        if layout_ids is not None:
            self.identities.update(enumerate(layout_ids))
        self.remember_ids(offset,items)
        self.geometry.update((offset+i,(a.get('width',4),a.get('height',3))) for i,a in enumerate(items))
        if new_count > self.count:
            self.beginInsertRows(QModelIndex(), self.count, new_count - 1)
            self.count = new_count
            self.endInsertRows()
        self.blocks.move_to_end(offset)
        while len(self.blocks) > self.MAX_PAGES:
            self.blocks.popitem(last=False)
        if items:
            # Geometry was supplied before insertion/restoration. Record arrival
            # needs a repaint, not another batched layout of the entire prefix.
            self.visualsReady.emit()
            self.assetsReady.emit(offset, offset + len(items) - 1)
        self.countChanged.emit()

    def update_verification(self, asset, total, has_more, regroup=False):
        self.known_total, self.has_more = total, has_more
        if regroup:
            self.blocks.clear()
            self.identities.clear()
            self.pending.clear()
            if self.count > total:
                self.beginRemoveRows(QModelIndex(), total, self.count - 1)
                self.count = total
                self.endRemoveRows()
            if self.count:
                self.dataChanged.emit(self.index(0), self.index(self.count - 1))
        else:
            for offset, items in self.blocks.items():
                for i, old in enumerate(items):
                    if old["id"] == asset["id"]:
                        items[i] = old | {"verification": asset["verification"]}
                        self.dataChanged.emit(self.index(offset+i), self.index(offset+i))
        self.countChanged.emit()

    def asset(self, row):
        if not 0 <= row < self.count:
            return None
        offset = row // self.PAGE_SIZE * self.PAGE_SIZE
        if offset not in self.blocks:
            self.request_page(offset)
            return None
        self.blocks.move_to_end(offset)
        position = row - offset
        return self.blocks[offset][position] if position < len(self.blocks[offset]) else None

    def data(self, index, role=Qt.DisplayRole):
        # Layout/font/alignment probes cover offscreen rows too. They must not
        # fetch records for roles this model does not provide, or deep views
        # continuously evict the very page the user is looking at.
        if role not in self.PROVIDED_ROLES or not index.isValid():
            return None
        asset = self.asset(index.row())
        if not asset:
            return "Загрузка…" if role == Qt.DisplayRole else None
        if role == self.AssetRole:
            return asset
        if role == Qt.DisplayRole:
            return asset["filename"]
        if role == Qt.ToolTipRole:
            from datetime import datetime
            try:
                date = datetime.fromisoformat(asset['captured_at']).strftime('%d.%m.%Y %H:%M:%S') if asset.get('captured_at') else 'Дата неизвестна'
            except ValueError:
                date = 'Дата неизвестна'
            stack = f"\nВ стопке совпало: {asset['stack_count']} из {asset.get('stack_total',asset['stack_count'])}. Нажмите число, чтобы раскрыть." if asset.get('stack_count',0)>1 else ''
            video = '\nLive Photo' if asset.get('live_id') else ''
            if asset.get('media_kind') == 'video':
                from .video import timestamp_text, search_coverage_text
                moments = asset.get('matched_moments',[])
                if moments:
                    video = '\nНайденные моменты: '+', '.join(timestamp_text(m['timestamp_ms']) for m in moments[:4])+' · нажмите время на карточке'
                video += '\n'+search_coverage_text(asset)
            return asset.get('filename','') + '\n' + date + '\n' + asset.get('relative_path','') + stack + video
        if role == self.PixmapRole:
            if self.live_frame and self.live_frame[0] == asset.get('live_id'):
                return self.live_frame[1]
            key = str(asset.get("thumbnail") or "")
            if self.hover_thumbnail and self.hover_thumbnail[0] == asset['id']:
                if self.hover_thumbnail[1] not in self.failed:
                    key = self.hover_thumbnail[1]
            if key in self.cache:
                self.cache.move_to_end(key)
                return self.cache[key]
            if key and key not in self.failed and key not in self.requested and len(self.requested) < 64:
                self.requested.add(key)
                self.pool.start(ImageTask(key, self.signals))
        return None

    def loaded(self, key, image):
        self.requested.discard(key)
        if not image.isNull():
            self.cache[key] = QPixmap.fromImage(image)
            while len(self.cache) > 256:
                self.cache.popitem(last=False)
        else:
            self.failed[key] = True
            while len(self.failed)>256:
                self.failed.popitem(last=False)
        # Pixels changed, not item sizes or records. A full-range dataChanged
        # makes QListView reconsider thousands of cells for each decoded image.
        self.visualsReady.emit()
