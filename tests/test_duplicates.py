import os
from pathlib import Path
from threading import Event

import pytest

from fotoarchive.catalog import Catalog
from fotoarchive.config import Settings
from fotoarchive.duplicates import DuplicateReader,find_groups
from fotoarchive.media import sha256
from fotoarchive.trash import Trash,run_batch


@pytest.fixture
def catalog(tmp_path):
    cfg = Settings(data_dir=tmp_path/'data',root=tmp_path/'root')
    cat = Catalog(cfg)
    for name,payload in [('a/file1.jpg',b'abc'),('b/copied.jpg',b'abc'),('b/file1.jpg',b'123'),
                         ('a/file1.cr2',b'raw'),('a/f.mov',b'sample video'),('b/g.mov',b'sample video')]:
        path = cfg.root/name
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(payload)
        key,_ = cat.register(path)
        with cat.db:
            cat.db.execute('UPDATE assets SET metadata_ready=1,content_hash=? WHERE id=?',(sha256(path),key))
    yield cat
    cat.close()


def selection(cat):
    return [(r['id'],r['version'],r['content_hash']) for r in find_groups(cat.db)[1]]


def run(cat,items):
    gen = run_batch(cat,'duplicates',items,lambda _:None,Event())
    with pytest.raises(StopIteration) as done:
        while True:
            next(gen)
    return done.value.value


def test_exact_groups_and_protected_last_copy(catalog):
    groups = find_groups(catalog.db)
    assert [[r['id'] for r in g] for g in groups]==[[5,6],[1,2]]
    chosen = selection(catalog)
    with pytest.raises(ValueError):
        run(catalog,chosen[:1])
    with pytest.raises(ValueError):
        run(catalog,[chosen[0],chosen[0]])
    with pytest.raises(ValueError):
        run(catalog,[chosen[0],(3,1,catalog.get(3)['content_hash'])])
    assert run(catalog,chosen)['success']==1
    assert Path(catalog.get(1)['path']).is_file()
    assert not Path(catalog.get(2)['path']).exists()
    assert len(find_groups(catalog.db))==1
    token = catalog.db.execute('SELECT token FROM trash').fetchone()[0]
    Trash(catalog).restore(2,token)
    assert len(find_groups(catalog.db))==2


@pytest.mark.parametrize('which',[1,2])
def test_changes_even_when_size_and_time_match(catalog,which):
    items = selection(catalog)
    asset = catalog.get(which)
    path = Path(asset['path'])
    path.write_bytes(b'xyz')
    os.utime(path,ns=(asset['mtime_ns'],asset['mtime_ns']))
    if which==1:
        with pytest.raises(ValueError):
            run(catalog,items)
    else:
        assert run(catalog,items)['failed']==1
    assert all(Path(catalog.get(i)['path']).is_file() for i in [1,2])
    assert not catalog.db.execute('SELECT count(*) FROM trash').fetchone()[0]


def test_reader_reuses_saved_hashes_and_refreshes(catalog,qtbot):
    events = []
    reader = DuplicateReader(catalog.cfg,events.append)
    try:
        reader.request()
        qtbot.waitUntil(lambda:len(events)==1)
        assert events[0]['type']=='duplicate_groups'
        assert len(events[0]['groups'])==2
        Trash(catalog).move(1,1)
        reader.request()
        qtbot.waitUntil(lambda:len(events)==2)
        assert len(events[1]['groups'])==1
    finally:
        reader.close()
    assert not reader.thread.is_alive()


def test_dialog_keeps_explicit_choice(catalog,qtbot,monkeypatch):
    from fotoarchive.ui import MainWindow
    from fotoarchive.duplicate_dialog import DuplicateDialog
    from test_ui import FakeBackend
    w = MainWindow(catalog.cfg,FakeBackend())
    qtbot.addWidget(w)
    w.on_event(dict(type='duplicate_groups',groups=find_groups(catalog.db)))
    d = DuplicateDialog(w)
    assert not d.keep.isEnabled()
    d.kind.setCurrentIndex(1)
    assert len(d.model.groups)==1 and len(d.group())==2
    d.files.setCurrentItem(d.files.topLevelItem(1))
    assert d.keep.isEnabled()
    monkeypatch.setattr('fotoarchive.duplicate_dialog.confirm',lambda *_:True)
    d.confirm_keep()
    message = w.backend.sent[-1]
    assert message['operation']=='duplicates'
    assert message['items']==selection(catalog)[::-1]
    w.on_event(run(catalog,message['items']))
    assert Path(catalog.get(2)['path']).is_file()
    assert not Path(catalog.get(1)['path']).exists()
    d.close()
    w.close()
