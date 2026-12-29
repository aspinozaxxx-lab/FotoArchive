from __future__ import annotations

import html
import json
import multiprocessing as mp
import os
import queue
import subprocess
import time
from collections import OrderedDict
from dataclasses import asdict
from pathlib import Path

from PySide6.QtCore import (QAbstractListModel, QModelIndex, QObject, QPoint, QRunnable, QSize, Qt, QThreadPool, QTimer, Signal)
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPainterPath, QPen, QPixmap, QKeySequence, QShortcut
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDateEdit, QDialog, QDoubleSpinBox,
    QFileDialog, QFormLayout, QFrame, QGraphicsPixmapItem, QGraphicsScene, QGraphicsView, QHBoxLayout,
    QLabel, QLayout, QLineEdit, QListView, QMainWindow, QMessageBox, QProgressBar, QPushButton, QScrollArea,
    QSpinBox, QSplitter, QStyledItemDelegate, QTextBrowser, QVBoxLayout, QWidget, QSlider, QButtonGroup,
    QStackedWidget, QSizePolicy)

from .catalog import Filters
from .config import Settings
from .worker import worker_main
from .gallery import PhotoModel
from .smooth_scroll import PhotoGallery
from .date_slider import DateRangeSlider
from .face_widgets import FacePreview, FaceBox, FaceFilterPanel
from .preferences import Preferences
from .video import timestamp_text


STYLE = """
QWidget { font-family: 'Segoe UI'; font-size: 10pt; color: #24323c; }
QMainWindow, QDialog { background: #f4f6f8; }
QFrame#panel { background: white; border: 1px solid #e1e6ea; border-radius: 10px; }
QLabel#title { font-size: 23pt; font-weight: 700; color: #133d38; }
QLabel#muted { color: #74828b; }
QLabel#section { font-weight: 600; color: #233d3a; }
QLineEdit, QComboBox, QDateEdit, QSpinBox, QDoubleSpinBox { background: white; border: 1px solid #d5dfe3; border-radius: 6px; padding: 6px; min-height: 19px; }
QPushButton { background: #fff; border: 1px solid #d5dfe3; border-radius: 6px; padding: 7px 12px; }
QPushButton:hover { background: #eef5f3; border-color: #84b1a9; }
QPushButton:disabled { color: #a5afb4; background: #f1f3f5; }
QPushButton#primary { color: white; background: #177c70; border-color: #177c70; font-weight: 600; }
QPushButton#primary:hover { background: #116459; }
QListView { background: transparent; border: none; outline: 0; }
QListView#photoGallery { background: #f4f6f8; }
QProgressBar { border: 0; background: #e7edee; border-radius: 3px; height: 6px; max-height: 6px; }
QProgressBar::chunk { background: #389c8a; border-radius: 3px; }
QTextBrowser { border: none; background: transparent; }
QSplitter::handle { background: transparent; width: 10px; }
QToolTip { color: #24323c; background: #fff; border: 1px solid #d5dfe3; }
QScrollBar:vertical { background: #edf1f3; width: 10px; border: none; margin: 0; }
QScrollBar::handle:vertical { background: #bfccd0; border-radius: 5px; min-height: 35px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
"""


class Backend(QObject):
    event = Signal(dict)

    def __init__(self, cfg):
        super().__init__()
        context = mp.get_context("spawn")
        self.commands = context.Queue(maxsize=64)
        self.events = context.Queue(maxsize=256)
        self.shutdown = context.Event()
        self.interactive_state = context.Array('q', [0, 0], lock=False)
        self.remote_lifetime = context.Array('d', [time.monotonic(), 1, int(cfg.remote_enabled)], lock=False)
        from .browse_reader import BrowseReader
        self.reader = BrowseReader(cfg, self.event.emit)
        from .library import LibraryReader
        self.library = LibraryReader(cfg, self.event.emit)
        from .duplicates import DuplicateReader
        self.duplicates = DuplicateReader(cfg,self.event.emit)
        self.browse_id = None
        self.process = context.Process(target=worker_main, args=(str(cfg.data_dir), self.commands, self.events, self.shutdown, self.interactive_state, self.remote_lifetime), daemon=False)
        self.process.start()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(80)
        self.dead_reported = False
        from .startup import read_startup
        from threading import Thread
        self.bootstrap = Thread(target=read_startup, args=(cfg, self.event.emit,
            self.reader.enable, self.library.enable), name='catalogue-startup', daemon=True)
        # Connect the window and build its controls before delivering saved data.
        QTimer.singleShot(0, self.bootstrap.start)

    def send(self, **message):
        from .interactive import SEARCH_ACTIONS
        action = message['action']
        if action == 'remote_enabled':
            self.remote_lifetime[2] = int(bool(message['enabled']))
        if action in ('pause','stop'):
            self.remote_lifetime[1] = 0
        elif action in ('resume','scan','check_updates','add_folder','add_folders','retry','video_model','rebuild_videos'):
            self.remote_lifetime[1] = 1
        elif action in ('remote_enabled','local_enabled') and message.get('enabled'):
            self.remote_lifetime[1] = 1
        if action.startswith('library_'):
            self.library.send(message)
            return
        if action in SEARCH_ACTIONS:
            self.interactive_state[0] = message['id']
            self.browse_id = message['id'] if action == 'browse' else None
            self.reader.replace(message if action == 'browse' else None)
            if action == 'browse':
                # Cancel checks in the GPU owner while the list loads separately.
                message = {'action': 'clear_search', 'id': message['id']}
        elif action == 'search_page' and message.get('id') == self.browse_id:
            self.reader.page(message)
            return
        elif action == 'faces':
            self.interactive_state[1] += 1
            message.update(selection_serial=self.interactive_state[1], request_id=self.interactive_state[0])
        try:
            self.commands.put_nowait(message)
        except queue.Full:
            self.event.emit({"type": "trash_error" if action=='trash' else "error", "message": "Очередь занята. Дождитесь текущей операции."})

    def poll(self):
        self.remote_lifetime[0] = time.monotonic()
        for _ in range(100):
            try:
                event = self.events.get_nowait()
                if event['type'] == 'ready':
                    self.reader.enable()
                    self.library.enable()
                if event['type'] in ('ready','index_done','scan_done','trash_done','rotation_changed'):
                    self.duplicates.request()
                self.event.emit(event)
            except queue.Empty:
                break
        if not self.process.is_alive() and not self.dead_reported:
            self.dead_reported = True
            self.event.emit({"type": "fatal", "message": "Фоновый процесс остановился. Результаты сохранены; перезапустите приложение."})

    def close(self):
        self.remote_lifetime[1] = 0
        self.timer.stop()
        self.reader.close()
        self.duplicates.close()
        self.library.close()
        self.shutdown.set()
        # The window closes immediately; the owner process finishes its current file and exits safely.


from .canvas import PhotoDelegate, CanvasGallery, ElideLabel
from .workspace import Workspace


class ZoomView(QGraphicsView):
    zoomed = Signal()

    def wheelEvent(self, event):
        factor = 1.2 if event.angleDelta().y() > 0 else 1 / 1.2
        current = self.transform().m11()
        if 0.05 < current * factor < 12:
            self.scale(factor, factor)
            self.zoomed.emit()
        event.accept()


class PreviewSignals(QObject):
    ready = Signal(int, QImage, str, bool)


class PreviewTask(QRunnable):
    def __init__(self, token, asset, cfg, original, signals):
        super().__init__()
        self.token, self.asset, self.cfg, self.original, self.signals = token, asset, cfg, original, signals

    def run(self):
        from .media import PreviewCache
        try:
            if self.original:
                from .media import open_rgb
                if self.asset.get('media_kind') == 'video':
                    from .video import frame_at
                    image = frame_at(Path(self.asset['path']), self.asset.get('timestamp_ms', 0), max_side=16384)[0]
                else:
                    image = open_rgb(Path(self.asset["path"]), full_resolution=True)
                data = image.tobytes()
                result = QImage(data, image.width, image.height, image.width * 3, QImage.Format_RGB888).copy()
            else:
                path = PreviewCache(self.cfg.data_dir / "previews", self.cfg.preview_budget).get(self.asset)
                result = QImage(str(path))
            self.signals.ready.emit(self.token, result, "", self.original)
        except Exception as exc:
            self.signals.ready.emit(self.token, QImage(), str(exc), self.original)


