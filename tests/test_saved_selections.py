import multiprocessing
import time
from pathlib import Path
from threading import Event

import pytest
from PIL import Image

from fotoarchive.browse_reader import BrowseViews
from fotoarchive.catalog import Catalog, Filters, enumerate_source
from fotoarchive.collections_store import edit, summary
from fotoarchive.config import Settings
from fotoarchive.export import export_collection
from fotoarchive.folders import add_folders
from fotoarchive.inventory import SourceInventory
from fotoarchive.library import Library
from fotoarchive.media import sha256
from fotoarchive.search import SearchIndex
from fotoarchive.trash import Trash, run_batch


@pytest.fixture
def cat(tmp_path):
    cfg = Settings(data_dir=tmp_path/'data',root=tmp_path/'archive',includes=['.'])
    catalog = Catalog(cfg)
    for name in ['год/день.bmp','другое/день.jpg','год/видео.mov','год/ночь.png']:
        path = cfg.root/name
        path.parent.mkdir(parents=True,exist_ok=True)
        if path.suffix=='.mov':
            path.write_bytes(b'original video')
        else:
            Image.new('RGB',(140,70),'blue').save(path)
        key,_ = catalog.register(path)
        with catalog.db:
            catalog.db.execute("""UPDATE assets SET metadata_ready=1,captured_at='2001-02-03T11:15:39',
                width=140,height=70,content_hash=? WHERE id=?""",(sha256(path),key))
    yield catalog
    catalog.close()


def token(cat, key=1):
    return cat.db.execute('SELECT token FROM trash WHERE asset_id=?',(key,)).fetchone()[0]


def selection(cat):
    return edit(cat.db,'create',name='Отпуск',items=[(1,1),(2,1),(3,1)])['collection_id']


def test_collections_persist_filter_cache_and_membership(cat):
    key = selection(cat)
    assert edit(cat.db,'add',key,items=[(1,1),(1,1)])['changed']==0
    assert summary(cat.db)['collections']==[dict(name='Отпуск',id=key,total=3,videos=1)]
    with pytest.raises(ValueError):
        edit(cat.db,'create',name='  отпуск ')
    with pytest.raises(ValueError):
        edit(cat.db,'add',key,items=[(4,1),(3,2)])
    assert summary(cat.db)['collections'][0]['total']==3
    edit(cat.db,'rename',key,'Дача')
    reader = Catalog.open_reader(cat.cfg)
    views = BrowseViews(cat.cfg)
    try:
        assert summary(reader.db)['collections'][0]['name']=='Дача'
        f = Filters(collection_id=key,media_kind='photo')
        assert {a['id'] for a in reader.browse(f)[0]}=={1,2}
        assert len(reader.name_matches('день',f))==2
        assert Library(reader).navigation(f)['media']=={'video':1,'photo':2}
        index = SearchIndex.__new__(SearchIndex)
        index.catalog = reader
        assert 'asset_id IN (3)' in index.filter_where(Filters(collection_id=key,media_kind='video'))
        command = dict(id=1,filters=dict(collection_id=key),presentation={'stacks':False})
        def ids():
            s = views.select(command,lambda:False)[1]
            return {a['id'] for a in s.page(0)['items']}
        assert ids()=={1,2,3}
        edit(cat.db,'remove',key,items=[(2,1)])
        assert ids()=={1,3}
        edit(cat.db,'delete',key)
        assert not ids()
        assert cat.db.execute('SELECT count(*) FROM collection_items').fetchone()[0]==0
        assert all(Path(cat.get(i)['path']).exists() for i in [1,2,3])
    finally:
        views.close()
        reader.close()


