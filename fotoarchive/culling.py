"""Large preview, filmstrip and a saved pick list over the current result model."""
from PySide6.QtCore import Qt, QTimer, QEvent
from PySide6.QtGui import QKeySequence, QPainter, QPixmap, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QHBoxLayout, QLabel,
    QListView, QPushButton, QVBoxLayout, QWidget)

from .canvas import ElideLabel, PhotoDelegate
from .collection_dialogs import ExportDialog
from .gallery import PhotoModel
from .preview_buffer import PreviewBuffer, preview_key


class Stage(QWidget):
    def __init__(self,owner):
        super().__init__()
        self.owner = owner
        self.pixmap = QPixmap()
        self.setMinimumSize(120,100)
        self.setToolTip('Открыть просмотр двойным нажатием')

    def paintEvent(self,event):
        with QPainter(self) as p:
            p.fillRect(self.rect(),Qt.black)
            if not self.pixmap.isNull():
                target = self.rect()
                target.setSize(self.pixmap.size().scaled(self.size(),Qt.KeepAspectRatio))
                target.moveCenter(self.rect().center())
                p.setRenderHint(QPainter.SmoothPixmapTransform)
                p.drawPixmap(target,self.pixmap)

    def mouseDoubleClickEvent(self,event):
        self.owner.view_photo(self.owner.gallery.currentIndex())


def strip(model,parent,size):
    view = QListView(parent)
    view.setViewMode(QListView.IconMode)
    view.setMovement(QListView.Static)
    view.setUniformItemSizes(True)
    view.setHorizontalScrollMode(QListView.ScrollPerPixel)
    view.setWrapping(False)
    view.setFixedHeight(size+20)
    view.setModel(model)
    delegate = PhotoDelegate(view)
    delegate.edge = size
    view.setItemDelegate(delegate)
    model.visualsReady.connect(view.viewport().update)
    return view