class Viewer(QDialog):
    personSelected = Signal(str)

    def __init__(self, items, position, cfg, parent=None, backend=None, *, frame_only=False, initial_asset=None):
        super().__init__(parent)
        self.items, self.position, self.cfg = items, position, cfg
        self.backend = backend
        self.asset = None
        self.frame_only = frame_only
        self.playing_video = False
        self.video_pane = None
        self.faces = []
        self.box_owner = parent
        while self.box_owner and not hasattr(self.box_owner, "faceBoxesChanged"):
            self.box_owner = self.box_owner.parentWidget()
        self.show_face_boxes = self.box_owner.show_face_boxes if self.box_owner else Preferences(cfg.data_dir).show_face_boxes
        self.finished_cleanup = False
        self.fit_mode = True
        self.waiting = False
        if backend:
            backend.event.connect(self.on_event)
        if isinstance(items, PhotoModel):
            items.assetsReady.connect(self.assets_ready)
            items.countChanged.connect(self.update_navigation)
        self.load_token = 0
        self.original_loaded = False
        self.pool = QThreadPool.globalInstance()
        from .preview_buffer import PreviewBuffer
        self.preview_buffer = PreviewBuffer(cfg)
        self.preview_buffer.ready.connect(self.buffer_ready)
        self.preview_signals = PreviewSignals()
        self.preview_signals.ready.connect(self.loaded)
        self.setWindowTitle("Просмотр фото и видео")
        self.setWindowFlag(Qt.WindowMaximizeButtonHint, True)
        self.resize(1200, 820)
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        from .icons import symbol_icon
        self.controls = {}
        for name,title,fn in [('previous','Предыдущая · ←',lambda:self.navigate(-1)),
                              ('next','Следующая · →',lambda:self.navigate(1)),
                              ('fit','Вписать в окно',self.fit),('actual','100% · исходный размер',self.actual),
                              ('original','Открыть оригинал',self.open_original)]:
            button = QPushButton()
            button.setIcon(symbol_icon(name));button.setIconSize(QSize(24,24))
            button.setFixedSize(40,36)
            button.setStyleSheet('QPushButton { padding: 4px; }')
            button.setToolTip(title);button.setAccessibleName(title)
            button.clicked.connect(fn)
            top.addWidget(button)
            self.controls[name]=button
        self.label = ElideLabel()
        self.label.setTextFormat(Qt.PlainText)
        top.addWidget(self.label, 1)
        self.live_toggle = QPushButton('◉  LIVE')
        self.live_toggle.setCheckable(True)
        self.live_toggle.setToolTip('Включить движение или показать неподвижный снимок')
        self.live_toggle.clicked.connect(lambda active:self.load(asset=self.asset,still_frame=not active))
        top.addWidget(self.live_toggle)
        if self.box_owner and hasattr(self.box_owner,'show_add_menu'):
            self.add_button = QPushButton(symbol_icon('add_collection'),'В подборку')
            self.add_button.clicked.connect(lambda:self.box_owner.show_add_menu(self.add_button,self.asset) if self.asset else None)
            top.addWidget(self.add_button)
        from .telegram_share import ShareButton
        self.share_button=ShareButton(cfg,lambda:self.asset,self)
        top.addWidget(self.share_button)
        self.face_boxes_check = QCheckBox("Рамки лиц")
        self.face_boxes_check.setChecked(self.show_face_boxes)
        self.face_boxes_check.setToolTip("Скрытые рамки остаются доступными для нажатия на лицо")
        self.face_boxes_check.toggled.connect(self.toggle_face_boxes)
        top.addWidget(self.face_boxes_check)
        if self.box_owner:
            self.box_owner.faceBoxesChanged.connect(self.apply_face_boxes)
        layout.addLayout(top)
        self.media_stack = QStackedWidget()
        # A movie's decoded dimensions and changing controls must never resize
        # the top-level window, including after a move between monitors.
        self.media_stack.setSizePolicy(QSizePolicy.Ignored,QSizePolicy.Ignored)
        layout.addWidget(self.media_stack,1)
        self.image_page = QWidget()
        image_layout = QVBoxLayout(self.image_page)
        image_layout.setContentsMargins(0,0,0,0)
        self.media_stack.addWidget(self.image_page)
        self.scene = QGraphicsScene(self)
        self.view = ZoomView(self.scene)
        self.view.zoomed.connect(self.manual_zoom)
        self.view.setBackgroundBrush(QColor("#17232a"))
        self.view.setDragMode(QGraphicsView.ScrollHandDrag)
        image_layout.addWidget(self.view,1)
        hint_row = QHBoxLayout()
        hint = QLabel("Прокрутка — увеличение · перетаскивание — перемещение · нажатие на лицо — поиск или ещё один пример выбранного человека")
        hint.setObjectName("muted")
        hint.setWordWrap(True)
        hint_row.addWidget(hint,1)
        self.resume_video_button = QPushButton('Воспроизвести видео')
        self.resume_video_button.clicked.connect(lambda:self.load(asset=self.asset))
        self.resume_video_button.hide()
        hint_row.addWidget(self.resume_video_button)
        image_layout.addLayout(hint_row)
        QShortcut(QKeySequence(Qt.Key_Left), self, activated=lambda: self.navigate(-1))
        QShortcut(QKeySequence(Qt.Key_Right), self, activated=lambda: self.navigate(1))
        self.load(asset=initial_asset)

    def load(self, original=False, asset=None, still_frame=False):
        if self.finished_cleanup:
            return
        if self.video_pane:
            self.video_pane.stop()
        # Close a hover menu from the previous file without cancelling the
        # reusable share button or a file already explicitly chosen for sharing.
        self.share_button.hover.stop()
        self.share_button.menu.close()
        self.asset = asset or (self.asset if original else
            self.items.asset(self.position) if isinstance(self.items, PhotoModel) else self.items[self.position])
        self.load_token += 1
        self.original_loaded = False
        self.loading_original = original
        self.faces = []
        live = bool(self.asset and self.asset.get('live_id') and not self.frame_only)
        self.playing_video = bool(self.asset and (self.asset.get('media_kind')=='video' or live)
                                  and not (self.frame_only or still_frame or original))
        self.live_toggle.setVisible(live)
        self.live_toggle.setChecked(live and self.playing_video)
        for name in ('fit','actual'):
            self.controls[name].setEnabled(bool(self.asset) and (not self.playing_video or live and name=='actual'))
        self.controls['original'].setEnabled(bool(self.asset))
        self.face_boxes_check.setEnabled(bool(self.asset) and not self.playing_video)
        self.share_button.setVisible(bool(self.asset))
        self.resume_video_button.setVisible(bool(self.asset and self.asset.get('media_kind')=='video'
                                                and not self.frame_only and not self.playing_video))
        for item in self.scene.items():
            if isinstance(item, FaceBox):
                self.scene.removeItem(item)
        if not self.asset:
            self.waiting = True
            self.label.setText("Загрузка следующей части каталога…")
            self.scene.clear()
            self.media_stack.setCurrentWidget(self.image_page)
            self.update_navigation()
            if isinstance(self.items, PhotoModel):
                self.items.request_page(self.position)
            return
        self.waiting = False
        self.label.setText(self.caption_text())
        self.update_navigation()
        if self.playing_video:
            if self.video_pane is None:
                from .video_player import VideoPane
                self.video_pane = VideoPane(self.cfg,self,self.backend)
                self.video_pane.frameRequested.connect(self.show_video_frame)
                self.video_pane.liveFailed.connect(self.live_failed, Qt.QueuedConnection)
                self.video_pane.assetChanged.connect(self.video_asset_changed)
                self.media_stack.addWidget(self.video_pane)
            self.scene.clear()
            self.media_stack.setCurrentWidget(self.video_pane)
            self.video_pane.load(self.asset)
            self.prefetch()
            return
        self.media_stack.setCurrentWidget(self.image_page)
        if original:
            self.pool.start(PreviewTask(self.load_token, self.asset, self.cfg, True, self.preview_signals), 100)
        else:
            cached = self.preview_buffer.get(self.asset)
            if cached is not None:
                self.loaded(self.load_token, cached, '', False)
            elif isinstance(self.items, PhotoModel):
                thumbnail = self.items.cache.get(str(self.asset.get('thumbnail') or ''))
                if thumbnail is not None:
                    self.scene.clear()
                    self.scene.addPixmap(thumbnail)
                    self.scene.setSceneRect(0,0,thumbnail.width(),thumbnail.height())
                    self.fit()
            self.prefetch()
        if self.backend:
            self.backend.send(action="faces", asset_id=self.asset["id"], unit_id=self.asset.get('unit_id'))

    def live_failed(self,asset_id,token):
        if (not self.finished_cleanup and self.playing_video and self.asset and self.asset.get('live_id')==asset_id
                and self.video_pane.generation==token):
            self.load(asset=self.asset,still_frame=True)
            self.label.setText(self.caption_text()+' · движение недоступно')

    def show_video_frame(self):
        if self.video_pane and self.asset:
            self.load(asset=self.video_pane.asset,still_frame=True)

    def video_asset_changed(self,asset):
        if not self.finished_cleanup and self.playing_video:
            self.asset = asset
            self.label.setText(self.caption_text())

    def more_moments(self):
        if not self.finished_cleanup and self.playing_video and self.video_pane:
            self.video_pane.more_moments()

    def assets_ready(self, start, end):
        if self.waiting:
            # An earlier request may have occupied every bounded page slot.
            # Any arrival frees a slot for the page the viewer is waiting for.
            self.load()
        elif not self.finished_cleanup and self.asset:
            self.prefetch()

    def prefetch(self):
        count = self.items.rowCount() if isinstance(self.items, PhotoModel) else len(self.items)
        neighbours = []
        for row in [*range(self.position+1, min(count, self.position+6)), *range(self.position-1,max(-1,self.position-6),-1)]:
            asset = self.items.asset(row) if isinstance(self.items, PhotoModel) else self.items[row]
            if asset and asset.get('media_kind')!='video':
                neighbours.append(asset)
        self.preview_buffer.prepare(None if self.playing_video else self.asset, neighbours)
        if isinstance(self.items, PhotoModel) and self.position+5 >= count and self.items.canFetchMore():
            self.items.fetchMore()

    def buffer_ready(self, key, image, error):
        from .preview_buffer import preview_key
        if not self.finished_cleanup and not self.playing_video and not self.loading_original and self.asset and preview_key(self.asset) == key:
            self.loaded(self.load_token, image, error, False)

    def on_event(self, event):
        if event["type"] == "face_list" and not self.playing_video and self.asset and (event["asset_id"], event["version"]) == (self.asset["id"], self.asset["version"]):
            if event.get('unit_id') != self.asset.get('unit_id'):
                return
            self.faces = event["faces"]
            self.draw_faces()

    def draw_faces(self):
        for item in self.scene.items():
            if isinstance(item, FaceBox):
                self.scene.removeItem(item)
        if not any(isinstance(item, QGraphicsPixmapItem) for item in self.scene.items()):
            return
        rect = self.scene.sceneRect()
        for face in self.faces:
            self.scene.addItem(FaceBox(face, rect.width(), rect.height(), self.choose_person, self.show_face_boxes))

    def toggle_face_boxes(self, visible):
        if self.box_owner:
            self.box_owner.set_face_boxes(visible)
        else:
            self.apply_face_boxes(visible)

    def apply_face_boxes(self, visible):
        self.show_face_boxes = visible
        self.face_boxes_check.blockSignals(True)
        self.face_boxes_check.setChecked(visible)
        self.face_boxes_check.blockSignals(False)
        for item in self.scene.items():
            if isinstance(item, FaceBox):
                item.setShowBoxes(visible)

    def choose_person(self, face_id):
        self.accept()
        self.personSelected.emit(face_id)

    def loaded(self, token, image, error, original):
        if token != self.load_token or self.finished_cleanup or self.playing_video:
            return
        if error:
            self.label.setText(f"Оригинал недоступен: {error}")
            return
        self.original_loaded = original
        self.scene.clear()
        self.label.setText(self.caption_text())
        self.scene.addPixmap(QPixmap.fromImage(image))
        self.scene.setSceneRect(0, 0, image.width(), image.height())
        self.draw_faces()
        if original:
            self.view.resetTransform()
        else:
            self.fit()

    def navigate(self, step):
        if self.finished_cleanup or (self.waiting and step>0):
            return
        position = self.position + step
        count = self.items.known_total if isinstance(self.items, PhotoModel) else len(self.items)
        more = isinstance(self.items,PhotoModel) and position==self.items.rowCount() and self.items.has_more
        if 0 <= position < count or more:
            self.position = position
            self.load()

    def update_navigation(self):
        if not hasattr(self,'controls'):
            return
        count = self.items.known_total if isinstance(self.items,PhotoModel) else len(self.items)
        more = isinstance(self.items,PhotoModel) and self.items.has_more
        self.controls['previous'].setEnabled(self.position>0)
        self.controls['next'].setEnabled(not self.waiting and (self.position+1<count or more))

    def caption_text(self):
        from datetime import datetime
        try:
            date=datetime.fromisoformat(self.asset.get('captured_at') or '').strftime('%d.%m.%Y %H:%M:%S')
        except (ValueError,TypeError):
            date='Дата неизвестна'
        text=f"{self.position + 1} · {self.asset['filename']} · {date}"
        if self.asset.get('live_id'):
            text+=' · Live Photo'
        elif self.asset.get('media_kind')=='video':
            text+=' · видео' if self.playing_video else ' · кадр '+timestamp_text(self.asset.get('timestamp_ms'))
        return text

    def fit(self):
        self.fit_mode = True
        self.view.fitInView(self.scene.sceneRect(), Qt.KeepAspectRatio)

    def manual_zoom(self):
        self.fit_mode = False

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Wait for the layout to resize the viewport; manual zoom stays intact.
        if hasattr(self, "view") and self.fit_mode:
            QTimer.singleShot(0, self.refit)

    def refit(self):
        if self.fit_mode and not self.finished_cleanup and not self.scene.sceneRect().isEmpty():
            self.fit()

    def actual(self):
        self.fit_mode = False
        if self.original_loaded:
            self.view.resetTransform()
        else:
            self.load(original=True)

    def open_original(self):
        if not self.asset:
            return
        try:
            open_file(self.asset["path"])
        except OSError as exc:
            self.label.setText(str(exc))

    def done(self, result):
        self.share_button.cancel()
        if self.video_pane:
            self.video_pane.stop()
        if not self.finished_cleanup:
            self.finished_cleanup = True
            self.preview_buffer.close()
            if self.backend:
                self.backend.event.disconnect(self.on_event)
            if isinstance(self.items, PhotoModel):
                self.items.assetsReady.disconnect(self.assets_ready)
                self.items.countChanged.disconnect(self.update_navigation)
            if self.box_owner:
                self.box_owner.faceBoxesChanged.disconnect(self.apply_face_boxes)
        super().done(result)


