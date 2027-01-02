from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication

from fotoarchive.config import Settings
from fotoarchive.ui import MainWindow
from test_canvas_v071 import photo
from test_ui import FakeBackend


def test_hover_one_live_tile_then_move_scroll_and_reset(qtbot,tmp_path):
    from fotoarchive.playback_smoke import make_clip
    clip = tmp_path/'sample.mov'
    make_clip(clip)
    window = MainWindow(Settings(data_dir=tmp_path),FakeBackend())
    qtbot.addWidget(window)
    window.show()
    gallery = window.gallery
    model = window.model
    sample = photo(1)|dict(live_id=42,live_path=str(clip),live_version=1)
    items = [sample,photo(2),photo(3)|dict(media_kind='video')]+[photo(i) for i in range(4,100)]
    window.on_event(dict(type='results',id=window.request_id,items=items,total=len(items)))
    qtbot.wait(80)
    def hover(i):
        point = gallery.visualRect(model.index(i)).center()
        viewport = gallery.viewport()
        QApplication.sendEvent(viewport,QMouseEvent(QEvent.MouseMove,point,viewport.mapToGlobal(point),
                              Qt.NoButton,Qt.NoButton,Qt.NoModifier))
    for i in range(20):
        hover(i%2)
    assert not gallery.live_task
    hover(0)
    qtbot.waitUntil(lambda:model.live_frame is not None,timeout=5000)
    frame = model.index(0).data(model.PixmapRole)
    assert frame.cacheKey()==model.live_frame[1].cacheKey() and not model.index(1).data(model.PixmapRole)
    qtbot.waitUntil(lambda:model.live_frame[1].cacheKey()!=frame.cacheKey())
    hover(1)
    assert not model.live_frame and not gallery.live_task
    hover(2)
    qtbot.waitUntil(lambda:any(c['action']=='library_storyboard' for c in window.backend.sent))
    hover(0)
    gallery.verticalScrollBar().setValue(80)
    assert not gallery.hover_asset
    gallery.verticalScrollBar().setValue(0)
    hover(0)
    model.set_items(items)
    assert not gallery.live_task and not gallery.hover_delay.isActive()
    window.close()


def test_map_follows_view_and_releases_only_its_filter(qtbot,tmp_path,monkeypatch):
    from fotoarchive.map_view import MapView
    monkeypatch.setattr(MapView,'start',lambda self:None)
    window = MainWindow(Settings(data_dir=tmp_path),FakeBackend())
    qtbot.addWidget(window)
    window.show()
    window.place_query.setText('Москва')
    window.rail_page(2)
    assert window.map_panel.isVisible() and window.map_follow.isChecked()
    old = window.request_id
    for i in range(12):
        window.map_widget.change_view((i,50,45,65))
    qtbot.waitUntil(lambda:window.request_id>old)
    assert window.request_id==old+1
    assert window.geo_bounds==window.map_widget.visible_bounds()
    window.select_map_bounds('35,50,42,60')
    window.map_widget.change_view((0,0,45,65))
    qtbot.wait(280)
    assert window.geo_bounds=='35,50,42,60' and not window.map_follow.isChecked()
    window.map_follow.click()
    assert window.geo_bounds==window.map_widget.visible_bounds()
    window.map_toggle.setChecked(False)
    assert not window.geo_bounds and window.filters()['place']=='Москва'
    window.close()
