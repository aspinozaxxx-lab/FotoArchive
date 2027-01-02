"""Dialogs for saved selections, export and the private recycle bin."""
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, QThread, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QFileDialog, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMessageBox, QProgressBar, QPushButton, QTableView, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout)


def confirm(parent, title, text, label):
    dialog = QMessageBox(QMessageBox.Warning,title,text,parent=parent)
    dialog.setTextFormat(Qt.PlainText)
    action = dialog.addButton(label, QMessageBox.DestructiveRole)
    cancel = dialog.addButton('Отмена', QMessageBox.RejectRole)
    dialog.setDefaultButton(cancel)
    dialog.setEscapeButton(cancel)
    dialog.exec()
    return dialog.clickedButton() is action


def plain(text=''):
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    return label


def button(layout, text, callback, primary=False):
    widget = QPushButton(text)
    widget.setAutoDefault(False)
    if primary:
        widget.setObjectName('primary')
    widget.clicked.connect(callback)
    layout.addWidget(widget)
    return widget


class ExportThread(QThread):
    progress = Signal(int,int,str)

    def __init__(self, parent, cfg, key, folder, mode):
        super().__init__(parent)
        self.args = cfg,key,folder,mode

    def run(self):
        from .export import export_collection
        try:
            self.result = export_collection(*self.args, self.progress.emit, self.isInterruptionRequested)
        except Exception as exc:
            self.result = dict(total=0, success=0, failed=1, errors=[str(exc)], cancelled=False)


class ExportDialog(QDialog):
    def __init__(self, parent, cfg, record):
        super().__init__(parent)
        self.cfg, self.key, self.worker = cfg, record['id'], None
        self.setWindowTitle('Экспорт подборки')
        self.resize(550,250)
        layout = QVBoxLayout(self)
        layout.addWidget(plain(f"«{record['name']}»   ·   Фото {record['total']-record['videos']}   ·   Видео {record['videos']}"))
        self.mode = QComboBox()
        self.mode.addItem('Оригиналы  ·  копировать без изменений','original')
        self.mode.addItem('Фото в JPG  ·  полное разрешение, качество 97%','jpeg')
        layout.addWidget(self.mode)
        layout.addWidget(plain('Видео и готовые JPEG копируются без перекодирования. Если имя занято, к нему добавится номер.'))
        row = QHBoxLayout()
        layout.addLayout(row)
        self.path = QLineEdit()
        self.path.setPlaceholderText('Папка для экспорта')
        self.path.setReadOnly(True)
        row.addWidget(self.path)
        self.browse = button(row,'Выбрать папку…',self.choose)
        self.progress = QProgressBar()
        self.progress.hide()
        layout.addWidget(self.progress)
        self.message = plain()
        layout.addWidget(self.message)
        bottom = QHBoxLayout()
        layout.addLayout(bottom)
        self.open = button(bottom,'Открыть папку',self.open_folder)
        self.open.hide()
        bottom.addStretch()
        self.cancel = button(bottom,'Отмена',self.reject)
        self.start = button(bottom,'Экспортировать',self.export,True)
        self.start.setEnabled(False)

    def choose(self):
        directory = QFileDialog.getExistingDirectory(self,'Папка для экспорта',self.path.text())
        if directory:
            self.path.setText(str(Path(directory)))
            self.start.setEnabled(True)

    def open_folder(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(self.path.text()))

    def export(self):
        if self.worker or not self.path.text():
            return
        self.worker = ExportThread(self,self.cfg,self.key,self.path.text(),self.mode.currentData())
        self.worker.progress.connect(self.update_progress)
        self.worker.finished.connect(self.finished_export)
        for ctrl in (self.browse,self.mode,self.start):
            ctrl.setEnabled(False)
        self.progress.setRange(0,0)
        self.progress.show()
        self.message.setText('Подготовка файлов…')
        self.worker.start()

    def update_progress(self, done, total, filename):
        self.progress.setRange(0,total)
        self.progress.setValue(done)
        self.message.setText(f'{done} из {total}  ·  {filename}')

    def finished_export(self):
        result = self.worker.result
        self.worker.deleteLater()
        self.worker = None
        self.progress.hide()
        self.start.hide()
        self.cancel.setText('Закрыть')
        self.cancel.setEnabled(True)
        self.open.setVisible(bool(result['success']))
        label = 'Экспорт остановлен' if result['cancelled'] else 'Экспорт завершён'
        self.message.setText(f"{label}. Сохранено {result['success']} из {result['total']}. Ошибок — {result['failed']}.")
        if result['errors']:
            QMessageBox.warning(self,'Не удалось экспортировать','\n'.join(result['errors']))

    def reject(self):
        if self.worker:
            self.worker.requestInterruption()
            self.cancel.setEnabled(False)
            self.message.setText('Останавливаю экспорт…')
            return
        super().reject()