def open_file(path):
    if not Path(path).is_file():
        raise FileNotFoundError("Оригинал недоступен. Подключите диск с архивом.")
    os.startfile(path)


class MainWindow(Workspace, QMainWindow):
    faceBoxesChanged = Signal(bool)

    def __init__(self, cfg: Settings, backend=None):
        super().__init__()
        self.cfg = cfg
        self.preferences = Preferences(cfg.data_dir)
        self.workspace_init()
        self.show_face_boxes = self.preferences.show_face_boxes
        self.face_examples = OrderedDict((key, {"id": key}) for key in self.preferences.face_ids)
        self.face_rejected = self.preferences.rejected_faces - set(self.face_examples) if self.face_examples else set()
        self.face_skipped = set()
        self.face_cache = OrderedDict()
        self.face_picking = False
        self.invalid_faces = set()
        self.backend = backend or Backend(cfg)
        self.backend.event.connect(self.on_event)
        self.request_id = 0
        self.view_id = 0
        self.reference = None
        self.reference_unit = None
        self.mode = "browse"
        self.loading = False
        self.conditions = []
        self.offset = 0
        self.total = 0
        self.page_total = 0
        self.paused = True
        self.semantic = False
        self.selected_asset = None
        self.orientation_stats = {}
        self.last_metadata_count = -1
        self.result_metadata_count = -1
        self.latest_stats = {}
        self._live_status_received = False
        self.source_inventory = {'phase': 'idle', 'total': None, 'counts': {},
                                 'root': str(cfg.root), 'includes': list(cfg.includes)}
        self.setWindowTitle("FotoArchive — личная фототека")
        self.resize(1480, 940)
        self.setMinimumSize(1060, 680)
        from .studio import StudioBackground
        central = StudioBackground()
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0,0,0,0)
        outer.setSpacing(0)
        self.build_header(outer)
        self.message = ElideLabel("Поиск по смыслу, описаниям и лицам")
        self.message.setObjectName("muted")
        self.message.setTextFormat(Qt.PlainText)
        self.face_panel = FaceFilterPanel()
        self.face_panel.clearRequested.connect(self.clear_person)
        self.face_panel.removeExample.connect(self.remove_face_example)
        self.face_panel.browseRequested.connect(self.toggle_face_picker)
        self.face_panel.refineRequested.connect(self.refine_person)
        outer.addWidget(self.face_panel)
        self.splitter = QSplitter()
        outer.addWidget(self.splitter, 1)
        self.build_filters()
        self.build_gallery()
        self.build_details()
        self.splitter.setSizes([244, 850, 330])
        main_outer = outer
        from .processing_drawer import ProcessingDrawer
        self.processing_panel = ProcessingDrawer()
        processing_content = QWidget()
        self.processing_panel.setWidget(processing_content)
        main_outer.addWidget(self.processing_panel)
        outer = QVBoxLayout(processing_content)
        outer.setSizeConstraint(QLayout.SetMinimumSize)
        outer.setContentsMargins(0,0,0,0)
        footer = QHBoxLayout()
        self.pipeline_label = QLabel('')
        self.pipeline_label.setObjectName('muted')
        self.pipeline_label.setWordWrap(True)
        outer.addWidget(self.pipeline_label)
        from .remote_panel import RemotePanel
        self.remote_panel = RemotePanel(cfg,self.backend)
        outer.addWidget(self.remote_panel)
        source_row = QHBoxLayout()
        self.source_label = QLabel('Открываю сохранённый каталог…')
        self.source_label.setObjectName('muted')
        self.source_label.setWordWrap(True)
        self.source_label.setTextFormat(Qt.PlainText)
        source_row.addWidget(self.source_label, 1)
        self.check_updates_button = QPushButton('Проверить обновления')
        self.check_updates_button.setToolTip(
            'Проверить изменения в фототеке, а не обновления программы.\n'
            'Просмотреть все подключённые папки и подпапки: добавить новые фото и видео, '
            'обновить изменённые и убрать из каталога удалённые файлы.\n'
            'Неизменённые файлы не обрабатываются заново. Оригиналы не изменяются. '
            'Если диск или папка недоступны, их записи сохраняются.\n'
            'При запуске приложения эта проверка не выполняется.')
        self.check_updates_button.clicked.connect(self.check_updates)
        source_row.addWidget(self.check_updates_button)
        source_details = QPushButton('Состав каталога')
        source_details.clicked.connect(self.show_source_details)
        source_row.addWidget(source_details)
        outer.addLayout(source_row)
        self.updates_label = QLabel()
        self.updates_label.setTextFormat(Qt.PlainText)
        self.updates_label.setWordWrap(True)
        self.updates_label.setObjectName('muted')
        self.updates_label.hide()
        outer.addWidget(self.updates_label)
        self.stage_label = ElideLabel("Каталог готов")
        self.stage_label.setTextFormat(Qt.PlainText)
        footer.addWidget(self.stage_label, 1)
        self.error_button = QPushButton("Ошибки: 0")
        self.error_button.clicked.connect(lambda: self.backend.send(action="errors"))
        footer.addWidget(self.error_button)
        self.pause_button = QPushButton("Продолжить индексацию")
        self.pause_button.clicked.connect(self.toggle_pause)
        footer.addWidget(self.pause_button)
        outer.addLayout(footer)
        self.progress_bars = {}
        progress_row = QHBoxLayout()
        for key, label in [("metadata", "Каталог"), ("embeddings", "Поиск"), ("captions", "Описания"), ("faces", "Лица"), ("locations", "Места")]:
            box = QVBoxLayout()
            text = QLabel(label)
            text.setObjectName("muted")
            bar = QProgressBar()
            bar.setTextVisible(False)
            box.addWidget(text)
            box.addWidget(bar)
            progress_row.addLayout(box)
            self.progress_bars[key] = (text, bar, label)
        outer.addLayout(progress_row)
        tools = QFrame()
        tools.setObjectName('galleryTools')
        compact_footer = QHBoxLayout(tools)
        compact_footer.setContentsMargins(6,1,6,1)
        compact_footer.setSpacing(5)
        self.compact_status = ElideLabel('Открываю каталог…')
        self.compact_status.setObjectName('muted')
        self.processing_toggle = QPushButton('Обработка ▾')
        self.processing_toggle.setCheckable(True)
        compact_footer.addWidget(self.processing_toggle)
        compact_footer.addWidget(self.compact_status,3)
        compact_footer.addWidget(self.message,2)
        compact_footer.addLayout(self.gallery_tools)
        main_outer.addWidget(tools)
        self.install_workspace()
        self.update_face_panel()
        self.rotation_refresh = QTimer(self)
        self.rotation_refresh.setSingleShot(True)
        self.rotation_refresh.timeout.connect(self.search)
        if self.reference or self.search_box.text().strip():
            self.search()
        elif self.face_examples and not self.preferences.values.get('browser_state'):
            self.activate_person_search()
        else:
            self.backend.send(action="browse", id=self.request_id, filters=self.filters(),presentation=self.presentation_options(),
                              **({'refresh_anchor':self._pending_anchor} if self._pending_anchor else {}))
            self._pending_anchor = None

    def build_filters(self):
        panel = QFrame()
        self.sidebar = panel
        panel.setObjectName("rail")
        panel.setMinimumWidth(252)
        panel.setMaximumWidth(360)
        layout = QVBoxLayout(panel)
        self.sidebar_layout = layout
        layout.setContentsMargins(9,6,9,5)
        layout.setSpacing(2)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        content = QWidget()
        form = QVBoxLayout(content)
        form.setContentsMargins(3,3,5,4)
        form.setSpacing(4)
        content.setObjectName('inlineFilters')
        scroll.setObjectName('filterScroll')
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.folder_combo = QComboBox()
        self.folder_combo.addItem("Все выбранные папки", "")
        self.folder_combo.setParent(panel)
        self.folder_combo.hide()
        self.media_combo = QComboBox()
        for label, value in [('Фото и видео', ''), ('Только фото', 'photo'), ('Только видео', 'video')]:
            self.media_combo.addItem(label, value)
        self.media_combo.setParent(panel)
        self.media_combo.hide()
        self.media_combo.currentIndexChanged.connect(lambda _:self.search() if not self._restoring_controls else None)
        self.date_enabled = QCheckBox("Дата съёмки")
        self.date_enabled.setToolTip("Ограничить период по дате съёмки из метаданных")
        date_title = QHBoxLayout()
        date_title.addWidget(self.date_enabled)
        date_title.addStretch()
        self.unknown = QCheckBox("Без даты")
        self.unknown.setToolTip("Только файлы без известной даты съёмки")
        date_title.addWidget(self.unknown)
        form.addLayout(date_title)
        from PySide6.QtCore import QDate
        self.date_from = QDateEdit(QDate(2003, 1, 1))
        self.date_to = QDateEdit(QDate(2003, 12, 31))
        for item in (self.date_from, self.date_to):
            item.setCalendarPopup(True)
            item.setDisplayFormat("dd.MM.yyyy")
        self.date_slider = DateRangeSlider()
        self.date_slider.rangeChanged.connect(self.slider_dates)
        self.date_slider.rangeCommitted.connect(self.commit_dates)
        self.date_from.dateChanged.connect(self.edit_dates)
        self.date_to.dateChanged.connect(self.edit_dates)
        form.addWidget(self.date_slider)
        self.date_slider.setMaximumHeight(52)
        dates = QHBoxLayout()
        dates.setSpacing(3)
        for field,title in ((self.date_from,'Начало периода'),(self.date_to,'Конец периода')):
            field.setAccessibleName(title)
            field.setToolTip(title)
            field.setMinimumWidth(86)
            field.setSizePolicy(QSizePolicy.Ignored,QSizePolicy.Fixed)
            dates.addWidget(field,1)
        form.addLayout(dates)
        self.slider_dates(self.date_slider.lower, self.date_slider.upper)
        self.unknown.toggled.connect(lambda checked: self.date_enabled.setChecked(False) if checked else None)
        self.date_enabled.toggled.connect(lambda checked: self.unknown.setChecked(False) if checked else None)
        self.format_combo = QComboBox()
        self.format_combo.addItem("Все форматы", "")
        self.camera_combo = QComboBox()
        self.camera_combo.addItem("Все камеры", "")
        for combo,title in ((self.format_combo,'Формат'),(self.camera_combo,'Камера')):
            combo.setAccessibleName(title)
            combo.setMinimumWidth(80)
            combo.setSizePolicy(QSizePolicy.Ignored,QSizePolicy.Fixed)
            form.addWidget(combo)
        form.addWidget(self.complex_check)
        commands = QHBoxLayout()
        apply = QPushButton("Применить")
        apply.setObjectName("primary")
        apply.clicked.connect(self.search)
        commands.addWidget(apply)
        reset = QPushButton("Сбросить")
        reset.setToolTip("Сбросить фильтры, включая папку и тип файлов")
        reset.clicked.connect(self.reset_filters)
        commands.addWidget(reset)
        form.addLayout(commands)
        form.addStretch()
        scroll.setWidget(content)
        self.filter_page = scroll
        scroll.setMinimumHeight(116)
        scroll.setMaximumHeight(246)
        self.splitter.addWidget(panel)

    def build_gallery(self):
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(6,1,4,0)
        layout.setSpacing(1)
        controls = QHBoxLayout()
        controls.setContentsMargins(3,0,0,0)
        controls.setSpacing(3)
        heading = QHBoxLayout()
        heading.setSpacing(8)
        self.breadcrumbs = ElideLabel('Весь архив')
        self.breadcrumbs.setObjectName('heading')
        self.breadcrumbs.setFixedHeight(24)
        heading.addWidget(self.breadcrumbs,2)
        self.result_label = ElideLabel('Фотографии')
        self.result_label.setObjectName('muted')
        self.result_label.setFixedHeight(22)
        heading.addWidget(self.result_label,3)
        controls.addLayout(heading,1)
        group = QFrame()
        group.setObjectName('segments')
        media = QHBoxLayout(group)
        media.setContentsMargins(2,1,2,1)
        media.setSpacing(1)
        controls.addWidget(group,0,Qt.AlignVCenter)
        self.media_buttons = {}
        self.media_group = QButtonGroup(self)
        for number,(key,label) in enumerate([('','Все'),('photo','Фото'),('video','Видео')]):
            button = QPushButton(label)
            button.setCheckable(True)
            button.clicked.connect(lambda checked=False,n=number:self.media_combo.setCurrentIndex(n))
            self.media_group.addButton(button)
            self.media_buttons[key] = button
            media.addWidget(button)
        self.sort_combo = QComboBox()
        for label,key in [('По дате · сначала новые','newest'),('По дате · сначала старые','oldest'),('По релевантности','relevance'),('По имени','name'),('По добавлению','added')]:
            self.sort_combo.addItem(label,key)
        self.sort_combo.setParent(body)
        self.sort_combo.hide()
        controls.addWidget(self.sort_menu_button())
        self.stacks_check = QPushButton('Стопки')
        self.stacks_check.setCheckable(True)
        self.stacks_check.setToolTip('Версии и серии показываются одной обложкой. Каждый кадр участвует в поиске.')
        self.map_toggle = self.icon_button('place','Карта',True)
        controls.addWidget(self.map_toggle)
        layout.addLayout(controls)
        chip_scroll = QScrollArea()
        chip_scroll.setWidgetResizable(True)
        chip_scroll.setFrameShape(QFrame.NoFrame)
        chip_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        chip_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        chip_scroll.setObjectName('activeFilters')
        chip_scroll.setFixedHeight(30)
        self.chips_panel = chip_scroll
        chip_contents = QWidget()
        self.chips_layout = QHBoxLayout(chip_contents)
        self.chips_layout.setContentsMargins(0,0,0,0)
        chip_scroll.setWidget(chip_contents)
        layout.addWidget(chip_scroll)
        top = QHBoxLayout()
        top.addStretch()
        self.selection_tools(top)
        self.refresh_results_button = QPushButton("Показать новые фото")
        self.refresh_results_button.setToolTip("Показать актуальный список с текущими фильтрами. Сканирование папок не запускается.")
        self.refresh_results_button.clicked.connect(self.search)
        policy = self.refresh_results_button.sizePolicy()
        policy.setRetainSizeWhenHidden(False)
        self.refresh_results_button.setSizePolicy(policy)
        self.refresh_results_button.hide()
        top.addWidget(self.refresh_results_button)
        self.verdict_combo = QComboBox()
        for title, value in [("Все кандидаты", ""), ("Подходят", "yes"), ("Неясно", "uncertain"), ("Не подходят", "no"), ("Ещё не проверены", "pending")]:
            self.verdict_combo.addItem(title, value)
        self.verdict_combo.currentIndexChanged.connect(self.change_verdict)
        self.verdict_combo.setVisible(False)
        top.addWidget(self.verdict_combo)
        layout.addLayout(top)
        period = self.gallery_tools = QHBoxLayout()
        period.setSpacing(3)
        self.month_header = ElideLabel('')
        self.month_header.setObjectName('section')
        self.month_header.setFixedWidth(118)
        period.addWidget(self.month_header,1)
        self.timeline_combo = QComboBox()
        self.timeline_combo.addItem('Перейти к дате…','')
        self.timeline_combo.setMaximumWidth(162)
        self.timeline_combo.setMinimumWidth(42)
        period.addWidget(self.timeline_combo)
        period.addWidget(self.bin_button)
        period.addWidget(self.stacks_check)
        self.layout_combo = QComboBox()
        self.layout_combo.addItems(['Плотно','Пропорции','Целиком','Мозаика'])
        self.layout_combo.setToolTip('Целиком — одинаковые ячейки без обрезки кадра')
        self.layout_combo.setParent(body)
        self.layout_combo.hide()
        from .icons import symbol_icon
        self.layout_button = QPushButton(symbol_icon('mosaic'),'')
        self.layout_button.setAccessibleName('Компоновка миниатюр')
        period.addWidget(self.layout_button)
        self.zoom_less = self.icon_button('minus','Уменьшить миниатюры')
        period.addWidget(self.zoom_less)
        self.thumbnail_size = QSlider(Qt.Horizontal)
        self.thumbnail_size.setRange(120,420)
        self.thumbnail_size.setValue(220)
        self.thumbnail_size.setFixedWidth(100)
        self.thumbnail_size.setToolTip('Размер миниатюр · Ctrl + колесо')
        period.addWidget(self.thumbnail_size)
        self.zoom_more = self.icon_button('plus','Увеличить миниатюры')
        period.addWidget(self.zoom_more)
        for ctrl,delta in [(self.zoom_less,-24),(self.zoom_more,24)]:
            ctrl.clicked.connect(lambda checked=False,d=delta:self.thumbnail_size.setValue(self.thumbnail_size.value()+d))
        self.map_panel = QWidget()
        map_layout = QVBoxLayout(self.map_panel)
        map_layout.setContentsMargins(0,0,0,0)
        from .map_view import MapView
        self.map_widget = MapView(data_dir=self.cfg.data_dir)
        map_layout.addWidget(self.map_widget,1)
        self.map_status = QLabel()
        self.map_status.setObjectName('muted');self.map_status.hide()
        self.map_status.setWordWrap(True)
        self.map_retry=QPushButton('Повторить загрузку');self.map_retry.hide()
        self.map_retry.clicked.connect(self.map_widget.retry)
        self.map_widget.mapStatus.connect(self.update_map_status)
        map_status_layout=QHBoxLayout()
        map_status_layout.addWidget(self.map_status,1);map_status_layout.addWidget(self.map_retry)
        map_layout.addLayout(map_status_layout)
        map_legend = QLabel('● Из файла  ·  синий — вручную  ·  фиолетовый — смешанная группа. Догадки модели на карту не наносятся.')
        map_legend.setObjectName('muted')
        map_legend.setWordWrap(True)
        map_layout.addWidget(map_legend)
        map_actions = QHBoxLayout()
        self.map_follow = QCheckBox('В пределах карты')
        self.map_follow.setToolTip('Обновлять каталог при перемещении и изменении масштаба карты')
        self.map_follow.clicked.connect(lambda on:self.map_settled() if on else self.select_map_bounds(''))
        map_actions.addWidget(self.map_follow)
        for label,callback in [('Зафиксировать',lambda:self.select_map_bounds(self.map_widget.visible_bounds())),
                               ('Снять область',lambda:self.select_map_bounds('')),('К снимкам',self.map_widget.fit_points),('Весь мир',self.map_widget.reset)]:
            button = QPushButton(label)
            if label == 'Зафиксировать':
                button.setToolTip('Искать в этой области даже после перемещения карты')
            button.clicked.connect(callback)
            map_actions.addWidget(button)
        map_layout.addLayout(map_actions)
        self.canvas_splitter=QSplitter(Qt.Vertical)
        self.canvas_splitter.setChildrenCollapsible(False)
        self.canvas_splitter.setHandleWidth(8)
        self.canvas_splitter.setStyleSheet('QSplitter::handle:vertical { background: #b9cbc7; border-radius: 3px; height: 8px; }')
        self.canvas_splitter.addWidget(self.map_panel)
        self.canvas_splitter.splitterMoved.connect(self.remember_map_height)
        self.map_panel.hide()
        self.conditions_label = QLabel()
        self.conditions_label.setWordWrap(True)
        self.conditions_label.setTextFormat(Qt.PlainText)
        self.conditions_label.setVisible(False)
        layout.addWidget(self.conditions_label)
        self.model = PhotoModel()
        self.gallery = CanvasGallery()
        self.gallery.setObjectName("photoGallery")
        self.gallery.setViewMode(QListView.IconMode)
        self.gallery.setResizeMode(QListView.Adjust)
        self.gallery.setMovement(QListView.Static)
        self.gallery.setUniformItemSizes(True)
        self.gallery.setLayoutMode(QListView.Batched)
        self.gallery.setBatchSize(100)
        self.gallery.setVerticalScrollMode(QListView.ScrollPerPixel)
        self.gallery.setWrapping(True)
        self.gallery.setSpacing(0)
        self.gallery.setModel(self.model)
        self.model.pageRequested.connect(self.request_page)
        self.model.countChanged.connect(self.show_items)
        self.model.assetsReady.connect(self.assets_ready)
        self.model.visualsReady.connect(self.gallery.viewport().update)
        self.gallery.verticalScrollBar().valueChanged.connect(self.scroll_more)
        self.delegate = PhotoDelegate(self.gallery)
        self.gallery.setItemDelegate(self.delegate)
        self.gallery.selectionModel().currentChanged.connect(self.select_photo)
        self.gallery.doubleClicked.connect(self.view_photo)
        open_shortcut = QShortcut(QKeySequence('Return'),self.gallery,activated=lambda:self.view_photo(self.gallery.currentIndex()))
        open_shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        self.mode_pages = QStackedWidget()
        self.mode_pages.addWidget(self.gallery)
        self.canvas_splitter.addWidget(self.mode_pages)
        self.canvas_splitter.setStretchFactor(1,1)
        layout.addWidget(self.canvas_splitter, 1)
        self.empty_label = QLabel("Здесь появятся фотографии. Нажмите «Добавить папки», чтобы начать.")
        self.empty_label.setWordWrap(True)
        self.empty_label.setAlignment(Qt.AlignCenter)
        self.empty_label.setObjectName("muted")
        layout.addWidget(self.empty_label)
        self.empty_actions = QWidget()
        self.empty_actions_layout = QHBoxLayout(self.empty_actions)
        self.empty_actions_layout.setContentsMargins(0,0,0,0)
        layout.addWidget(self.empty_actions)
        self.empty_actions.hide()
        bottom = QHBoxLayout()
        bottom.addStretch()
        self.more_button = QPushButton("Проверить ещё 40")
        self.more_button.clicked.connect(self.verify_more)
        self.more_button.setVisible(False)
        bottom.addWidget(self.more_button)
        self.cancel_button = QPushButton("Остановить проверку")
        self.cancel_button.clicked.connect(self.cancel_check)
        self.cancel_button.setVisible(False)
        bottom.addWidget(self.cancel_button)
        layout.addLayout(bottom)
        self.splitter.addWidget(body)

    def build_details(self):
        panel = QFrame()
        self.details_panel = panel
        panel.setObjectName("info")
        panel.setMinimumWidth(260)
        panel.setMaximumWidth(430)
        outer = QVBoxLayout(panel)
        label = QLabel("Сведения")
        label.setObjectName("section")
        title = QHBoxLayout()
        title.addWidget(label,1)
        from .icons import symbol_icon
        self.pin_details = QPushButton(symbol_icon('pin'),'Закрепить')
        self.pin_details.setCheckable(True)
        self.pin_details.setToolTip('Оставлять сведения справа при смене снимка и режима')
        title.addWidget(self.pin_details)
        close = QPushButton('×')
        close.setAccessibleName('Скрыть сведения')
        close.clicked.connect(lambda:self.details_toggle.setChecked(False))
        title.addWidget(close)
        outer.addLayout(title)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setStyleSheet("QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; }")
        self.details_scroll = scroll
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 4, 0)
        layout.setSizeConstraint(QLayout.SetMinimumSize)
        scroll.setWidget(content)
        outer.addWidget(scroll, 1)
        self.detail_image = FacePreview()
        self.detail_image.setShowBoxes(self.show_face_boxes)
        self.detail_image.personSelected.connect(self.find_person)
        layout.addWidget(self.detail_image)
        self.face_boxes_check = QCheckBox("Показывать рамки лиц")
        self.face_boxes_check.setChecked(self.show_face_boxes)
        self.face_boxes_check.setToolTip("Рамки можно скрыть; нажатия на лица продолжат работать.")
        self.face_boxes_check.toggled.connect(self.set_face_boxes)
        layout.addWidget(self.face_boxes_check)
        self.face_hint = QLabel("Нажмите на лицо для поиска. Это работает и со скрытыми рамками.")
        self.face_hint.setWordWrap(True)
        self.face_hint.setObjectName("muted")
        layout.addWidget(self.face_hint)
        self.details = QLabel()
        self.details.setTextFormat(Qt.RichText)
        self.details.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.details.setWordWrap(True)
        self.details.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.details.setText("<p style='color:#82909a'>Выберите фотографию, чтобы увидеть дату съёмки, сведения и описание.</p>")
        layout.addWidget(self.details, 1)
        actions = QHBoxLayout()
        for icon,title,callback in [('search','Найти похожие',self.similar),
                ('fit','Открыть просмотр', lambda: self.view_photo(self.gallery.currentIndex())),
                ('original','Открыть оригинал',self.external_open),('folder','Показать в Проводнике',self.reveal),
                ('place','Указать место…',self.assign_place)]:
            button = self.icon_button(icon,title)
            button.clicked.connect(callback)
            actions.addWidget(button)
        outer.addLayout(actions)
        self.splitter.addWidget(panel)

    def slider_dates(self, lower, upper):
        from datetime import date
        from PySide6.QtCore import QDate
        for widget, value in ((self.date_from, lower), (self.date_to, upper)):
            value = date.fromordinal(value)
            widget.blockSignals(True)
            widget.setDate(QDate(value.year, value.month, value.day))
            widget.blockSignals(False)

    def edit_dates(self):
        from datetime import date
        lower = date.fromisoformat(self.date_from.date().toString("yyyy-MM-dd")).toordinal()
        upper = date.fromisoformat(self.date_to.date().toString("yyyy-MM-dd")).toordinal()
        self.date_slider.setRange(lower, max(lower, upper))
        self.slider_dates(self.date_slider.lower, self.date_slider.upper)
        self.date_enabled.setChecked(True)

    def commit_dates(self):
        full = (self.date_slider.lower,self.date_slider.upper)==(self.date_slider.minimum,self.date_slider.maximum)
        self.unknown.setChecked(False)
        self.date_enabled.setChecked(not full)
        self.search()

    def filters(self):
        return asdict(Filters(folder=self.folder_combo.currentData() or "", media_kind=self.media_combo.currentData() or '',
            collection_id=self.collection_id,
            date_from=self.date_from.date().toString("yyyy-MM-dd") if self.date_enabled.isChecked() else "",
            date_to=self.date_to.date().toString("yyyy-MM-dd") if self.date_enabled.isChecked() else "",
            unknown_date=self.unknown.isChecked(), extension=self.format_combo.currentData() or "",
            camera=self.camera_combo.currentData() or "",
            include_subfolders=self.subfolders.isChecked() if hasattr(self,'subfolders') else True,
            place=self.place_query.text().strip() if hasattr(self,'place_query') else '',geo_bounds=self.geo_bounds,
            has_gps=self.gps_check.isChecked() if hasattr(self,'gps_check') else False))

    def start_ranked_search(self):
        if self.search_box.text().strip() or (self.reference and self.reference[0]=='similar'):
            old = self.sort_combo.blockSignals(True)
            self.sort_combo.setCurrentIndex(self.sort_combo.findData('relevance'))
            self.sort_combo.blockSignals(old)
        self.search()

    def search(self, preserve_position=False):
        if self._restoring_controls:
            return
        anchor = self.before_workspace_search(preserve_position)
        self.gallery.stop_hover()
        self.request_id += 1
        if not self._stack_change or self._stack_change['request_id'] != self.request_id:
            self._stack_change = None
            self.gallery.stop_stack_transition()
        self.view_id = 0
        self.loading = True
        if not self.model.rowCount():
            self.show_items()
        self.refresh_results_button.hide()
        self.more_button.setEnabled(False)
        self.cancel_button.setVisible(False)
        query = self.search_box.text().strip()
        self.message.setText("Ищу фотографии…" if query or self.reference else "Обновляю список…")
        action = "search" if query else "browse"
        extra = {}
        if not query and not self.reference and self.sort_combo.currentData() == 'relevance':
            old = self.sort_combo.blockSignals(True)
            self.sort_combo.setCurrentIndex(0)
            self.sort_combo.blockSignals(old)
        if self.reference:
            action, key, value = self.reference
            extra[key] = value
        if action == "face_search":
            extra["excluded_faces"] = sorted(self.face_rejected)
            if self.selected_people:
                extra['people'] = [{k:p[k] for k in ('id','name','examples','rejected')} for p in self.selected_people]
                if len(extra['people'])==1:
                    extra['people'][0].update(examples=list(self.face_examples),rejected=sorted(self.face_rejected))
                extra['people_mode'] = self.people_mode
        if action == 'similar':
            extra['unit_id'] = self.reference_unit
        self.backend.send(action=action, id=self.request_id, query=query,
                          filters=self.filters(), complex=self.complex_check.isChecked(),
                          presentation=self.presentation_options(),
                          **({'refresh_anchor': anchor} if anchor else {}), **extra)

    def check_updates(self):
        self.show_library_check({'phase': 'queued'})
        self.backend.send(action='check_updates')

    def show_library_check(self, check, paused=False):
        if not check:
            return
        phase = check.get('phase')
        active = phase in ('queued', 'checking', 'reconciling')
        self.check_updates_button.setEnabled(not active)
        self.check_updates_button.setText('Проверка обновлений…' if active else 'Проверить обновления')
        counts = (f"новых: {check.get('added', 0):,} · изменённых: {check.get('changed', 0):,}"
                  f" · возвращённых: {check.get('restored', 0):,}").replace(',', ' ')
        if phase == 'queued':
            text = 'Проверка обновлений поставлена в очередь.'
        elif phase == 'complete':
            text = f"Проверка завершена · {counts} · удалено из каталога: {check.get('removed', 0):,}".replace(',', ' ')
        elif phase == 'error':
            text = 'Проверка не завершена: ' + check.get('error', '') + ' Повторите её после восстановления доступа.'
        else:
            text = ('Проверка на паузе' if paused else 'Проверяю отсутствующие файлы' if phase == 'reconciling'
                    else f"Проверено файлов: {check.get('checked', 0):,}".replace(',', ' ')) + ' · ' + counts
        self.updates_label.setText(text)
        self.updates_label.setToolTip(check.get('folder', ''))
        self.updates_label.show()

    def restore_gallery_position(self, restore, request_id, attempt=0):
        if request_id != self.request_id or not self.model.rowCount():
            return
        if self.active_view==2:
            self.culling.film.scrollTo(self.gallery.currentIndex(),QListView.PositionAtCenter)
            self._stack_change = None
            return
        row = min(restore['row'], self.model.rowCount() - 1)
        # In a batched QListView the anchor can already have a rectangle while
        # the scroll range still covers only the first batch. Wait for the last
        # row as well; otherwise the scrollbar clamps and the next batch jumps.
        if (not self.gallery.visualRect(self.model.index(row)).isValid() or
                not self.gallery.visualRect(self.model.index(self.model.rowCount()-1)).isValid()) and attempt < 100:
            QTimer.singleShot(20, lambda: self.restore_gallery_position(restore, request_id, attempt + 1))
            return
        bar = self.gallery.verticalScrollBar()
        self.gallery.stop_scroll()
        bar.setValue(bar.value() + self.gallery.visualRect(self.model.index(row)).y() - restore.get('offset_y', 0))
        if self._stack_change and self._stack_change['request_id'] == request_id:
            self._stack_change = None
            self.gallery.finish_stack_transition()

    def clear_query(self):
        self.selected_people = []
        self.current_person_id = None
        self.face_examples.clear()
        self.face_rejected.clear()
        self.face_skipped.clear()
        self.face_picking = False
        self.invalid_faces.clear()
        self.update_face_panel(save=True)
        self.reference = None
        self.search_box.clear()
        self.search()

    def reset_filters(self):
        self.collection_id = ''
        self._restoring_controls = True
        for combo in (self.folder_combo, self.media_combo, self.format_combo, self.camera_combo):
            combo.setCurrentIndex(0)
        self.date_enabled.setChecked(False)
        self.unknown.setChecked(False)
        self.date_slider.setRange(self.date_slider.minimum, self.date_slider.maximum)
        self.place_query.clear()
        self.map_follow.setChecked(False)
        self.geo_bounds = ''
        self.gps_check.setChecked(False)
        self.subfolders.setChecked(True)
        self._restoring_controls = False
        self.search()

    def request_page(self, offset):
        if self.loading:
            self.model.pending.discard(offset)
            return
        self.backend.send(action="search_page", id=self.request_id, view=self.view_id, offset=offset,
                          verdict=self.verdict_combo.currentData() if self.conditions else "",
                          **({'layout_until':offset+self.model.PAGE_SIZE} if offset>self.model.rowCount() else {}))

    def scroll_more(self):
        if self.active_view==2:
            return
        bar = self.gallery.verticalScrollBar()
        if not self.loading and bar.maximum() - bar.value() < max(500, self.gallery.viewport().height() * 2) and self.model.canFetchMore():
            self.model.fetchMore()

    def change_verdict(self):
        if self.conditions and not self.loading:
            self.view_id += 1
            self.model.reset_result([], 0, False)
            self.clear_details()
            self.model.request_page(0)

    def apply_search_page(self, page):
        self.page_total = page["page_total"]
        self.model.accept_page(page["offset"], page["items"], self.page_total, page.get("has_more", False),
                               layout_geometry=page.get('layout_geometry'),layout_ids=page.get('layout_ids'))

    def similar(self):
        if self.selected_asset:
            self.face_picking = bool(self.face_examples)
            self.update_face_panel()
            self.reference = ("similar", "asset_id", self.selected_asset["id"])
            self.reference_unit = self.selected_asset.get('unit_id')
            self.search_box.clear()
            self.start_ranked_search()

    def find_person(self, face_id):
        if len(self.selected_people)>1:
            self.selected_people = []
            self.face_examples.clear()
            self.current_person_id = None
        if face_id in self.face_examples and not self.face_picking:
            self.message.setText("Это лицо уже добавлено к примерам выбранного человека.")
            return
        self.face_examples[face_id] = self.face_cache.get(face_id, {"id": face_id})
        self.face_rejected.discard(face_id)
        self.face_skipped.discard(face_id)
        self.update_face_panel(save=True)
        self.activate_person_search()

    def activate_person_search(self):
        self.face_picking = False
        self.reference = ("face_search", "face_ids", list(self.face_examples))
        self.search_box.clear()
        self.update_face_panel()
        self.search()

    def clear_person(self):
        self.clear_query()

    def refine_person(self):
        from .face_review import FaceReviewDialog
        dialog = FaceReviewDialog(self)
        accepted = dialog.exec() == QDialog.Accepted
        if accepted:
            self.apply_face_refinement(dialog.examples, dialog.rejected, dialog.skipped)
        dialog.deleteLater()
        return accepted

    def apply_face_refinement(self, examples, rejected, skipped):
        self.face_examples = OrderedDict(examples)
        self.face_rejected = set(rejected) - set(examples)
        self.face_skipped = set(skipped) - set(examples)
        self.invalid_faces.intersection_update(examples)
        if len(self.selected_people)==1:
            self.selected_people[0] = self.selected_people[0] | dict(examples=list(examples),rejected=sorted(self.face_rejected))
        self.update_face_panel(save=True)
        if self.face_examples:
            self.activate_person_search()
        else:
            self.clear_person()

    def remove_face_example(self, face_id):
        self.face_examples.pop(face_id, None)
        self.invalid_faces.discard(face_id)
        self.update_face_panel(save=True)
        if self.face_examples:
            self.activate_person_search()
        else:
            self.clear_query()

    def toggle_face_picker(self):
        if self.face_picking:
            self.activate_person_search()
        else:
            self.face_picking = True
            self.reference = None
            self.search_box.clear()
            self.update_face_panel()
            self.search()

    def edit_query(self):
        self.reference = None
        self.face_picking = bool(self.face_examples)
        self.update_face_panel()

    def update_face_panel(self, save=False):
        self.face_panel.setExamples(list(self.face_examples.values()), self.face_picking, self.invalid_faces)
        if len(self.selected_people)>1:
            self.face_panel.hide()
        if save:
            self.save_preferences(face_examples=list(self.face_examples), rejected_faces=sorted(self.face_rejected))

    def save_preferences(self, **values):
        try:
            self.preferences.save(**values)
        except OSError as exc:
            self.message.setText(f"Не удалось сохранить настройки окна: {exc}")

    def set_face_boxes(self, visible):
        self.show_face_boxes = visible
        self.face_boxes_check.blockSignals(True)
        self.face_boxes_check.setChecked(visible)
        self.face_boxes_check.blockSignals(False)
        self.detail_image.setShowBoxes(visible)
        self.faceBoxesChanged.emit(visible)
        self.save_preferences(show_face_boxes=visible)

    def show_items(self):
        count = self.model.rowCount()
        self.empty_label.setVisible(not count)
        self.empty_actions.setVisible(not count and not self.loading)
        if not count:
            while self.empty_actions_layout.count():
                child = self.empty_actions_layout.takeAt(0)
                if child.widget():
                    child.widget().deleteLater()
            entries = getattr(self,'_filter_entries',[])
            actions = []
            if self.loading:
                text = 'Ищу материалы…'
            elif self.model.has_more:
                text = 'В просмотренной части кандидатов совпадений пока нет. Можно продолжить поиск.'
                actions.append(('Продолжить поиск',lambda:self.model.fetchMore()))
            elif self.conditions and self.verdict_combo.currentData():
                text = 'В этой группе пока нет материалов. Посмотрите всех кандидатов или продолжите проверку условий.'
                actions.append(('Все кандидаты',lambda:self.verdict_combo.setCurrentIndex(0)))
            elif self.collection_id and len(entries)==1:
                text = 'Подборка пока пуста. Вернитесь в каталог, выделите файлы и нажмите «В подборку».'
            elif self.folder_combo.currentData() and not self.subfolders.isChecked():
                text = 'В самой папке совпадений нет. Проверьте вложенные папки.'
                actions.append(('Включить подпапки',lambda:self.subfolders.setChecked(True)))
            elif entries:
                text = 'По этим условиям материалов не найдено. Попробуйте снять один из фильтров.'
            else:
                text = 'Здесь пока нет готовых материалов. Добавьте папки или дождитесь подготовки каталога.'
                actions.append(('Добавить папки',self.add_folder))
            if not self.loading:
                actions += [('Снять: '+title,remove) for title,remove,_ in entries[:3-len(actions)]]
            self.empty_label.setText(text)
            self.empty_actions_layout.addStretch()
            for title,callback in actions:
                button = QPushButton(title)
                button.setMaximumWidth(250)
                button.setToolTip(title)
                button.clicked.connect(callback)
                self.empty_actions_layout.addWidget(button)
            self.empty_actions_layout.addStretch()
        total = self.model.known_total
        suffix = "+" if self.model.has_more else ""
        noun = "совпадений лиц" if self.mode == "face" else "в группе" if self.conditions else "файлов"
        tail = " · прокрутите для продолжения" if count < total or self.model.has_more else ""
        self.result_label.setText(f"{count} из {total}{suffix} {noun}{tail}")
        if self.stacks_check.isChecked() and self.mode=='browse' and self.total!=total:
            self.result_label.setText(f'{self.total:,} материалов · {total:,} карточек со стопками'.replace(',',' '))

    def assets_ready(self, start, end):
        index = self.gallery.currentIndex()
        if start <= index.row() <= end:
            self.select_photo(index)

    def select_photo(self, index, previous=None):
        asset = index.data(PhotoModel.AssetRole)
        if not asset:
            return
        if not self.selected_asset or self.selected_asset["id"] != asset["id"]:
            if previous is not None and previous.isValid() and not self.pin_details.isChecked():
                self.details_toggle.setChecked(False)
            self.details_scroll.verticalScrollBar().setValue(0)
        self.selected_asset = asset
        if self.view_mode.currentIndex()==2:
            self.culling.display(index)
        self.save_context_timer.start()
        pixmap = QPixmap(asset.get("thumbnail") or "")
        self.detail_image.setPhoto(pixmap)
        self.face_hint.setText("Определяю лица…")
        self.backend.send(action="faces", asset_id=asset["id"], unit_id=asset.get('unit_id'))
        from datetime import datetime
        date_text = datetime.fromisoformat(asset["captured_at"]).strftime("%d.%m.%Y %H:%M:%S") if asset.get("captured_at") else "Неизвестна"
        blocks = [f"<h3>{html.escape(asset['filename'])}</h3>",
                  f"<p><b>Дата съёмки · {'метаданные видео' if asset.get('media_kind') == 'video' else 'EXIF'}</b><br>{html.escape(date_text)}</p>",
                  f"<p>{asset['width']} × {asset['height']} · {asset['extension'].upper().lstrip('.')} · {asset['size']/1024**2:.2f} МБ</p>",
                  f"<p>{html.escape(asset.get('camera') or 'Камера не указана')}</p>"]
        if asset.get('live_id'):
            blocks.append('<p><b>Live Photo</b> · циклическое воспроизведение</p>')
        elif asset.get('media_kind') == 'video':
            from .video import search_coverage_text
            blocks.append(f"<p><b>Видео · {timestamp_text(asset.get('duration_ms'))}</b><br>Найденный кадр: {timestamp_text(asset.get('timestamp_ms'))}. "
                          +html.escape(search_coverage_text(asset))+'</p>')
        if asset.get("geo_text") or asset.get("latitude") is not None:
            location = html.escape(asset.get("geo_text") or "")
            if asset.get("latitude") is not None:
                location += f"<br>GPS: {asset['latitude']:.6f}, {asset['longitude']:.6f}"
            source = html.escape(asset.get('geo_source') or 'Метаданные файла')
            try:
                approximate = json.loads(asset.get('geo_json') or '{}').get('place_names_are_approximate',False)
            except (ValueError,TypeError):
                approximate = False
            if approximate:
                location += '<br>Название подобрано по ближайшему городу; это приблизительный ориентир.'
            blocks += ["<h4>Место съёмки · из файла</h4>", f"<p>{location}<br>Источник: {source}</p>"]
        if asset.get('user_place') or asset.get('user_latitude') is not None:
            location = html.escape(asset.get('user_place') or '')
            if asset.get('user_latitude') is not None:
                location += f"<br>{asset['user_latitude']:.6f}, {asset['user_longitude']:.6f}"
            blocks += ['<h4>Место · указано вручную в каталоге</h4>',f'<p>{location}</p>']
        if asset.get("face_score") is not None:
            blocks.append(f"<p>Сходство лиц: {asset['face_score']:.3f} · оценка модели</p>")
        if asset.get("description"):
            try:
                observation = json.loads(asset.get('observations_json') or '{}')
            except (ValueError,TypeError):
                observation = {}
            if observation.get('scope') in ('segment','video'):
                if observation.get('audio_description'):
                    blocks.append('<h4>Звук</h4><p>'+html.escape(observation['audio_description'])+'</p>')
                if observation.get('speech'):
                    blocks.append('<h4>Речь</h4><p>'+html.escape(observation['speech'])+'</p>')
                if observation.get('people'):
                    blocks.append('<h4>Люди</h4><p>'+html.escape(', '.join(p['name'] for p in observation['people']))+'</p>')
            blocks += ["<h4>Описание · оценка модели</h4>", f"<p>{html.escape(asset['description'])}</p>"]
        else:
            blocks += ["<p style='color:#82909a'>Описание ещё не подготовлено.</p>"]
        verification = asset.get("verification")
        if verification:
            blocks.append("<h4>Проверка условий</h4>")
            if verification.get('scope') == 'frame':
                blocks.append(f"<p>Проверен кадр {timestamp_text(verification.get('timestamp_ms'))}. Вывод не относится ко всему ролику.</p>")
            for check in verification.get("checks", []):
                verdict = {"yes": "✓", "no": "✗", "uncertain": "?"}[check["verdict"]]
                blocks.append(f"<p><b>{verdict} {html.escape(check['condition'])}</b><br>{html.escape(check['evidence'])}</p>")
            if verification.get("error"):
                blocks.append(f"<p>{html.escape(verification['error'])}</p>")
        blocks += [f"<p style='color:#82909a'>{html.escape(asset['relative_path'])}</p>"]
        self.details.setText("".join(blocks))

    def clear_details(self):
        self.selected_asset = None
        if self.view_mode.currentIndex()==2:
            self.culling.clear()
        self.detail_image.setPhoto(QPixmap())
        self.face_hint.setText("Выберите фотографию для поиска по лицу.")
        self.details.setText("<p style='color:#82909a'>Выберите фотографию, чтобы увидеть её сведения.</p>")

    def view_photo(self, index):
        if index.isValid():
            self.gallery.stop_hover()
            viewer = Viewer(self.model, index.row(), self.cfg, self, self.backend)
            viewer.personSelected.connect(self.find_person)
            viewer.exec()
            viewer.deleteLater()

    def open_video_moment(self, asset, moment=False):
        self.gallery.stop_hover()
        from .video import asset_at_moment
        row = next((offset+i for offset,items in self.model.blocks.items()
                    for i,item in enumerate(items) if item['id']==asset['id']),None)
        selected = asset_at_moment(asset,moment) if moment else asset
        player = Viewer(self.model if row is not None else [asset],row if row is not None else 0,
                        self.cfg,self,self.backend,initial_asset=selected)
        player.personSelected.connect(self.find_person)
        if moment is None:
            QTimer.singleShot(0,player.more_moments)
        player.exec()
        player.deleteLater()

    def external_open(self):
        if self.selected_asset:
            try:
                open_file(self.selected_asset["path"])
            except OSError as exc:
                self.message.setText(str(exc))

    def reveal(self):
        if self.selected_asset:
            path = self.selected_asset["path"]
            if Path(path).exists():
                subprocess.Popen(["explorer.exe", "/select,", path], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            else:
                self.message.setText("Оригинал недоступен. Подключите диск с архивом.")

    def toggle_pause(self):
        self.backend.send(action="resume" if self.paused else "pause")

    def verify_more(self):
        self.more_button.setEnabled(False)
        self.cancel_button.setVisible(True)
        self.backend.send(action="verify_more", id=self.request_id)

    def cancel_check(self):
        self.backend.send(action="cancel", id=self.request_id)
        self.more_button.setEnabled(True)
        self.cancel_button.setVisible(False)
        self.message.setText("Проверка остановится после текущей фотографии. Результаты сохранены.")

    def add_folder(self):
        from .folders import choose_folders
        paths = choose_folders(self)
        if paths:
            self.backend.send(action="add_folders", paths=paths)

    def orientation_dialog(self):
        from .orientation_ui import OrientationDialog
        dialog = OrientationDialog(self)
        dialog.exec()
        dialog.deleteLater()

    def models_dialog(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Локальные модели")
        dialog.resize(550, 280)
        layout = QVBoxLayout(dialog)
        label = QLabel("SigLIP 2 — поиск по смыслу, DirectML.\nQwen3-VL 4B — описания и проверка условий, Vulkan.\nYuNet + SFace — обнаружение и эмбеддинги лиц, DirectML.\nGeoNames — локальный справочник мест, CC BY 4.0.\n\nМодели хранятся в " + str(self.cfg.data_dir / "models") + ".\nПосле загрузки интернет для работы не нужен.")
        label.setWordWrap(True)
        label.setTextFormat(Qt.PlainText)
        layout.addWidget(label)
        button = QPushButton("Загрузить или проверить файлы моделей")
        button.clicked.connect(lambda: (self.backend.send(action="download_models"), dialog.accept()))
        layout.addWidget(button)
        dialog.exec()

    def update_facets(self, facets):
        restoring = self._restoring_controls
        self._restoring_controls = True
        from datetime import date
        bounds = facets.get("date_bounds")
        if bounds and all(bounds):
            self.date_slider.setBounds(*(date.fromisoformat(value).toordinal() for value in bounds))
        for field, combo, title in [("folder", self.folder_combo, "Все выбранные папки"), ("camera", self.camera_combo, "Все камеры"), ("extension", self.format_combo, "Все форматы")]:
            current = combo.currentData()
            combo.clear()
            combo.addItem(title, "")
            for value in facets.get(field, []):
                combo.addItem(value, value)
            position = combo.findData(current)
            if position < 0 and current:
                combo.addItem(current, current)
                position = combo.count() - 1
            combo.setCurrentIndex(max(0, position))
        self._restoring_controls = restoring

    def on_event(self, event):
        if event.get('type') == 'status':
            if event.get('saved') and self._live_status_received:
                return
            if not event.get('saved'):
                self._live_status_received = True
        if self.collection_event(event) or self.workspace_event(event):
            return
        kind = event["type"]
        if kind == 'remote_status':
            self.remote_panel.update_status(event['remote'])
            return
        if kind == 'remote_notice':
            self.remote_panel.state.setToolTip(event['message'])
            return
        if kind == 'library_check':
            check = event['check']
            self.show_library_check(check)
            if check.get('phase') == 'complete' and any(check.get(k) for k in ('added', 'changed', 'removed', 'restored')):
                self.search(preserve_position=True)
            return
        if kind == 'live_photos_ready':
            self.search(preserve_position=self.mode=='browse')
            return
        if kind == 'orientation_progress':
            stats = event['stats']
            self.orientation_stats = stats
            self.rotation_button.setText(f"Поворот фото · {stats['checked']}/{stats['total']}" if stats['running'] else
                                         f"Поворот фото · {stats['recommendations']}" if stats['recommendations'] else 'Поворот фото')
            self.rotation_button.setToolTip(f"Проверено {stats['checked']} из {stats['total']}; исключено {stats['excluded']}")
            return
        if kind == 'rotation_changed':
            if not self.rotation_refresh.isActive():
                self.rotation_refresh.start(500)
            return
        if kind in {"results", "verified", "verification_done", "search_page"} and event.get("id") != self.request_id:
            return
        if kind == "results":
            self.loading = False
            self.result_metadata_count = event.get("metadata_count", self.last_metadata_count)
            self.refresh_results_button.hide()
            self.total = event["total"]
            self.semantic = event.get("semantic", False)
            self.mode = event.get("mode", "semantic" if self.semantic else "browse")
            self.sort_button.setToolTip('Сортировка · ' + self.sort_combo.currentText())
            if self.mode == "face":
                for face in event.get("examples", []):
                    if face["id"] in self.face_examples:
                        self.face_examples[face["id"]] = face
                self.invalid_faces.clear()
                self.update_face_panel()
            self.conditions = event.get("conditions", [])
            self.verdict_combo.blockSignals(True)
            self.verdict_combo.setCurrentIndex(0)
            self.verdict_combo.blockSignals(False)
            self.verdict_combo.setVisible(bool(self.conditions))
            self.conditions_label.setVisible(bool(self.conditions))
            self.conditions_label.setText("  •  ".join(self.conditions))
            self.more_button.setVisible(bool(self.conditions))
            self.more_button.setEnabled(False)
            self.cancel_button.setVisible(bool(self.conditions))
            self.page_total = event.get("page_total", self.total)
            restore = event.get('restore')
            stack_change = self._stack_change if self._stack_change and self._stack_change['request_id'] == self.request_id else None
            # Restoring a deep viewport with 100-row batches needs hundreds of
            # event-loop turns. Larger bounded batches keep work per turn short
            # while finishing the offscreen geometry without a long delay.
            self.gallery.setBatchSize(1000 if restore and restore.get('loaded_count',0)>2000 else 100)
            self.model.reset_result(event["items"], self.page_total, event.get("has_more", False),
                                    offset=event.get('offset', 0), loaded_count=restore.get('loaded_count', 0) if restore else 0,
                                    geometry_prefix=stack_change['geometry_prefix'] if stack_change else None,
                                    layout_geometry=restore.get('layout_geometry') if restore else None,
                                    layout_ids=restore.get('layout_ids') if restore else None)
            self.clear_details()
            if event["items"]:
                self.gallery.setCurrentIndex(self.model.index(restore['selected_row'] if restore else 0))
            if restore:
                QTimer.singleShot(0, lambda state=restore, request=self.request_id: self.restore_gallery_position(state, request))
            self.update_month_header()
            self.save_context_timer.start()
            if self.map_toggle.isChecked():
                self.request_map()
            self.message.setText("Проверяю условия на фотографиях. Неопределённые случаи будут показаны отдельно." if self.conditions else
                                 f"Фильтр человека: {len(self.face_examples)} примеров. Добавьте другой ракурс или нажмите «Уточнить фильтр». Совпадения могут быть неточными." if self.mode == "face" else
                                 self.sort_combo.currentText() if self.semantic else
                                 "Дата съёмки берётся из EXIF. Нажмите на выделенное лицо в просмотре или справа для поиска человека.")
        elif kind == "verified":
            verdict = self.verdict_combo.currentData() or ""
            if verdict:
                self.gallery.clearSelection()
                self.view_id += 1
            total = event["groups"][verdict]
            if self.stacks_check.isChecked():
                # Verification counts materials; the gallery counts stack cards.
                total = event.get('presentation_total',self.model.known_total) if event.get('presentation_verdict','')==verdict else self.model.known_total
            self.model.update_verification(event["asset"] | {"verification": event["result"]}, total,
                                           event["has_more"] and verdict in ("", "pending"), regroup=bool(verdict))
            if not verdict and self.selected_asset and self.selected_asset["id"] == event["asset"]["id"]:
                self.select_photo(self.gallery.currentIndex())
            if verdict:
                visible = self.gallery.indexAt(self.gallery.viewport().rect().topLeft()).row()
                self.model.request_page(max(0, visible))
            self.message.setText(f"Проверено {event['checked']} из {event['candidates']} кандидатов. Выводы модели могут быть неточными.")
        elif kind == "search_page":
            if event.get("view", 0) == self.view_id and event["verdict"] == (self.verdict_combo.currentData() if self.conditions else ""):
                self.apply_search_page(event)
        elif kind == "face_list":
            for face in event["faces"]:
                self.face_cache[face["id"]] = face
                self.face_cache.move_to_end(face["id"])
            while len(self.face_cache) > 512:
                self.face_cache.popitem(last=False)
            if self.selected_asset and (event["asset_id"], event["version"]) == (self.selected_asset["id"], self.selected_asset["version"]):
                if event.get('unit_id') != self.selected_asset.get('unit_id'):
                    return
                self.detail_image.setFaces(event["faces"])
                self.face_hint.setText(("Нажмите на лицо этого же человека, чтобы добавить ещё один пример." if self.face_examples else "Нажмите на лицо для поиска. Скрытые рамки тоже работают.") if event["faces"] else "Лиц для поиска не обнаружено. Можно увеличить снимок в просмотре.")
        elif kind == "verification_done":
            self.more_button.setEnabled(not event.get("exhausted", False))
            self.cancel_button.setVisible(False)
        elif kind == "source_inventory":
            self.source_inventory = event['inventory']
            self.show_processing_progress()
        elif kind == "status":
            self.remote_panel.update_local(event)
            for field,control in [('local_enabled',self.remote_panel.local),('remote_enabled',self.remote_panel.enabled)]:
                if field in event:
                    control.blockSignals(True)
                    control.setChecked(event[field])
                    control.blockSignals(False)
                    setattr(self.cfg,field,event[field])
            stats = event["stats"]
            self.latest_stats = stats
            if 'inventory' in event:
                self.source_inventory = event['inventory']
            total = self.source_inventory.get('total') or self.source_inventory.get('last_total') or stats.get('total',0)
            done = self.source_inventory.get('counts',{}).get('scanned',stats.get('metadata',0))
            self.compact_status.setText(f"Каталог {done:,} / {total:,} · поиск {stats.get('embeddings',0):,} · проверено на лица {stats.get('faces',0):,} · найдено лиц {stats.get('detected_faces',0):,} · ошибок {stats.get('errors',0):,}".replace(',',' '))
            pipeline = event.get('pipeline',{})
            self.show_library_check(pipeline.get('library_check'), event['paused'])
            if pipeline:
                active = min(pipeline['workers'],pipeline['in_flight'])
                cpu = f"Подготовка CPU: до {active} из {pipeline['workers']} процессов · в очереди {pipeline['in_flight']}"
                names = {'embedding':'эмбеддинги','faces':'лица','location':'места','caption':'описания'}
                gpu = names.get(pipeline.get('gpu_stage'),'ожидает готовые фотографии')
                if pipeline.get('caption_running'):
                    gpu = gpu + ' + описания' if pipeline.get('gpu_stage') in names else 'описания'
                if event['paused']:
                    gpu = ('завершает текущее описание' if pipeline.get('caption_running') else
                           'проверка ориентации' if self.orientation_stats.get('running') else
                           'поворот и обновление поиска' if self.orientation_stats.get('edits_pending') else
                           'индексация на паузе' if stats['pending'] else 'индексация завершена')
                elif not event.get('local_enabled',True):
                    gpu = 'завершает текущее описание' if pipeline.get('caption_running') else 'локальная обработка выключена'
                frames = stats.get('video_frames', {})
                frame_text = (f"  ·  Кадры видео: поиск {frames.get('embedding', 0)} из {frames['total']}, "
                              f"лица {frames.get('faces', 0)} из {frames['total']}") if frames.get('total') else ''
                self.pipeline_label.setText(cpu + '  ·  GPU: ' + gpu + ('  ·  сканирование папок' if event.get('scanning') else '') + frame_text)
            if stats["metadata"] != self.last_metadata_count:
                self.last_metadata_count = stats["metadata"]
                if stats["metadata"] == stats["total"] and stats["total"]:
                    self.backend.send(action="facets")
            if (not self.loading and self.mode == "browse" and not self.reference
                    and not self.search_box.text().strip() and self.result_metadata_count >= 0
                    and stats["metadata"] != self.result_metadata_count):
                if self.model.rowCount():
                    self.refresh_results_button.show()
                else:
                    # An empty catalogue may populate immediately: there is no
                    # selection or scrolling position to displace yet.
                    self.search()
            self.paused = event["paused"]
            self.summary.setText(f"{stats['total']:,} файлов · локальный каталог".replace(",", " "))
            self.pause_button.setText("Продолжить индексацию" if self.paused else "Пауза")
            self.error_button.setText(f"Ошибки: {stats['errors']}")
            self.show_processing_progress()
            if self.paused and self.orientation_stats.get('running'):
                self.stage_label.setText(f"Проверка ориентации · {self.orientation_stats['checked']} / {self.orientation_stats['total']}")
            elif self.orientation_stats.get('edits_pending'):
                self.stage_label.setText(f"Поворот и обновление поиска · осталось {self.orientation_stats['edits_pending']} файлов")
            elif self.paused:
                self.stage_label.setText("Индексация на паузе" if stats["pending"] else
                                        f"Обработка завершена · ошибок: {stats['errors']}" if stats["errors"] else "Все выбранные фотографии обработаны")
            elif not event.get('local_enabled',True) and not pipeline.get('caption_running'):
                self.stage_label.setText('Локальная обработка выключена' if event.get('remote_enabled') else 'Распознавание выключено')
            if event.get("scanning") and not pipeline:
                self.stage_label.setText("Сканирую выбранные папки…")
        elif kind == "working":
            names = {"metadata": "Подготовка каталога", "embedding": "Поисковый индекс", "caption": "Описание фотографии", "video": "Видео и звук", "query": "Сложный поиск", "faces": "Поиск лиц", "location": "Место съёмки", "orientation": "Проверка ориентации", "rotation": "Поворот и обновление поиска"}
            self.stage_label.setText(names.get(event["stage"], event["stage"]) + " · " + event["filename"])
        elif kind in {"catalog_ready", "ready", "scan_done", "index_done"}:
            self.backend.send(action='library_collections')
            if "includes" in event:
                self.cfg.includes = event["includes"]
            self.update_facets(event.get("facets", {}))
            self.navigation_timer.start()
        elif kind == "folders_added":
            self.cfg.includes = event["includes"]
            self.message.setText(f"Добавлено папок: {len(event['added'])}. Уже в каталоге, пропущено: {len(event['skipped'])}." +
                                 (" Не удалось добавить: " + "; ".join(item["path"] + ": " + item["error"] for item in event["errors"]) if event["errors"] else ""))
        elif kind in {"error", "fatal", "job_error", "message"}:
            if event.get("id") is not None and event["id"] != self.request_id:
                return
            self.message.setText(event["message"])
            if kind in {"error", "fatal"}:
                self.loading = False
                if event.get("action") == "search_page":
                    self.model.pending.discard(event.get("offset"))
                elif event.get("action") in {"search", "similar", "browse", "face_search"}:
                    self.model.reset_result([], 0, False)
                    self.invalid_faces = set(event.get("invalid_face_ids", []))
                    self.update_face_panel()
        elif kind == "errors":
            dialog = QDialog(self)
            dialog.setWindowTitle("Ошибки обработки")
            dialog.resize(850, 450)
            layout = QVBoxLayout(dialog)
            text = QTextBrowser()
            text.setPlainText("\n\n".join(f"{r['path']}\n{r['stage']}: {r['error']}" for r in event["items"]) or "Ошибок нет.")
            layout.addWidget(text)
            retry = QPushButton("Повторить обработку файлов с ошибками")
            retry.clicked.connect(lambda: (self.backend.send(action="retry"), dialog.accept()))
            layout.addWidget(retry)
            dialog.exec()

    def show_processing_progress(self):
        from .source_details import source_summary
        inventory = self.source_inventory
        self.source_label.setText(source_summary(inventory))
        counts = inventory.get('counts', {})
        total = inventory.get('total')
        ready = inventory.get('phase') == 'ready' and total is not None
        for key, (label, bar, name) in self.progress_bars.items():
            done = counts.get('scanned' if key == 'metadata' else key, self.latest_stats.get(key, 0))
            if ready:
                unreadable = counts.get('unreadable', 0)
                target = total if key == 'metadata' else max(done, total-unreadable)
                label.setText(f"{name}  {done:,} / {target:,}".replace(',', ' '))
                bar.setRange(0, max(1, target))
                bar.setValue(done)
                tooltip = 'Все изображения (включая RAW) и видео во всех добавленных папках и их подпапках. Видео считается одним файлом.'
                if key == 'metadata':
                    tooltip += (f"\nПросканировано: {done}. Готово к просмотру: {counts.get('metadata', 0)}."
                                f" Не удалось прочитать: {counts.get('unreadable', 0)}. Подробности — в списке ошибок.")
                else:
                    stage = {'embeddings':'embedding','faces':'faces','captions':'caption','locations':'location'}[key]
                    errors = self.latest_stats.get('stage_errors', {}).get(stage, 0)
                    tooltip = (f"Готово файлов: {done:,} из {target:,}. Осталось: {target-done:,}. "
                               f"Ошибок этапа: {errors:,}.\nНе удалось прочитать при добавлении: {unreadable:,}. "
                               "Эти файлы исключены из расчёта.").replace(',', ' ')
                    if key in ('embeddings', 'faces'):
                        field = 'video_search_remaining' if key == 'embeddings' else 'video_faces_remaining'
                        tooltip += f"\nСреди оставшихся файлов видео: {counts.get(field, 0)}."
                    if key == 'faces':
                        found = self.latest_stats.get('detected_faces', 0)
                        tooltip += f"\nНайдено лиц: {found:,}. Один человек может встречаться на нескольких снимках и кадрах.".replace(',', ' ')
                        label.setText(f"Лица  {done:,} / {target:,} · найдено {found:,}".replace(',', ' '))
                    if key == 'embeddings':
                        tooltip += "\nПоиск по опорным кадрам доступен до завершения описания видео со звуком."
            elif inventory.get('phase') == 'error':
                label.setText('Каталог · подсчёт недоступен' if key == 'metadata' else f'{name}  {done:,} / ?'.replace(',', ' '))
                bar.setRange(0, 1)
                bar.setValue(0)
                tooltip = (inventory.get('error') or 'Не удалось подсчитать снимки.') + '\nКаталог сохранён. Подсчёт повторится при продолжении индексации.'
                if inventory.get('last_total') is not None:
                    tooltip += f"\nПоследнее известное количество: {inventory['last_total']}."
            elif inventory.get('phase') == 'idle':
                label.setText(f'{name}  {done:,}'.replace(',', ' '))
                bar.setRange(0, 1)
                bar.setValue(0)
                tooltip = 'Состав папок ещё не проверен. Нажмите «Проверить обновления», чтобы прочитать файлы и обновить каталог.'
            else:
                label.setText('Каталог · считаю снимки…' if key == 'metadata' else f'{name}  {done:,} / …'.replace(',', ' '))
                bar.setRange(0, 0)
                tooltip = 'Подсчитываю изображения и видео во всех добавленных папках. Подготовка файлов продолжается.'
            label.setToolTip(tooltip)
            bar.setToolTip(tooltip)

    def show_source_details(self):
        from .source_details import SourceDetailsDialog
        dialog = SourceDetailsDialog(self)
        dialog.exec()
        dialog.deleteLater()

    def closeEvent(self, event):
        self.persist_workspace()
        self.culling.clear()
        self.culling.buffer.close()
        self.culling.basket.pool.waitForDone(3000)
        self.auto_filter.stop()
        self.save_context_timer.stop()
        self.navigation_timer.stop()
        self.folder_filter_timer.stop()
        self.map_delay.stop()
        self.map_widget.close_resources()
        self.gallery.stop_hover()
        self.backend.close()
        self.model.pool.waitForDone(3000)
        event.accept()
