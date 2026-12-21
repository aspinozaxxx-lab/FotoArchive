from PySide6.QtWidgets import QMenu
from fotoarchive.config import Settings
from fotoarchive.ui import MainWindow
from fotoarchive.preferences import Preferences
from test_canvas_v071 import photo
from test_smooth_scroll import wheel, settle
from test_ui import FakeBackend


def test_studio_navigation_theme_and_wheel(qtbot,tmp_path):
    cfg = Settings(data_dir=tmp_path)
    Preferences(tmp_path).save(thumbnail_size=173,layout_mode=1,theme='dark',studio_theme='orbit')
    w = MainWindow(cfg,FakeBackend())
    qtbot.addWidget(w)
    w.resize(1080,745)
    w.show()
    w.on_event(dict(type='results',id=w.request_id,items=[photo(i+1) for i in range(200)],total=200))
    assert w.palette().window().color().name()=='#0e111c'
    assert not any(a.text()=='Оформление' for menu in w.findChildren(QMenu) for a in menu.actions())
    assert w.gallery.mosaic
    assert w.thumbnail_size.value()==173
    qtbot.waitUntil(lambda:w.gallery.verticalScrollBar().maximum()>2000)
    wheel(w.gallery)
    assert 20<settle(qtbot,w.gallery)<200
    w.filters_button.click()
    assert w.filter_page.isVisible()
    w.filters_button.click()
    assert w.folder_tree.isVisible()
    w.gallery.setCurrentIndex(w.model.index(1))
    w.mode_group.button(2).click()
    wheel(w.culling.film)
    assert w.gallery.currentIndex().row()==2
    wheel(w.culling.film,120)
    assert w.gallery.currentIndex().row()==1
    w.mode_group.button(0).click()
    assert w.gallery.currentIndex().row()==1
    w.layout_combo.setCurrentIndex(2)
    w.close()
    again = MainWindow(cfg,FakeBackend())
    qtbot.addWidget(again)
    assert again.palette().window().color().name()=='#0e111c'
    assert not {'theme','studio_theme'}.intersection(again.preferences.values)
    assert again.layout_combo.currentIndex()==2 and again.thumbnail_size.value()==173
    again.close()
