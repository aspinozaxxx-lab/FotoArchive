"""Shared shell for the library, light table and culling workspace."""
from PySide6.QtCore import Qt, QPoint, QRectF, QSize, QEvent
from PySide6.QtGui import (QColor, QPainter, QPalette, QRadialGradient, QShortcut,
                           QKeySequence, QActionGroup, QPen)
from PySide6.QtWidgets import (QApplication, QButtonGroup, QCheckBox, QComboBox,
    QFrame, QHBoxLayout, QLabel, QLineEdit, QMenu, QPushButton, QSplitter, QWidget)
from .icons import symbol_icon

THEMES = [('Полярное сияние','polar'),('Орбита','orbit'),('Как в Windows','system'),
          ('Светлое','light'),('Тёмное','dark')]
PALETTES = {
    'polar': ('#0e111c','#171c2c','#242a3e','#f4f6ff','#bac4dc','#32394e','#65e4db','#a18aff','#10272d'),
    'orbit': ('#0b0e10','#181e20','#282f32','#f6faf8','#c0cfcb','#373f42','#cbfb72','#5ee8b7','#233318'),
    'dark': ('#22262a','#292d31','#353c41','#edf1f3','#b7c4c7','#465156','#78d4c6','#78d4c6','#0c3028'),
    'light': ('#f5f7fa','#ffffff','#e6ebf0','#1e2b38','#505e72','#d2dbe4','#0c726b','#125d84','#ffffff')
}


class StudioBackground(QWidget):
    colors = None

    def paintEvent(self,event):
        if not self.colors:
            return
        painter = QPainter(self)
        for x,y,r,color,alpha in [(0,0,510,self.colors[0],56),
                                   (.74,0,565,self.colors[1],72),(.10,1,365,self.colors[1],32)]:
            center = QPoint(int(self.width()*x),int(self.height()*y))
            gradient = QRadialGradient(center,r)
            tint = QColor(color)
            tint.setAlpha(alpha)
            gradient.setColorAt(0,tint)
            tint.setAlpha(0)
            gradient.setColorAt(1,tint)
            painter.fillRect(event.rect(),gradient)
        painter.end()


