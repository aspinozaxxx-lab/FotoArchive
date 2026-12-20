from datetime import date

from fotoarchive.catalog import Filters
from fotoarchive.library import Library
from fotoarchive.navigation import tree_counts
from fotoarchive.ui import MainWindow
from test_ui import FakeBackend
from test_workspace_v07 import catalog


def test_directory_filter_matches_tree_and_only_descendants(catalog):
    with catalog.db:
        for folder,i in [('2007',1),('2007/01/пляж',2),('2007/01',3),
                         ('20070',4),('2007-copy',5),('2007/02',6),('2007/01',7)]:
            catalog.db.execute('UPDATE assets SET folder=? WHERE id=?',(folder,i))
    lib = Library(catalog)
    data = lib.navigation(Filters(folder='2007'))
    counts,direct = tree_counts(data['folders'])
    assert counts['2007']==5 and counts['2007/01']==3 and direct['2007']==1
    assert catalog.browse(Filters(folder='2007'))[1]==5
    assert catalog.browse(Filters(folder='2007',include_subfolders=False))[1]==1
    assert data['media']=={'photo':4,'video':1}
    f = Filters(folder='2007',media_kind='photo',date_from='2003-05-01',date_to='2003-05-01')
    data = lib.navigation(f)
    counts,_ = tree_counts(data['folders'])
    assert counts['2007']==3 and counts['2007/01']==2 and '2007/02' not in counts
    assert counts['20070']==1 and '2007-copy' not in counts
    assert counts['2007']==catalog.browse(f)[1]
    assert data['media']=={'photo':3,'video':1}
    assert data['dates']==[dict(month=None,count=1),dict(month='2003-05',count=3)]
    with catalog.db:
        catalog.db.execute('UPDATE assets SET present=0 WHERE id=2')
    counts,_ = tree_counts(lib.navigation(f)['folders'])
    assert counts['2007']==2 and '2007/01/пляж' not in counts
    counts,_ = tree_counts(lib.navigation(Filters(unknown_date=True))['folders'])
    assert counts['2007']==1 and counts['2007-copy']==1
    counts,_ = tree_counts(lib.navigation(Filters(camera='B'))['folders'],'2007')
    assert counts['2007']==0 and counts['']==1
    assert tree_counts([])[0]['']==0


def test_inline_filter_updates_tree_without_resetting_scope(qtbot,catalog):
    lib = Library(catalog)
    w = MainWindow(catalog.cfg,FakeBackend())
    qtbot.addWidget(w)
    w.resize(1180,800)
    w.show()
    w.update_facets(catalog.facets())
    w.fill_navigation(lib.navigation(w_filters(w)))
    assert w.folder_tree.isVisible() and w.filter_page.isVisible() and w.date_slider.isVisible()
    assert w.folder_tree.mapTo(w,w.folder_tree.rect().bottomLeft()).y()<w.date_slider.mapTo(w,w.date_slider.rect().topLeft()).y()
    assert w.folder_items['2004'].text(1)=='2'
    w.choose_folder(w.folder_items['2003'])
    w.date_slider.setRange(date(2004,1,1).toordinal(),date(2004,5,1).toordinal())
    w.commit_dates()
    w.fill_navigation(lib.navigation(w_filters(w)))
    assert w.folder_items['2003'].text(1)=='0' and w.folder_items['2004'].text(1)=='2'
    assert w.folder_combo.currentData()=='2003'
    w.unknown.setChecked(True)
    w.fill_navigation(lib.navigation(w_filters(w)))
    assert w.folder_items['2003'].text(1)=='2' and '2004' not in w.folder_items
    w.date_slider.setRange(w.date_slider.minimum,w.date_slider.maximum)
    w.commit_dates()
    w.fill_navigation(lib.navigation(w_filters(w)))
    assert w.folder_items['2003'].text(1)=='8' and w.folder_items['2004'].text(1)=='2'
    assert not w.unknown.isChecked() and not w.date_enabled.isChecked()
    w.close()


def w_filters(window):
    return Filters(**window.filters())
