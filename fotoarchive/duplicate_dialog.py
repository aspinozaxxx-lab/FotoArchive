"""Review one exact group at a time. Never preselect a file to delete."""
from pathlib import Path
from PySide6.QtCore import QAbstractListModel, QModelIndex, Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (QDialog,QHBoxLayout,QVBoxLayout,QListView,QTreeWidget,QTreeWidgetItem,
    QHeaderView,QLabel,QAbstractItemView,QComboBox,QMessageBox)
from .collection_dialogs import button, confirm, plain


def size_text(n):
    if n>=1024**3:
        return f'{n/1024**3:.2f} ГиБ'
    if n>=1024**2:
        return f'{n/1024**2:.1f} МиБ'
    return f'{n/1024:.1f} КиБ'


class Groups(QAbstractListModel):
    def __init__(self,parent):
        super().__init__(parent)
        self.groups = []

    def rowCount(self,parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.groups)

    def data(self,index,role=Qt.DisplayRole):
        if not index.isValid():
            return
        group = self.groups[index.row()]
        first = group[0]
        if role==Qt.DisplayRole:
            return f"{first['filename']}\nФайлов — {len(group)}   ·   {size_text((len(group)-1)*first['size'])}"
        if role==Qt.ToolTipRole:
            return first['path']


class DuplicateDialog(QDialog):
    def __init__(self,owner):
        super().__init__(owner)
        self.owner = owner
        self.setWindowTitle('Точные дубликаты')
        self.resize(960,590)
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        layout.addLayout(top)
        self.summary = plain()
        top.addWidget(self.summary,1)
        self.kind = QComboBox()
        for title,value in [('Все файлы',''),('Только фото','photo'),('Только видео','video')]:
            self.kind.addItem(title,value)
        top.addWidget(self.kind)
        layout.addWidget(plain('Совпадают размер и SHA‑256 по данным каталога. Группы отсортированы по объёму повторных копий.'))
        middle = QHBoxLayout()
        layout.addLayout(middle,1)
        self.list = QListView()
        self.model = Groups(self.list)
        self.list.setModel(self.model)
        self.list.setUniformItemSizes(True)
        self.list.setSpacing(3)
        self.list.setFixedWidth(246)
        self.list.setEditTriggers(QAbstractItemView.NoEditTriggers)
        middle.addWidget(self.list)
        right = QVBoxLayout()
        middle.addLayout(right,1)
        self.preview = QLabel()
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setFixedHeight(256)
        right.addWidget(self.preview)
        right.addWidget(plain('Выберите файл, который хотите оставить. Остальные можно переместить в корзину FotoArchive.'))
        self.files = QTreeWidget()
        self.files.setRootIsDecorated(False)
        self.files.setHeaderLabels(['Файл','Расположение'])
        self.files.setColumnWidth(0,175)
        self.files.header().setSectionResizeMode(1,QHeaderView.Stretch)
        right.addWidget(self.files,1)
        bottom = QHBoxLayout()
        layout.addLayout(bottom)
        self.location = button(bottom,'В Проводнике',self.reveal)
        bottom.addStretch()
        self.keep = button(bottom,'Оставить выбранный, остальные в корзину…',self.confirm_keep)
        button(bottom,'Закрыть',self.reject)
        self.kind.currentIndexChanged.connect(self.reload)
        self.list.selectionModel().currentChanged.connect(self.show_group)
        self.files.itemSelectionChanged.connect(self.update_buttons)
        self.reload()

    def reload(self,*_):
        row = max(0,self.list.currentIndex().row())
        saved = self.group()
        digest = saved[0]['content_hash'] if saved else None
        kind = self.kind.currentData()
        groups = [g for g in self.owner.duplicates or [] if not kind or all(a['media_kind']==kind for a in g)]
        self.model.beginResetModel()
        self.model.groups = groups
        self.model.endResetModel()
        self.files.clear()
        self.preview.clear()
        self.update_buttons()
        if self.owner.duplicate_error:
            self.summary.setText(self.owner.duplicate_error)
        elif self.owner.duplicates is None:
            self.summary.setText('Сравниваю контрольные суммы в каталоге…')
        elif not groups:
            self.summary.setText('Точных дубликатов нет')
        else:
            count = sum(len(g)-1 for g in groups)
            size = sum((len(g)-1)*g[0]['size'] for g in groups)
            self.summary.setText(f'Групп — {len(groups):,}     Повторных копий — {count:,}     Объём — {size_text(size)}'.replace(',',' '))
            row = next((i for i,g in enumerate(groups) if g[0]['content_hash']==digest),min(row,len(groups)-1))
            self.list.setCurrentIndex(self.model.index(row))

    def group(self):
        i = self.list.currentIndex().row()
        return self.model.groups[i] if 0<=i<len(self.model.groups) else []

    def show_group(self,*_):
        self.files.clear()
        self.preview.clear()
        for file in self.group():
            item = QTreeWidgetItem([file['filename'],str(Path(file['path']).parent)])
            item.setData(0,Qt.UserRole,file)
            for column in (0,1):
                item.setToolTip(column,file['path'])
            self.files.addTopLevelItem(item)
            if (self.preview.pixmap() is None or self.preview.pixmap().isNull()) and file['thumbnail']:
                pixmap = QPixmap(file['thumbnail'])
                if not pixmap.isNull():
                    self.preview.setPixmap(pixmap.scaled(530,250,Qt.KeepAspectRatio,Qt.SmoothTransformation))
        self.update_buttons()

    def selected(self):
        selected = self.files.selectedItems()
        return selected[0].data(0,Qt.UserRole) if selected else None

    def update_buttons(self):
        active = bool(self.selected()) and self.owner.trash_progress is None
        self.keep.setEnabled(active)
        self.location.setEnabled(active)

    def reveal(self):
        import subprocess
        if file := self.selected():
            try:
                subprocess.Popen(['explorer.exe','/select,',file['path']])
            except OSError as exc:
                QMessageBox.warning(self,'Проводник',str(exc))

    def confirm_keep(self):
        file = self.selected()
        group = self.group()
        if not file or len(group)<2:
            return
        others = [a for a in group if a['id']!=file['id']]
        names = '\n'.join(a['path'] for a in others[:6])+('\n…' if len(others)>6 else '')
        text = f"Оставить файл\n{file['path']}\n\nВ корзину FotoArchive ({len(others)})\n{names}"
        if confirm(self,'Проверить и переместить копии?',text,'Проверить и переместить'):
            def guard(asset):
                return asset['id'],asset['version'],asset['content_hash']
            self.owner.start_trash('duplicates',[guard(file),*map(guard,others)],self)