def test_export_collisions_full_size_originals_and_video(cat,tmp_path):
    key = selection(cat)
    original, jpeg = tmp_path/'orig',tmp_path/'jpg'
    assert export_collection(cat.cfg,key,original,'original')['success']==3
    for i in range(1,4):
        a = cat.get(i)
        assert sha256(original/a['filename'])==a['content_hash']
    jpeg.mkdir()
    (jpeg/'день.jpg').write_bytes(b'existing')
    assert export_collection(cat.cfg,key,jpeg,'jpeg')['success']==3
    assert (jpeg/'день.jpg').read_bytes()==b'existing'
    assert sha256(jpeg/'день (3).jpg')==cat.get(2)['content_hash']
    assert sha256(jpeg/'видео.mov')==cat.get(3)['content_hash']
    with Image.open(jpeg/'день (2).jpg') as photo:
        assert photo.format=='JPEG' and photo.size==(140,70)
        assert photo.getexif().get_ifd(34665)[36867]=='2001:02:03 11:15:39'
    assert not list(jpeg.glob('*.part'))
    for i in range(1,4):
        assert sha256(Path(cat.get(i)['path']))==cat.get(i)['content_hash']


def test_partial_export_and_cancel(cat,tmp_path):
    key = selection(cat)
    out = tmp_path/'out'
    Path(cat.get(2)['path']).write_bytes(b'changed')
    result = export_collection(cat.cfg,key,out,'original')
    assert result['failed']==1 and result['success']==2
    event = Event()
    result = export_collection(cat.cfg,key,out,'original',lambda *_:event.set(),event.is_set)
    assert result['success']==0 and result['cancelled']
    assert len(list(out.iterdir()))==2
    with pytest.raises(ValueError):
        export_collection(cat.cfg,key,Trash(cat).directory,'original')


def test_move_restore_inventory_and_scan(cat):
    store = Trash(cat)
    key = selection(cat)
    path = Path(cat.get(1)['path'])
    digest = sha256(path)
    SourceInventory(cat,lambda event:None)
    with cat.db:
        cat.db.execute('INSERT INTO source_inventory VALUES(?)',(cat.get(1)['path_key'],))
    cat.set_state('source_inventory',dict(total=1,format_counts={'.bmp':1}))
    store.move(1,1)
    guard = token(cat)
    assert not path.exists()
    assert cat.state('source_inventory')['total']==0
    assert cat.get(1)['present']==0
    assert summary(cat.db)['collections'][0]['total']==2
    assert cat.browse(Filters(collection_id=key))[1]==2
    assert cat.db.execute('SELECT count(*) FROM outbox').fetchone()[0]>0
    assert len(list(enumerate_source(cat.cfg)))==3
    assert add_folders(cat.cfg,[store.directory])['errors']
    with pytest.raises(ValueError):
        cat.register(next(store.directory.iterdir()))
    with pytest.raises(ValueError):
        store.purge(1,'wrong')
    path.write_bytes(b'new')
    with pytest.raises(ValueError):
        store.restore(1,guard)
    assert path.read_bytes()==b'new'
    path.unlink()
    store.restore(1,guard)
    assert sha256(path)==digest and cat.get(1)['present']==1
    assert cat.state('source_inventory')['total']==1
    assert summary(cat.db)['collections'][0]['total']==3
    assert cat.register(path)==(1,False)
    with pytest.raises(ValueError):
        store.purge(1,guard)


def test_purge_only_private_file_and_reuse_original_name(cat):
    store = Trash(cat)
    selection(cat)
    path = Path(cat.get(1)['path'])
    store.move(1,1)
    guard = token(cat)
    path.write_bytes(b'new file')
    other,_ = cat.register(path)
    assert other!=1
    store.purge(1,guard)
    assert not list(store.directory.iterdir())
    assert path.read_bytes()==b'new file' and cat.get(other)['present']
    assert not summary(cat.db)['trash_count']
    assert not cat.db.execute('SELECT * FROM collection_items WHERE asset_id=1').fetchall()
    assert cat.db.execute('PRAGMA foreign_key_check').fetchall()==[]