class Culling(QWidget):
    def __init__(self,owner):
        super().__init__()
        self.owner = owner
        self.target = ''
        self.offset = self.sequence = 0
        self.member = None
        self.key = None
        self.buffer = PreviewBuffer(owner.cfg)
        self.buffer.ready.connect(self.loaded)
        self.delay = QTimer(self)
        self.delay.setSingleShot(True)
        self.delay.timeout.connect(self.prepare)
        row = QHBoxLayout(self)
        row.setContentsMargins(0,0,0,0)
        left = QVBoxLayout()
        row.addLayout(left,1)
        self.stage = Stage(owner)
        left.addWidget(self.stage,1)
        controls = QHBoxLayout()
        self.caption = ElideLabel('')
        controls.addWidget(self.caption,1)
        self.open = QPushButton('Открыть')
        self.open.clicked.connect(lambda:owner.view_photo(owner.gallery.currentIndex()))
        controls.addWidget(self.open)
        left.addLayout(controls)
        self.film = strip(owner.model,self,80)
        self.wheel_delta = 0
        self.stage.installEventFilter(self)
        self.film.viewport().installEventFilter(self)
        self.film.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.film.setSelectionModel(owner.gallery.selectionModel())
        self.film.doubleClicked.connect(owner.view_photo)
        self.film.itemDelegate().stackToggled.connect(owner.toggle_stack)
        self.film.itemDelegate().momentOpened.connect(owner.open_video_moment)
        self.film.setContextMenuPolicy(Qt.CustomContextMenu)
        self.film.customContextMenuRequested.connect(lambda pos:owner.gallery_menu(pos,self.film))
        self.film.horizontalScrollBar().valueChanged.connect(self.fetch_next)
        for key,callback in [('Delete',owner.trash_selected),('Ctrl+B',lambda:owner.show_add_menu(owner.add_button)),
                             ('Return',self.open.click),('Tab',owner.toggle_panels)]:
            shortcut = QShortcut(QKeySequence(key),self.film,activated=callback)
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        left.addWidget(self.film)
        side = QWidget()
        side.setFixedWidth(192)
        right = QVBoxLayout(side)
        right.setContentsMargins(2,0,2,0)
        row.addWidget(side)
        self.combo = QComboBox()
        self.combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.combo.setAccessibleName('Подборка для отбора')
        self.combo.currentIndexChanged.connect(self.choose)
        right.addWidget(self.combo)
        create = QPushButton('Новая подборка…')
        create.clicked.connect(lambda:owner.name_collection(owner))
        right.addWidget(create)
        self.pick = QPushButton('Добавить кадр')
        self.pick.clicked.connect(self.toggle)
        right.addWidget(self.pick)
        self.basket = PhotoModel()
        self.thumbs = strip(self.basket,self,84)
        self.thumbs.setMaximumHeight(366)
        self.thumbs.setMinimumHeight(0)
        self.thumbs.setWrapping(True)
        self.thumbs.setResizeMode(QListView.Adjust)
        self.thumbs.doubleClicked.connect(self.review)
        right.addWidget(self.thumbs,1)
        pages = QHBoxLayout()
        self.previous = QPushButton('‹')
        self.following = QPushButton('›')
        self.previous.clicked.connect(lambda:self.page(-8))
        self.following.clicked.connect(lambda:self.page(8))
        self.counter = QLabel()
        self.counter.setAlignment(Qt.AlignCenter)
        pages.addWidget(self.previous)
        pages.addWidget(self.counter,1)
        pages.addWidget(self.following)
        right.addLayout(pages)
        self.export = QPushButton('Экспорт…')
        self.export.clicked.connect(self.export_target)
        right.addWidget(self.export)
        self.clear()

    def review(self,index):
        from .ui import Viewer
        # The basket is paged independently. Do not disturb the gallery filter.
        viewer = Viewer([self.basket.asset(i) for i in range(self.basket.rowCount())],
                        index.row(),self.owner.cfg,self.owner,self.owner.backend)
        viewer.personSelected.connect(self.owner.find_person)
        viewer.exec()
        viewer.deleteLater()

    def export_target(self):
        if record := self.record():
            ExportDialog(self.owner,self.owner.cfg,record).exec()

    def record(self):
        return next((r for r in self.owner.collections if r['id']==self.target),None)

    def sync(self,preferred=''):
        self.combo.blockSignals(True)
        self.combo.clear()
        for item in self.owner.collections:
            self.combo.addItem(item['name'],item['id'])
        target = preferred or self.target or self.owner.preferences.values.get('pick_collection','')
        self.combo.setCurrentIndex(max(0,self.combo.findData(target)))
        self.combo.blockSignals(False)
        self.choose()

    def choose(self,*_):
        new = self.combo.currentData() or ''
        if self.target!=new:
            self.offset = 0
            self.target = new
        self.refresh()

    def page(self,delta):
        self.offset = max(0,self.offset+delta)
        self.refresh()

    def refresh(self):
        self.sequence += 1
        self.member = None
        self.pick.setEnabled(False)
        total = (self.record() or {}).get('total',0)
        self.offset = min(self.offset,max(0,(total-1)//8*8))
        self.counter.setText(f'{self.offset+1}–{min(total,self.offset+8)} / {total}' if total>8 else str(total))
        self.previous.setEnabled(self.offset>0)
        self.following.setEnabled(self.offset+8<total)
        self.export.setEnabled(bool(total))
        if not self.target or self.owner.view_mode.currentIndex()!=2:
            self.basket.set_items([])
            return
        self.owner.backend.send(action='library_pick_page',collection_id=self.target,
            asset_id=self.key[0] if self.key else None,offset=self.offset,serial=f'pick:{self.sequence}')

    def receive(self,event):
        if event.get('serial')!=f'pick:{self.sequence}':
            return
        self.basket.set_items(event['items'])
        self.member = event['member']
        self.pick.setEnabled(bool(self.key))
        self.pick.setText('Убрать кадр' if self.member else 'Добавить кадр')

    def toggle(self):
        if self.key and self.member is not None and self.target:
            self.pick.setEnabled(False)
            self.offset = 0
            self.owner.edit_collection('remove' if self.member else 'add',self.target,[self.key[:2]])

    def fetch_next(self):
        bar = self.film.horizontalScrollBar()
        if not self.owner.loading and bar.maximum()-bar.value()<400 and self.owner.view_mode.currentIndex()==2:
            self.owner.model.fetchMore()

    def eventFilter(self,obj,event):
        if event.type()==QEvent.Wheel and not event.modifiers():
            amount = event.pixelDelta().y() or event.angleDelta().y()
            if amount:
                if self.wheel_delta*amount < 0:
                    self.wheel_delta = 0
                self.wheel_delta += amount
                steps = int(self.wheel_delta/120)
                self.wheel_delta -= steps*120
                for _ in range(min(abs(steps),8)):
                    self.go(-1 if steps>0 else 1)
                event.accept()
                return True
        return super().eventFilter(obj,event)

    def go(self,delta):
        row = self.film.currentIndex().row()+delta
        if row==self.owner.model.rowCount():
            self.owner.model.fetchMore()
        elif 0 <= row < self.owner.model.rowCount():
            self.film.setCurrentIndex(self.owner.model.index(row))
        self.film.setFocus()

    def clear(self):
        self.key = None
        self.sequence += 1
        self.delay.stop()
        self.buffer.prepare(None,[])
        self.stage.pixmap = QPixmap()
        self.stage.update()
        self.pick.setEnabled(False)
        self.caption.clear()

    def display(self,index):
        asset = index.data(PhotoModel.AssetRole)
        if not asset:
            self.clear()
            return
        self.key = preview_key(asset)
        self.caption.setText(asset['filename']+'  ·  '+(asset.get('captured_at') or 'Дата неизвестна').replace('T',' '))
        self.open.setText('▶ Видео' if asset.get('media_kind')=='video' else 'Открыть')
        cached = self.buffer.get(asset)
        self.stage.pixmap = QPixmap.fromImage(cached) if cached else QPixmap(asset.get('thumbnail') or '')
        self.stage.update()
        self.owner.update_month_header()
        self.film.scrollTo(index,QListView.PositionAtCenter)
        self.delay.start(60)
        self.refresh()

    def prepare(self):
        row = self.film.currentIndex().row()
        current = self.owner.model.asset(row)
        if not current or preview_key(current)!=self.key:
            return
        neighbours = [a for i in range(1,6) for off in (i,-i)
                      if (a:=self.owner.model.asset(row+off)) and a.get('media_kind')!='video']
        self.buffer.prepare(current if current.get('media_kind')!='video' else None,neighbours)

    def loaded(self,key,image,error):
        if key==self.key and not error and not image.isNull():
            self.stage.pixmap = QPixmap.fromImage(image)
            self.stage.update()
