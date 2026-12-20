"""Shared actions for selection, the viewer and the two library dialogs."""
from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QInputDialog, QMenu,
    QMessageBox, QPushButton, QProgressDialog)

from .collection_dialogs import CollectionsDialog, ExportDialog, TrashDialog, confirm
from .icons import symbol_icon


class CollectionActions:
    def collection_header(self, header):
        self.collection_id = ''
        self.collections = []
        self.collections_dialog = self.trash_dialog = self.trash_progress = None
        self.duplicates = self.duplicate_dialog = None
        self.duplicate_error = ''
        self.collections_button = QPushButton(symbol_icon('collection'),'Подборки')
        self.collections_button.clicked.connect(self.show_collections)
        header.addWidget(self.collections_button)
        self.trash_button = QPushButton(symbol_icon('trash'),'Корзина')
        self.trash_button.clicked.connect(self.show_trash)
        header.addWidget(self.trash_button)

    def selection_tools(self, row):
        self.export_button = QPushButton('Экспорт…')
        self.export_button.clicked.connect(self.export_current)
        self.remove_button = QPushButton('Убрать')
        self.remove_button.setToolTip('Убрать из подборки. Файлы останутся в каталоге.')
        self.remove_button.clicked.connect(self.remove_members)
        self.add_button = QPushButton(symbol_icon('add_collection'),'В подборку')
        self.add_button.setToolTip('Добавить выбранные файлы в подборку. Для нескольких файлов используйте Ctrl или Shift.')
        self.add_button.clicked.connect(lambda:self.show_add_menu(self.add_button))
        self.bin_button = QPushButton(symbol_icon('trash'),'')
        self.bin_button.setAccessibleName('Переместить в корзину FotoArchive')
        self.bin_button.setToolTip('В корзину FotoArchive · Delete')
        self.bin_button.clicked.connect(self.trash_selected)
        for ctrl in (self.export_button,self.remove_button,self.add_button,self.bin_button):
            row.addWidget(ctrl)

    def install_selection(self):
        self.gallery.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.gallery.selectionModel().selectionChanged.connect(self.update_selection)
        self.model.modelReset.connect(self.update_selection)
        for key,callback in [('Delete',self.trash_selected),('Ctrl+B',lambda:self.show_add_menu(self.add_button))]:
            shortcut = QShortcut(QKeySequence(key),self.gallery,activated=callback)
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        self.update_selection()

    def update_selection(self):
        count = sum(r.height() for r in self.gallery.selectionModel().selection())
        self.add_button.setText('В подборку' + (f' · {count}' if count>1 else ''))
        self.export_button.setVisible(bool(self.collection_id))
        self.remove_button.setVisible(bool(self.collection_id))
        for ctrl in (self.add_button,self.remove_button,self.bin_button):
            ctrl.setEnabled(bool(count))

    def selection_items(self):
        if self.loading:
            return []
        rows = self.gallery.selectionModel().selection()
        try:
            return [self.model.identities[i] for r in rows for i in range(r.top(),r.bottom()+1)]
        except KeyError:
            self.message.setText('Выделение обновляется. Повторите выбор после загрузки кадров.')
            return []

    def show_collections(self):
        self.collections_dialog = CollectionsDialog(self)
        self.backend.send(action='library_collections')
        self.collections_dialog.exec()
        self.collections_dialog.deleteLater()
        self.collections_dialog = None

    def show_trash(self):
        self.trash_dialog = TrashDialog(self)
        self.backend.send(action='library_trash_list')
        self.trash_dialog.exec()
        self.trash_dialog.deleteLater()
        self.trash_dialog = None

    def show_duplicates(self):
        from .duplicate_dialog import DuplicateDialog
        self.duplicate_dialog = DuplicateDialog(self)
        if hasattr(self.backend,'duplicates'):
            self.backend.duplicates.request()
        self.duplicate_dialog.exec()
        self.duplicate_dialog.deleteLater()
        self.duplicate_dialog = None

    def open_collection(self, cid):
        self.current_person_id = None
        self.face_picking = False
        options = self.presentation_options() | dict(stacks=False,expanded=[])
        self.set_workspace_state(dict(filters=dict(collection_id=cid),face_ids=[],presentation=options))
        self.update_face_panel(save=True)
        self.search()

    def clear_collection(self):
        self.collection_id = ''
        self.search()

    def current_collection(self):
        return next((c for c in self.collections if c['id']==self.collection_id),None)

    def export_current(self):
        if record := self.current_collection():
            ExportDialog(self,self.cfg,record).exec()

    def edit_collection(self, operation, cid='', items=(), name=''):
        self.backend.send(action='library_collection_edit', operation=operation,
                          collection_id=cid, items=items, name=name,serial='collections')

    def name_collection(self, parent, record=None, items=()):
        name,ok = QInputDialog.getText(parent,'Переименовать подборку' if record else 'Новая подборка',
                                      'Название подборки',text=record['name'] if record else '')
        if ok:
            self.edit_collection('rename' if record else 'create',record['id'] if record else '',items,name)

    def add_actions(self, menu, parent, items):
        menu.addAction('Новая подборка…',lambda:self.name_collection(parent,items=items))
        if self.collections:
            menu.addSeparator()
        for record in self.collections:
            label = record['name'].replace('&','&&') + f"  ·  {record['total']}"
            menu.addAction(label,lambda cid=record['id']:self.edit_collection('add',cid,items))

    def show_add_menu(self, button, asset=None):
        items = [(asset['id'],asset['version'])] if asset else self.selection_items()
        if items:
            menu = QMenu(button)
            self.add_actions(menu,button.window(),items)
            menu.exec(button.mapToGlobal(button.rect().bottomLeft()))
            menu.deleteLater()

    def remove_members(self):
        if self.collection_id and (items := self.selection_items()):
            self.edit_collection('remove',self.collection_id,items)

    def trash_selected(self):
        if self.trash_progress or not (items := self.selection_items()):
            return
        text = f'Переместить в корзину FotoArchive выбранные файлы ({len(items)})?'
        if len(items)==1:
            asset = self.model.asset(self.gallery.selectionModel().selection()[0].top())
            if asset:
                text = f"Переместить «{asset['filename']}» в корзину FotoArchive?"
        text += '\n\nОригиналы будут перемещены из исходных папок. Их можно восстановить вместе с подборками.'
        if self.stacks_check.isChecked():
            text += '\nВ свёрнутых стопках затрагивается только обложка.'
        if confirm(self,'В корзину FotoArchive',text,'Переместить в корзину'):
            self.start_trash('move',items,self)

    def start_trash(self,operation,items,parent):
        if self.trash_progress or not items:
            return
        label = dict(move='Перемещение в корзину',restore='Восстановление',purge='Окончательное удаление',
                     duplicates='Проверка содержимого и перемещение копий')[operation]
        dialog = QProgressDialog(label,'',0,len(items),parent)
        dialog.setWindowTitle('FotoArchive')
        dialog.setCancelButton(None)
        dialog.setWindowModality(Qt.ApplicationModal)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        dialog.setMinimumDuration(0)
        dialog.setValue(0)
        self.trash_progress = dialog
        self.backend.send(action='trash',operation=operation,items=items)

    def collection_event(self,event):
        kind = event['type']
        if kind=='fatal' and self.trash_progress:
            self.trash_progress.hide()
            self.trash_progress.deleteLater()
            self.trash_progress = None
            return False
        if kind=='library_pick_page':
            self.culling.receive(event)
            return True
        if kind in ('duplicate_groups','duplicate_error'):
            self.duplicates = event.get('groups')
            self.duplicate_error = event.get('message','')
            if self.duplicate_dialog:
                self.duplicate_dialog.reload()
        elif kind in ('library_collections','library_collection_edit'):
            self.collections = event['collections']
            self.update_recent()
            self.trash_button.setText('Корзина' + (f" · {event['trash_count']}" if event['trash_count'] else ''))
            cid = event.get('collection_id','')
            self.culling.sync(cid if event.get('operation')=='create' else '')
            if self.collections_dialog:
                self.collections_dialog.reload(cid)
            if self.collection_id and not self.current_collection():
                self.clear_collection()
            elif self.collection_id:
                self.refresh_chips()
                if cid==self.collection_id and event.get('changed'):
                    self.search(preserve_position=True)
            if kind=='library_collection_edit':
                count = event['changed']
                self.message.setText(dict(create=f'Подборка создана. Добавлено файлов — {count}.',
                    add=f'Добавлено в подборку — {count}.' if count else 'Выбранные файлы уже в этой подборке.',
                    rename='Название сохранено',delete='Подборка удалена. Файлы сохранены.',
                    remove=f'Убрано из подборки — {count}.')[event['operation']])
        elif kind=='library_error' and event.get('serial')=='collections':
            self.culling.refresh()
            QMessageBox.warning(QApplication.activeModalWidget() or self,'Подборки',event['message'])
        elif kind=='library_trash_list':
            if self.trash_dialog:
                self.trash_dialog.reload(event['items'])
        elif kind=='trash_progress':
            if self.trash_progress:
                self.trash_progress.setValue(event['done'])
        elif kind in ('trash_done','trash_error'):
            if self.trash_progress:
                self.trash_progress.hide()
                self.trash_progress.deleteLater()
                self.trash_progress = None
            self.backend.send(action='library_collections')
            if self.trash_dialog:
                self.backend.send(action='library_trash_list')
            if kind=='trash_done':
                self.search(preserve_position=True)
                self.backend.send(action='facets')
                label = dict(move='В корзине',duplicates='Копий в корзине',purge='Удалено окончательно',restore='Восстановлено')[event['operation']]
                self.message.setText(f"{label} — {event['success']}.")
            if self.duplicate_dialog:
                self.duplicate_dialog.files.clearSelection()
                self.duplicate_dialog.update_buttons()
            if kind=='trash_error' or event.get('failed'):
                message = event.get('message') or f"Выполнено — {event['success']}. Ошибок — {event['failed']}.\n"+'\n'.join(event['errors'])
                QMessageBox.warning(self.trash_dialog or self.duplicate_dialog or self,'Корзина FotoArchive',message)
        else:
            return False
        return True