def test_recover_crash_each_side_of_move_restore_and_purge(cat,monkeypatch):
    store = Trash(cat)
    original = Path(cat.get(1)['path'])
    def crash(*args):
        raise SystemExit
    with monkeypatch.context() as m:
        m.setattr('fotoarchive.trash.move_new',crash)
        with pytest.raises(SystemExit):
            store.move(1,1)
    assert not store.recover() and original.exists() and cat.get(1)['present']
    with monkeypatch.context() as m:
        m.setattr(store,'set_state',crash)
        with pytest.raises(SystemExit):
            store.move(1,1)
    assert not store.recover() and not original.exists()
    with monkeypatch.context() as m:
        m.setattr(store,'visibility',crash)
        with pytest.raises(SystemExit):
            store.restore(1,token(cat))
    assert not store.recover() and original.exists() and cat.get(1)['present']
    store.move(1,1)
    store.set_state(1,'purging')
    assert not store.recover() and list(store.directory.iterdir())
    with monkeypatch.context() as m:
        m.setattr(store,'forget',crash)
        with pytest.raises(SystemExit):
            store.purge(1,token(cat))
    assert not store.recover() and not summary(cat.db)['trash_count']


def test_multi_move_partial_failure_and_changed_trash(cat):
    path = Path(cat.get(2)['path'])
    path.write_bytes(b'new')
    batch = run_batch(cat,'move',[(1,1),(2,1),(3,1),(4,2)],lambda _:None,Event())
    with pytest.raises(StopIteration) as done:
        while True:
            next(batch)
    assert done.value.value['success']==2 and done.value.value['failed']==2
    assert path.exists() and cat.get(4)['present']
    store = Trash(cat)
    src = store.directory/(token(cat)+'.fatrashed')
    src.write_bytes(b'modified')
    with pytest.raises(ValueError):
        store.purge(1,token(cat))
    assert src.exists()
    store.restore(3,token(cat,3))
    assert Path(cat.get(3)['path']).exists()


def test_qt_select_add_remove_confirm_delete_and_trash(cat,qtbot,monkeypatch):
    from PySide6.QtCore import Qt
    from fotoarchive.ui import MainWindow
    from fotoarchive.collection_dialogs import TrashDialog, CollectionsDialog
    from test_ui import FakeBackend
    backend = FakeBackend()
    w = MainWindow(cat.cfg,backend)
    qtbot.addWidget(w)
    w.show()
    w.on_event(dict(type='results',id=w.request_id,items=[cat.get(i) for i in (1,2,3)],total=3))
    qtbot.wait(80)
    for i in (0,2):
        qtbot.mouseClick(w.gallery.viewport(),Qt.LeftButton, Qt.ControlModifier if i else Qt.NoModifier,
                         pos=w.gallery.visualRect(w.model.index(i)).center())
    assert set(w.selection_items())=={(1,1),(3,1)}
    w.edit_collection('create',items=w.selection_items(),name='Вместе')
    w.on_event(Library(cat).command(backend.sent[-1]))
    dialog = CollectionsDialog(w)
    assert dialog.current()['total']==2
    dialog.open_selected()
    assert w.filters()['collection_id']==w.collections[0]['id']
    w.on_event(dict(type='results',id=w.request_id,items=[cat.get(i) for i in (1,3)],total=2))
    w.gallery.selectAll()
    w.remove_members()
    assert backend.sent[-1]['operation']=='remove' and len(backend.sent[-1]['items'])==2
    monkeypatch.setattr('fotoarchive.collection_ui.confirm',lambda *_:False)
    qtbot.keyClick(w.gallery,Qt.Key_Delete)
    assert backend.sent[-1]['operation']=='remove'
    monkeypatch.setattr('fotoarchive.collection_ui.confirm',lambda *_:True)
    qtbot.keyClick(w.gallery,Qt.Key_Delete)
    assert backend.sent[-1]['operation']=='move' and len(backend.sent[-1]['items'])==2
    w.on_event(dict(type='trash_done',operation='move',success=2,failed=0))
    Trash(cat).move(1,1)
    bin_dialog = TrashDialog(w)
    bin_dialog.reload(Library(cat).command(dict(action='library_trash_list'))['items'])
    bin_dialog.table.selectAll()
    assert bin_dialog.restore.isEnabled()
    bin_dialog.apply('restore')
    assert backend.sent[-1]['items']==[(1,token(cat))]
    w.on_event(dict(type='trash_done',operation='restore',success=1,failed=0))
    w.close()


