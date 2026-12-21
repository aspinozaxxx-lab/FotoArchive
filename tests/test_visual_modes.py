import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QListView
from fotoarchive.browse_reader import BrowseViews
from fotoarchive.config import EMBED_VERSION
from fotoarchive.library import Library
from fotoarchive.mosaic import Mosaic
from fotoarchive.ui import MainWindow
from test_canvas_v071 import photo
from test_workspace_v07 import catalog, session
from test_ui import FakeBackend


def seed_vectors(cat, entries):
    with cat.db:
        for i,v in entries:
            cat.db.execute("INSERT OR IGNORE INTO units(id,asset_id,kind) VALUES(?,?,'photo')",(f'{i}:photo',i))
            cat.db.execute("INSERT OR REPLACE INTO embeddings VALUES(?,1,?,?,?)",
                (f'{i}:photo',EMBED_VERSION,len(v),np.array(v,np.float32).tobytes()))
            cat.db.execute("UPDATE assets SET embed_version=? WHERE id=?",(EMBED_VERSION,i))


def test_visual_series_versions_covers_and_time_boundaries(catalog):
    db=catalog.db
    def series(**options):
        s=session(catalog,seconds=5,visual=True,**options)
        return next(a for a in s.page()['items'] if a['stack_key']=='b:1')
    with db:
        db.execute("UPDATE assets SET captured_at='2003-05-01T10:00:18' WHERE id=4")
        db.execute("INSERT INTO stack_covers VALUES('b:4',4)")
    assert series()['stack_count']==3
    seed_vectors(catalog,[(3,[1,0]),(4,[8,1])])
    assert series()['stack_count']==4
    assert series()['id']==4
    assert session(catalog,seconds=5,visual=False).page()['page_total']==7
    assert series(expanded=['b:1'])['stack_expanded']
    with db:
        db.execute("UPDATE assets SET captured_at='2003-05-01T10:00:19' WHERE id=4")
    assert series()['stack_count']==3
    with db:
        db.execute("UPDATE assets SET captured_at='2003-05-01T10:00:09',version=2 WHERE id=4")
    assert series()['stack_count']==3
    with db:
        db.execute("UPDATE assets SET version=1 WHERE id=4")
        db.execute('INSERT INTO stack_exclusions VALUES(4)')
    assert series()['stack_count']==3


def test_new_embeddings_invalidate_only_smart_map(catalog):
    with catalog.db:
        catalog.db.execute("UPDATE assets SET captured_at='2003-05-01T10:00:12' WHERE id=4")
    views = BrowseViews(catalog.cfg)
    def count():
        _,s,_=views.select(dict(id=1,filters={},presentation=dict(visual=True,seconds=5,stacks=True)),lambda:False)
        return s.page()['page_total']
    try:
        assert count()==7
        seed_vectors(catalog,[(3,[1,0]),(4,[2,0])])
        assert count()==6
    finally:
        views.close()


def test_visual_comparison_does_not_merge_different_scenes(catalog):
    with catalog.db:
        catalog.db.execute("UPDATE assets SET captured_at='2003-05-01T10:00:09' WHERE id=4")
    seed_vectors(catalog,[(3,[1,0]),(4,[0,1])])
    s=session(catalog,seconds=5,visual=True)
    assert s.page()['page_total']==7
    s.configure_presentation(dict(stacks=True,seconds=8,versions=True,visual=False))
    assert s.page()['page_total']==6


def test_mosaic_constant_space_geometry():
    for width in (160,440,1080,1520,3120):
        m=Mosaic(width,164)
        for i in [*range(64),200000]:
            r=m.rect(i,97)
            assert m.at(r.left(),r.top()+97)==i
            assert m.at(r.right(),r.bottom()+97)==i
            assert m.extent(i+1)>r.bottom()+97
            assert list(m.rows(r,97,i+1))==[i]


def test_workspaces_share_gallery_pin_and_pick(qtbot,catalog):
    cfg = catalog.cfg
    w=MainWindow(cfg,FakeBackend())
    qtbot.addWidget(w)
    w.show()
    assert w.gallery.mosaic
    w.layout_button.menu().actions()[0].trigger()
    w.on_event(dict(type='results',id=w.request_id,items=[photo(i+1) for i in range(12)],total=12))
    w.details_toggle.setChecked(True)
    w.pin_details.setChecked(True)
    w.view_mode.setCurrentIndex(1)
    qtbot.wait(80)
    assert w.gallery.mosaic and w.gallery.isVisible()
    for i in (0,1,2):
        idx=w.model.index(i)
        w.gallery.scrollTo(idx,QListView.PositionAtCenter)
        qtbot.mouseClick(w.gallery.viewport(),Qt.LeftButton,Qt.ControlModifier if i==2 else Qt.NoModifier,
                         w.gallery.visualRect(idx).center())
        assert w.selected_asset['id']==i+1
        assert w.details_panel.isVisible()
    assert len(w.selection_items())==2
    w.view_mode.setCurrentIndex(2)
    assert w.culling.film.isVisible()
    assert w.culling.film.currentIndex().row()==2
    assert len(w.selection_items())==2
    lib=Library(catalog)
    w.on_event(lib.command(dict(action='library_collection_edit',operation='create',name='Тест',items=[(2,1)])))
    def answer():
        cmd=next(c for c in reversed(w.backend.sent) if c['action']=='library_pick_page')
        w.on_event(lib.command(cmd))
    answer()
    assert w.culling.basket.rowCount()==1 and not w.culling.member
    w.culling.pick.click()
    w.on_event(lib.command(w.backend.sent[-1]))
    answer()
    assert w.culling.basket.rowCount()==2 and w.culling.member
    w.culling.go(1)
    assert w.selected_asset['id']==4 and w.details_panel.isVisible()
    w.view_mode.setCurrentIndex(0)
    assert not w.gallery.mosaic and w.gallery.currentIndex().row()==3
    assert w.details_panel.isVisible()
    w.layout_button.menu().actions()[3].trigger()
    assert w.gallery.mosaic
    w.close()
    again=MainWindow(cfg,FakeBackend())
    qtbot.addWidget(again)
    again.show()
    assert again.gallery.mosaic and again.pin_details.isChecked() and again.details_panel.isVisible()
    again.details_toggle.setChecked(False)
    again.view_mode.setCurrentIndex(1)
    assert not again.details_panel.isVisible()
    again.close()