class Iris(QWidget):
    def paintEvent(self,event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.translate(self.width()/2,self.height()/2)
        tint = self.palette().highlight().color()
        for i in range(6):
            painter.setBrush(tint.lighter(100+6*i))
            painter.setPen(QPen(self.palette().window(),.8))
            painter.drawRoundedRect(QRectF(-10,-11,15,5.6),2.6,2.6)
            painter.rotate(60)
        painter.end()


class Studio:
    @staticmethod
    def icon_button(icon,title,check=False):
        button = QPushButton(symbol_icon(icon),'')
        button.setIconSize(QSize(18,18))
        button.setFixedSize(28,28)
        button.setObjectName('icon')
        button.setToolTip(title)
        button.setAccessibleName(title)
        button.setCheckable(check)
        return button

    def build_header(self,outer):
        head = QFrame()
        head.setObjectName('masthead')
        outer.addWidget(head)
        header = QHBoxLayout(head)
        header.setContentsMargins(9,2,9,2)
        header.setSpacing(5)
        logo = Iris()
        logo.setFixedSize(29,30)
        header.addWidget(logo)
        self.brand = QLabel('FotoArchive')
        self.brand.setObjectName('brand')
        header.addWidget(self.brand)
        self.sidebar_toggle = self.icon_button('sidebar','Панель навигации',True)
        header.addWidget(self.sidebar_toggle)
        header.addSpacing(8)
        self.view_mode = QComboBox(head)
        self.view_mode.hide()
        self.mode_group = QButtonGroup(self)
        selector = QFrame()
        selector.setObjectName('modes')
        group = QHBoxLayout(selector)
        group.setSpacing(1)
        group.setContentsMargins(2,1,2,1)
        for i,(icon,name) in enumerate([('books','Библиотека'),('table','Световой стол'),('pick','Отбор')]):
            self.view_mode.addItem(name)
            item = QPushButton(symbol_icon(icon),name)
            item.setCheckable(True)
            item.setToolTip(name)
            item.setAccessibleName(name)
            self.mode_group.addButton(item,i)
            group.addWidget(item)
        self.mode_group.button(0).setChecked(True)
        self.mode_group.idClicked.connect(self.view_mode.setCurrentIndex)
        self.view_mode.currentIndexChanged.connect(lambda i:self.mode_group.button(i).setChecked(True))
        header.addWidget(selector)
        header.addSpacing(12)
        self.search_box = QLineEdit()
        self.search_box.setObjectName('searchBox')
        self.search_box.setPlaceholderText('Поиск по архиву     Ctrl K')
        self.search_box.setMinimumWidth(90)
        self.search_box.setFixedHeight(28)
        self.search_box.setClearButtonEnabled(True)
        find = self.search_box.addAction(symbol_icon('search'), QLineEdit.LeadingPosition)
        find.setToolTip('Найти')
        find.triggered.connect(self.search)
        self.search_box.returnPressed.connect(self.search)
        self.search_box.textEdited.connect(self.edit_query)
        QShortcut(QKeySequence('Ctrl+K'),self,activated=lambda:self.focus_filter(self.search_box))
        header.addWidget(self.search_box,1)
        self.filters_button = self.icon_button('filters','Перейти к фильтрам под папками')
        self.filters_button.clicked.connect(self.toggle_filters)
        self.details_toggle = self.icon_button('details','Сведения',True)
        self.library_menu = self.icon_button('more','Меню и оформление')
        for button in (self.filters_button,self.details_toggle,self.library_menu):
            header.addWidget(button)
        self.complex_check = QCheckBox('Проверять условия на фото')
        self.complex_check.setToolTip('Проверить количество, действия и исключения после поиска.')
        self.summary = QLabel('Открываю каталог…',head)
        self.summary.hide()
        self.rotation_button = QPushButton('Поворот фото',head)
        self.rotation_button.clicked.connect(self.orientation_dialog)
        self.rotation_button.hide()
        self.back_button = QPushButton(head)
        self.forward_button = QPushButton(head)
        self.back_button.hide()
        self.forward_button.hide()
        head.installEventFilter(self)
        self.masthead = head

    def eventFilter(self,obj,event):
        if event.type()==QEvent.Resize and obj is getattr(self,'masthead',None):
            self.fit_header(event.size().width())
        return super().eventFilter(obj,event)

    def fit_header(self,width):
        self.brand.setVisible(width>=820)
        for item in self.mode_group.buttons():
            item.setText(item.accessibleName() if width>=940 else '')

    def sort_menu_button(self):
        self.sort_button = self.icon_button('sort','Сортировка')
        popup = QMenu(self.sort_button)
        for i in range(self.sort_combo.count()):
            action = popup.addAction(self.sort_combo.itemText(i))
            action.setCheckable(True)
            action.triggered.connect(lambda checked=False,n=i:self.sort_combo.setCurrentIndex(n))
        def sync():
            for i,action in enumerate(popup.actions()):
                action.setChecked(i==self.sort_combo.currentIndex())
        popup.aboutToShow.connect(sync)
        self.sort_button.setMenu(popup)
        return self.sort_button

    def install_rail(self,folder_layout):
        rail = self.sidebar_layout
        self.nav_group = QButtonGroup(self)
        for i,(icon,label) in enumerate([('collection','Весь архив'),('people','Люди'),('place','Места')]):
            button = QPushButton(symbol_icon(icon),label)
            button.setCheckable(True)
            button.setObjectName('nav')
            button.clicked.connect(lambda checked=False,n=i:self.rail_page(n))
            self.nav_group.addButton(button,i)
            rail.addWidget(button)
        self.nav_group.button(0).setChecked(True)
        title = QHBoxLayout()
        self.page_title = QPushButton('ПАПКИ')
        self.page_title.setObjectName('caption')
        self.page_title.clicked.connect(lambda:self.navigation_tabs.setCurrentIndex(0))
        title.addWidget(self.page_title,1)
        add = self.icon_button('plus','Добавить папки')
        add.clicked.connect(self.add_folder)
        title.addWidget(add)
        rail.addLayout(title)
        folder_layout.addWidget(self.subfolders)
        self.navigation_tabs.tabBar().hide()
        self.navigation_tabs.setMinimumHeight(128)
        self.rail_splitter = QSplitter(Qt.Vertical)
        self.rail_splitter.setObjectName('railDivider')
        self.rail_splitter.setChildrenCollapsible(False)
        self.rail_splitter.setHandleWidth(7)
        self.rail_splitter.addWidget(self.navigation_tabs)
        self.rail_splitter.addWidget(self.filter_page)
        self.rail_splitter.setStretchFactor(0,1)
        self.rail_splitter.setStretchFactor(1,0)
        self.rail_splitter.setSizes([320,242])
        rail.addWidget(self.rail_splitter,1)
        self.navigation_tabs.currentChanged.connect(self.sync_rail)
        self.sidebar_toggle.toggled.connect(self.sync_rail)
        self.collection_header(rail)
        self.collections_button.setObjectName('nav')
        self.collections_button.setToolTip('Все подборки и экспорт')
        self.recent = []
        for i in range(3):
            button = QPushButton()
            button.setObjectName('recent')
            button.hide()
            button.clicked.connect(lambda checked=False,n=i:self.open_collection(self.collections[n]['id']))
            self.recent.append(button)
            rail.addWidget(button)
        rail.addWidget(self.add_button)
        self.add_button.setObjectName('nav')
        self.trash_button.setObjectName('nav')
        rail.addWidget(self.trash_button)
        self.stacks_check.setIcon(symbol_icon('stack'))
        self.processing_toggle.setIcon(symbol_icon('process'))
        self.layout_button.setToolTip('Компоновка миниатюр')
        self.layout_button.setObjectName('icon')
        self.layout_button.setFixedSize(28,28)

    def update_recent(self):
        for i,btn in enumerate(self.recent):
            btn.setVisible(i<len(self.collections))
            if i<len(self.collections):
                record = self.collections[i]
                name = record['name']
                btn.setText(btn.fontMetrics().elidedText(name,Qt.ElideRight,122).replace('&','&&')+
                            '    '+str(record.get('total','')))
                btn.setToolTip(name)

    def sync_rail(self,*_):
        page = self.navigation_tabs.currentIndex()
        self.page_title.setText(['ПАПКИ','ЛЮДИ  /  К ПАПКАМ','МЕСТА  /  К ПАПКАМ'][page])
        self.nav_group.button(page).setChecked(True)

    def rail_page(self,index):
        self.navigation_tabs.setCurrentIndex(index)
        if index==0:
            self.folder_find.clear()
            self.set_workspace_state(dict(face_ids=[],presentation=self.presentation_options() | dict(expanded=[])))
            self.selected_people = []
            self.current_person_id = None
            self.face_picking = False
            self.update_face_panel(save=True)
            self.search()

    def toggle_filters(self):
        self.focus_filter(self.date_slider)

    def studio_menu(self,menu):
        themes = menu.addMenu('Оформление')
        self.theme_group = QActionGroup(self)
        for label,key in THEMES:
            action = themes.addAction(label)
            action.setCheckable(True)
            action.setData(key)
            self.theme_group.addAction(action)
            action.triggered.connect(lambda checked=False,k=key:self.apply_theme(k))
        menu.addAction('Подборки…',self.show_collections)
        menu.addAction('Корзина…',self.show_trash)
        menu.addAction('Сбросить поиск',self.clear_query)
        prev = menu.addAction('Назад по истории    Alt+←',self.back_button.click)
        nxt = menu.addAction('Вперёд по истории    Alt+→',self.forward_button.click)
        menu.aboutToShow.connect(lambda:prev.setEnabled(self.back_button.isEnabled()))
        menu.aboutToShow.connect(lambda:nxt.setEnabled(self.forward_button.isEnabled()))

    def apply_theme(self,theme,save=True):
        app = QApplication.instance()
        if theme=='system':
            key = 'dark' if app.styleHints().colorScheme()==Qt.ColorScheme.Dark else 'light'
        else:
            key = theme if theme in PALETTES else 'polar'
        bg,panel,soft,ink,muted,edge,accent,secondary,on = PALETTES[key]
        for action in self.theme_group.actions():
            action.setChecked(action.data()==theme)
        palette = QPalette()
        for role,color in [(QPalette.Window,bg),(QPalette.WindowText,ink),(QPalette.Base,panel),
                           (QPalette.AlternateBase,soft),(QPalette.Text,ink),(QPalette.Button,soft),
                           (QPalette.ButtonText,ink),(QPalette.Highlight,accent),(QPalette.HighlightedText,on),
                           (QPalette.PlaceholderText,muted),(QPalette.ToolTipBase,soft),(QPalette.ToolTipText,ink)]:
            palette.setColor(role,QColor(color))
        app.setPalette(palette)
        colors = (accent,secondary) if key in ('polar','orbit') else None
        self.centralWidget().colors = colors
        self.centralWidget().update()
        app.setStyleSheet(styles(bg,panel,soft,ink,muted,edge,accent,on))
        self.map_widget.set_theme(key!='light')
        if save:
            self.save_preferences(theme=theme,studio_theme=theme)


def rgba(color,opacity):
    c = QColor(color)
    return f'rgba({c.red()},{c.green()},{c.blue()},{opacity})'


def styles(bg,panel,soft,ink,muted,edge,accent,on):
    return f"""
    QWidget {{ font-family:'Segoe UI'; font-size: 13px; }}
    QMainWindow,QDialog {{ background:{bg}; }}
    QLabel#brand {{ font-size:17px; font-weight:700; }}
    QLabel#heading {{ font-size:16px; font-weight:600; }}
    QLabel#section {{ font-size:14px; font-weight:600; }}
    QLabel#muted {{ color:{muted}; font-size:12px; }}
    QFrame#masthead {{ background:{rgba(panel,75)}; border-bottom:1px solid {rgba(ink,19)}; }}
    QFrame#rail,QFrame#info {{ background:{rgba(panel,130)}; border:1px solid {rgba(ink,16)}; }}
    QFrame#panel {{ background:{panel}; border-radius:9px; }}
    QPushButton,QComboBox,QLineEdit,QAbstractSpinBox,QToolButton {{
        background:{soft}; border:1px solid transparent; padding:6px 9px; border-radius:7px; }}
    QPushButton:hover,QToolButton:hover,QComboBox:hover {{ background:{rgba(accent,34)}; border-color:{rgba(accent,80)}; }}
    QPushButton:disabled,QToolButton:disabled {{ color:{rgba(muted,130)}; }}
    QPushButton:checked,QPushButton:pressed {{ background:{rgba(accent,36)}; color:{accent}; border-color:{rgba(accent,110)}; }}
    QPushButton#primary {{ background:{accent}; color:{on}; font-weight:600; }}
    QPushButton#icon {{ background:transparent; padding:3px; }}
    QPushButton#icon:hover,QPushButton#icon:checked {{ background:{rgba(accent,32)}; }}
    QPushButton#icon::menu-indicator {{ width:0; }}
    QPushButton#nav,QPushButton#caption,QPushButton#recent {{ background:transparent; text-align:left; padding:6px; }}
    QPushButton#caption {{ font-size:11px; font-weight:600; letter-spacing:1px; color:{muted}; }}
    QPushButton#recent {{ padding:5px 12px; }}
    QPushButton#nav:hover,QPushButton#recent:hover {{ background:{soft}; }}
    QPushButton#nav:checked {{ background:{rgba(accent,30)}; color:{accent}; border-left:3px solid {accent}; }}
    QFrame#modes,QFrame#segments {{ background:{rgba(bg,175)}; border-radius:11px; }}
    QFrame#segments {{ background:{rgba(ink,18)}; }}
    QFrame#modes QPushButton,QFrame#segments QPushButton {{ background:transparent; color:{muted}; padding:3px 9px; }}
    QFrame#galleryTools QPushButton,QFrame#galleryTools QComboBox,
    QScrollArea#activeFilters QPushButton {{ padding:3px 6px; font-size:12px; }}
    QFrame#galleryTools QPushButton#icon {{ padding:2px; }}
    QScrollArea#activeFilters QScrollBar:horizontal {{ height:5px; }}
    QFrame#modes QPushButton:hover,QFrame#segments QPushButton:hover {{ background:{rgba(ink,20)}; }}
    QFrame#modes QPushButton:checked,QFrame#segments QPushButton:checked {{
        background:{rgba(ink,32)}; color:{ink}; font-weight:600; }}
    QFrame#modes QPushButton:checked {{ border:1px solid {rgba(accent,142)}; }}
    QLineEdit#searchBox {{ background:{rgba(bg,146)}; padding:0 6px; border:1px solid {edge}; border-radius:12px; }}
    QLineEdit#searchBox:focus,QLineEdit:focus,QPushButton:focus {{ border-color:{accent}; }}
    QMenu,QToolTip,QComboBox QAbstractItemView {{ background:{panel}; color:{ink}; border:1px solid {edge}; padding:5px; }}
    QMenu::item {{ padding:7px 20px; border-radius:5px; }}
    QMenu::item:selected {{ background:{soft}; }}
    QMenu::separator {{ height:1px; background:{edge}; margin:4px; }}
    QTreeWidget,QListWidget,QTabWidget::pane,QScrollArea {{ background:transparent; border:0; }}
    QTreeWidget::item,QListWidget::item {{ padding:5px 2px; border-radius:5px; }}
    QTreeWidget::branch:selected {{ background:{panel}; }}
    QTreeWidget::item:hover,QListWidget::item:hover {{ background:{soft}; }}
    QTreeWidget::item:selected,QListWidget::item:selected {{ background:{rgba(accent,36)}; color:{accent}; }}
    QSplitter::handle {{ background:transparent; width:3px; }}
    QSplitter::handle:hover {{ background:{edge}; }}
    QSplitter#railDivider::handle:vertical {{ height:7px; background:{edge}; margin:3px 2px; }}
    QSplitter#railDivider::handle:vertical:hover {{ background:{accent}; }}
    QWidget#inlineFilters {{ background:{rgba(panel,75)}; border-radius:8px; }}
    QWidget#inlineFilters QDateEdit,QWidget#inlineFilters QComboBox {{ padding:4px 2px; font-size:12px; }}
    QWidget#inlineFilters QPushButton {{ padding:5px 3px; }}
    QWidget#inlineFilters QCheckBox {{ padding:2px 0; font-size:12px; }}
    QTreeWidget::item {{ padding:4px 1px; }}
    QListView#photoGallery {{ border:0; background:{bg}; }}
    QSlider::groove:horizontal {{ height:4px; border-radius:2px; background:{edge}; }}
    QSlider::handle:horizontal {{ background:{accent}; width:14px; margin:-5px 0; border-radius:7px; }}
    QScrollBar:vertical {{ border:0; width:10px; background:transparent; }}
    QScrollBar::handle:vertical {{ background:{rgba(muted,94)}; min-height:28px; border-radius:4px; }}
    QScrollBar::handle:vertical:hover {{ background:{accent}; }}
    QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical {{ height:0; }}
    QScrollBar::add-page:vertical,QScrollBar::sub-page:vertical {{ background:transparent; }}
    QProgressBar {{ border:0; border-radius:4px; background:{edge}; text-align:center; }}
    QProgressBar::chunk {{ background:{accent}; border-radius:4px; }}
    """