def test_worker_roundtrip_and_persisted_restart(cat):
    """Same spawned command loop as the EXE, isolated catalogue, no inference."""
    from fotoarchive.engine import worker_main
    cat.cfg.local_enabled = cat.cfg.remote_enabled = False
    cat.cfg.save()
    cat.set_state('paused',True)
    key = selection(cat)
    ctx = multiprocessing.get_context('spawn')
    source = Path(cat.get(1)['path'])
    digest = sha256(source)
    for operation in ['move','restore','move','purge']:
        commands, events, stop = ctx.Queue(),ctx.Queue(),ctx.Event()
        proc = ctx.Process(target=worker_main,args=(cat.cfg.data_dir,commands,events,stop))
        proc.start()
        try:
            commands.put(dict(action='trash',operation=operation,items=[(1,1 if operation=='move' else token(cat))]))
            deadline = time.monotonic()+35
            while True:
                e = events.get(timeout=max(0,deadline-time.monotonic()))
                assert e['type'] not in ('fatal','error','trash_error'),e
                if e['type']=='trash_done':
                    assert e['success']==1 and not e['errors']
                    break
            assert source.exists()==(operation=='restore')
            assert cat.browse(Filters(collection_id=key))[1]==(3 if operation=='restore' else 2)
            if source.exists():
                assert sha256(source)==digest
        finally:
            stop.set()
            commands.put(dict(action='stop'))
            proc.join(20)
            assert proc.exitcode==0
    assert not summary(cat.db)['trash_count']


def test_search_index_drops_and_restores_vectors(cat):
    import numpy as np
    index = SearchIndex(cat)
    try:
        vec = np.ones(768,dtype=np.float32)
        cat.complete_embedding(dict(asset_id=1,stage='embedding',file_version=1),vec)
        index.flush_all()
        assert index.table.count_rows()==1
        key = selection(cat)
        store = Trash(cat)
        store.move(1,1)
        index.flush_all()
        assert index.table.count_rows()==0
        store.restore(1,token(cat))
        index.flush_all()
        assert [a['id'] for a in index.candidates(vec,'',Filters(collection_id=key))]==[1]
        store.move(1,1)
        store.purge(1,token(cat))
        index.flush_all()
        assert index.table.count_rows()==0
    finally:
        index.close()


def test_export_dialog_uses_background_thread(cat,tmp_path,qtbot):
    from fotoarchive.collection_dialogs import ExportDialog
    selection(cat)
    dialog = ExportDialog(None,cat.cfg,summary(cat.db)['collections'][0])
    qtbot.addWidget(dialog)
    dialog.path.setText(str(tmp_path/'output'))
    dialog.mode.setCurrentIndex(1)
    dialog.export()
    qtbot.waitUntil(lambda:dialog.worker is None,timeout=5000)
    assert len(list((tmp_path/'output').iterdir()))==3
    assert '3 из 3' in dialog.message.text()


def test_evicted_selection_and_shift_range(qtbot,cat):
    from fotoarchive.ui import MainWindow
    from test_ui import FakeBackend
    from PySide6.QtCore import QItemSelection,QItemSelectionModel
    w = MainWindow(cat.cfg,FakeBackend())
    qtbot.addWidget(w)
    items = [cat.get(1)|dict(id=i+1) for i in range(2200)]
    w.on_event(dict(type='results',id=w.request_id,items=items[:200],total=len(items)))
    for i in range(200,len(items),200):
        w.model.accept_page(i,items[i:i+200],len(items),False)
    assert 0 not in w.model.blocks
    w.gallery.selectionModel().select(QItemSelection(w.model.index(0),w.model.index(2120)),QItemSelectionModel.ClearAndSelect)
    assert w.selection_items()==[(i,1) for i in range(1,2122)]
    w.close()