class CollectionsDialog(QDialog):
    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self.setWindowTitle('Мои подборки')
        self.resize(660,430)
        layout = QVBoxLayout(self)
        self.note = plain()
        layout.addWidget(self.note)
        self.tree = QTreeWidget()
        self.tree.setRootIsDecorated(False)
        self.tree.setHeaderLabels(['Название','Фото','Видео'])
        self.tree.header().setStretchLastSection(False)
        self.tree.header().setSectionResizeMode(0,QHeaderView.Stretch)
        self.tree.setColumnWidth(1,85)
        self.tree.setColumnWidth(2,85)
        self.tree.itemDoubleClicked.connect(self.open_selected)
        self.tree.currentItemChanged.connect(self.update_buttons)
        layout.addWidget(self.tree,1)
        bottom = QHBoxLayout()
        layout.addLayout(bottom)
        button(bottom,'Создать…',lambda:owner.name_collection(self))
        self.rename = button(bottom,'Переименовать…',lambda:owner.name_collection(self,self.current()))
        self.remove = button(bottom,'Удалить…',self.delete)
        bottom.addStretch()
        self.export = button(bottom,'Экспорт…',self.export_selected)
        self.view = button(bottom,'Открыть',self.open_selected,True)
        self.reload(owner.collection_id)

    def reload(self, select=''):
        key = select or (self.current() or {}).get('id')
        self.tree.clear()
        chosen = None
        for record in self.owner.collections:
            item = QTreeWidgetItem([record['name'],str(record['total']-record['videos']),str(record['videos'])])
            item.setData(0,Qt.UserRole,record)
            item.setToolTip(0,record['name'])
            self.tree.addTopLevelItem(item)
            if record['id'] == key:
                chosen = item
        self.tree.setCurrentItem(chosen or self.tree.topLevelItem(0))
        self.note.setText('Подборки сохраняются автоматически. Один файл может входить в несколько подборок.'
                          if self.owner.collections else 'Создайте подборку, затем выделите фото и видео в каталоге и нажмите «В подборку».')
        self.update_buttons()

    def current(self):
        item = self.tree.currentItem()
        return item.data(0,Qt.UserRole) if item else None

    def update_buttons(self):
        record = self.current()
        for ctrl in (self.rename,self.remove,self.view):
            ctrl.setEnabled(bool(record))
        self.export.setEnabled(bool(record and record['total']))

    def open_selected(self,*_):
        if record := self.current():
            self.accept()
            self.owner.open_collection(record['id'])

    def export_selected(self):
        if record := self.current():
            ExportDialog(self,self.owner.cfg,record).exec()

    def delete(self):
        record = self.current()
        if record and confirm(self,'Удалить подборку?',f"Подборка «{record['name']}» исчезнет. Все файлы останутся на своих местах.",'Удалить подборку'):
            self.owner.edit_collection('delete',record['id'])


class TrashModel(QAbstractTableModel):
    headers = ('Файл','Исходная папка','В корзине с','Размер')

    def __init__(self,parent):
        super().__init__(parent)
        self.rows = []

    def rowCount(self,parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self,parent=QModelIndex()):
        return len(self.headers)

    def headerData(self,section,orientation,role):
        if orientation==Qt.Horizontal and role==Qt.DisplayRole:
            return self.headers[section]

    def data(self,index,role=Qt.DisplayRole):
        if not index.isValid():
            return
        row = self.rows[index.row()]
        if role == Qt.ToolTipRole:
            return row['original']
        if role == Qt.DisplayRole:
            return (row['filename'],row['folder'],datetime.fromtimestamp(row['moved']).strftime('%d.%m.%Y %H:%M'),
                    f"{row['size']/1048576:.1f} МБ")[index.column()]


class TrashDialog(QDialog):
    def __init__(self,owner):
        super().__init__(owner)
        self.owner = owner
        self.setWindowTitle('Корзина FotoArchive')
        self.resize(960,510)
        layout = QVBoxLayout(self)
        self.note = plain('Загружаю список…')
        layout.addWidget(self.note)
        middle = QHBoxLayout()
        layout.addLayout(middle,1)
        self.table = QTableView()
        self.model = TrashModel(self)
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.verticalHeader().hide()
        self.table.setShowGrid(False)
        self.table.setColumnWidth(0,170)
        self.table.setColumnWidth(2,145)
        self.table.horizontalHeader().setSectionResizeMode(1,QHeaderView.Stretch)
        middle.addWidget(self.table,1)
        self.image = QLabel()
        self.image.setFixedWidth(200)
        self.image.setAlignment(Qt.AlignCenter)
        middle.addWidget(self.image)
        bottom = QHBoxLayout()
        layout.addLayout(bottom)
        self.count = QLabel()
        bottom.addWidget(self.count)
        bottom.addStretch()
        self.purge = button(bottom,'Удалить окончательно…',lambda:self.apply('purge'))
        self.restore = button(bottom,'Восстановить',lambda:self.apply('restore'),True)
        button(bottom,'Закрыть',self.reject)
        self.table.selectionModel().selectionChanged.connect(self.selected)
        self.table.selectionModel().currentChanged.connect(self.preview)
        self.selected()

    def reload(self,rows):
        self.model.beginResetModel()
        self.model.rows = rows
        self.model.endResetModel()
        self.image.clear()
        self.note.setText(f'Файлов в корзине — {len(rows)}. Для восстановления выберите один или несколько файлов.'
                          if rows else 'Корзина пуста')
        self.selected()

    def preview(self,index):
        self.image.clear()
        if index.isValid():
            path = self.model.rows[index.row()]['thumbnail']
            if path:
                pix = QPixmap(path)
                if not pix.isNull():
                    self.image.setPixmap(pix.scaled(200,280,Qt.KeepAspectRatio,Qt.SmoothTransformation))

    def selected(self):
        count = sum(r.height() for r in self.table.selectionModel().selection())
        self.count.setText(f'Выбрано — {count}')
        self.restore.setEnabled(bool(count))
        self.purge.setEnabled(bool(count))

    def apply(self,operation):
        rows = [self.model.rows[index.row()] for index in self.table.selectionModel().selectedRows()]
        if not rows:
            return
        if operation=='purge':
            names = '\n'.join(row['original'] for row in rows[:4]) + ('\n…' if len(rows)>4 else '')
            if not confirm(self,'Удалить окончательно?',f'Файлов к удалению — {len(rows)}. Восстановить их из корзины будет невозможно.\n\n{names}','Удалить навсегда'):
                return
        self.owner.start_trash(operation,[(r['id'],r['token']) for r in rows],self)
