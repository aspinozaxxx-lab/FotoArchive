"""Reversible library edits using generated media only."""
from contextlib import closing
from io import BytesIO
from zipfile import ZipFile

import pytest

from test_phone import publish, photo, inbox, resource, make_video
from test_workspace_v07 import catalog
from webapp import selections, download, imports, visibility
from webapp.library import Library, save_selection
from webapp.phone import PhoneInbox


def test_mixed_legacy_album_survives_removal_restart_and_restore(catalog, inbox):
    cfg = catalog.cfg
    path = cfg.root / '2003' / 'a.jpg'
    path.parent.mkdir(parents=True)
    path.write_bytes(photo() + b'original')
    with catalog.db:
        catalog.db.execute('UPDATE assets SET path=?,size=?,mtime_ns=? WHERE id=1',
                           (str(path),path.stat().st_size,path.stat().st_mtime_ns))
    legacy = save_selection(cfg, dict(name='Семья',items=[[1,1]]))['collection_id']
    uid, aid = publish(inbox,photo(),'A.JPG')
    items = [[1,1],[aid,1]]
    album = dict(collection_id=legacy,stacks=False,include_phone=True,import_stacks=True)
    with closing(Library(cfg)) as app:
        app.inbox = inbox
        assert inbox.catalog_page(app,album)['files']==1
        for expected in [1,0]:
            edit = save_selection(cfg,dict(id=legacy,items=items),inbox)
            assert edit['changed']==expected and edit['collections'][0]['total']==2
        assert {a['id'] for a in inbox.catalog_page(app,album)['items']}=={1,aid}
        assert imports.navigation(inbox,app,album)['media']=={'photo':2}
        assert len(inbox.catalog_page(app,dict(album,stacks=True))['items'])==2
        name,files = download.members(cfg,legacy,'original',inbox)
        assert name=='Семья.zip' and files==[(1,1),(aid,1)]
        with ZipFile(BytesIO(b''.join(download.chunks(cfg,files,'original',inbox)))) as zipfile:
            assert len(set(n.casefold() for n in zipfile.namelist()))==2
            assert {zipfile.read(n) for n in zipfile.namelist()}=={path.read_bytes(),photo()}
        for expected in [2,0]:
            assert selections.trash(cfg,inbox,dict(op='remove',items=items))['changed']==expected
        assert app.page({})['files']==9
        assert inbox.page(0,20)['files']==0
        assert inbox.catalog_page(app,album)['files']==0
        assert app.navigation()['collections'][0]['total']==0
        assert inbox.finish(uid)['id']==aid
        assert inbox.get('original',aid,1)[0].read_bytes()==photo()
        assert path.read_bytes()==photo()+b'original'
    box = PhoneInbox(inbox.root)
    with closing(Library(cfg)) as app:
        app.inbox = box
        assert box.catalog_page(app,album)['files']==0
        pages = [selections.trash(cfg,box,dict(op='list',offset=i,limit=1)) for i in [0,1]]
        assert [p['more'] for p in pages]==[True,False]
        assert {p['items'][0]['id'] for p in pages}=={1,aid}
        visibility.folders(box,app,dict(folder='2003',hidden=True))
        assert selections.trash(cfg,box,dict(op='restore',items=items))['changed']==2
        assert download.members(cfg,legacy,'original',box)[1]==[(aid,1)]
        assert box.catalog_page(app,album)['files']==1
        visibility.folders(box,app,dict(folder='2003',hidden=False))
        assert box.catalog_page(app,album)['files']==2
        assert app.page({})['files']==10


def test_new_album_only_phone_never_includes_unrelated_files(catalog,inbox):
    cfg = catalog.cfg
    _, aid = publish(inbox,photo())
    publish(inbox,photo('PNG'),'other.png')
    cid = save_selection(cfg,dict(name='Телефон',items=[[aid,1]]),inbox)['collection_id']
    with closing(Library(cfg)) as app:
        app.inbox = inbox
        query = dict(collection_id=cid,stacks=True,import_stacks=True,include_phone=True)
        assert [i['id'] for i in inbox.catalog_page(app,query)['items']]==[aid]
        assert app.page(query)['files']==0
        assert app.page(dict(query,stacks=False))['files']==0
        assert imports.navigation(inbox,app,query)['media']=={'photo':1}
        save_selection(cfg,dict(id=cid,items=[[2,1]]),inbox)
        assert {i['id'] for i in inbox.catalog_page(app,query)['items']}=={2,aid}
        assert app.navigation()['collections'][0]['total']==2
        selections.trash(cfg,inbox,dict(op='remove',items=[[2,1]]))
        assert app.page(query)['files']==0
        assert download.members(cfg,cid,'original',inbox)[1]==[(aid,1)]


def test_invalid_or_stale_batch_is_atomic(catalog,inbox):
    cfg = catalog.cfg
    _, aid = publish(inbox,photo())
    for bad in [[],[[1,1],[aid,2]],[[aid,1],[1,2]],[[aid,1],[aid+1,1]],[[1,1]]*501,
                [[1,1],[1,2]],[[1,1],None],[[1,1],[12345,1]]]:
        with pytest.raises(ValueError):
            selections.trash(cfg,inbox,dict(op='remove',items=bad))
        with pytest.raises(ValueError):
            save_selection(cfg,dict(name='Не сохранять',items=bad),inbox)
    assert selections.trash(cfg,inbox,dict(op='list'))['items']==[]
    assert selections.summary(inbox,catalog)==[]
    with pytest.raises(FileNotFoundError):
        save_selection(cfg,dict(id='f'*32,items=[[aid,1]]),inbox)
    with pytest.raises(ValueError):
        selections.trash(cfg,inbox,dict(op='purge',items=[[1,1]]))
    selections.trash(cfg,inbox,dict(op='remove',items=[[1,1]]))
    with pytest.raises(ValueError):
        save_selection(cfg,dict(name='В корзине',items=[[1,1]]),inbox)
    with catalog.db:
        catalog.db.execute('UPDATE assets SET version=2 WHERE id=1')
    with closing(Library(cfg)) as app:
        app.inbox = inbox
        assert app.page({})['files']==10


def ticket_for(cfg,box,aid):
    pair = [[aid,1]]
    selections.trash(cfg,box,dict(op='remove',items=pair))
    entry = next(i for i in selections.trash(cfg,box,dict(op='list'))['items'] if i['id']==aid)
    return dict(op='purge',items=pair,ticket=entry['trash_ticket'])


def test_purge_upload_only_with_current_ticket_and_never_reuse_id(catalog,inbox):
    cfg = catalog.cfg
    _, aid = publish(inbox,photo())
    main = inbox.get('original',aid,1)[0]
    stale = ticket_for(cfg,inbox,aid)
    selections.trash(cfg,inbox,dict(op='restore',items=[[aid,1]]))
    fresh = ticket_for(cfg,inbox,aid)
    for bad in (stale,dict(fresh,ticket=''),dict(fresh,items=[[aid,1],[1,1]]),dict(fresh,items=[[1,1]])):
        with pytest.raises(ValueError):
            selections.trash(cfg,inbox,bad)
        assert main.is_file()
    assert inbox.render_next()
    assert selections.trash(cfg,inbox,fresh)['changed']==1
    assert not main.exists() and not main.parent.exists()
    assert inbox.page(0,20)['files']==0
    assert selections.trash(cfg,inbox,dict(op='list'))['total']==0
    with pytest.raises(FileNotFoundError):
        inbox.get('original',aid,1)
    _, new = publish(PhoneInbox(inbox.root),photo())
    assert new>aid
    with pytest.raises(ValueError):
        selections.trash(cfg,inbox,fresh)
    assert inbox.get('original',new,1)[0].read_bytes()==photo()


def test_live_purge_checks_both_files_and_resumes_after_interruption(catalog,inbox,tmp_path,monkeypatch):
    from webapp import erasure
    cfg = catalog.cfg
    movie = make_video(tmp_path/'dummy.mov',2).read_bytes()
    parts = [resource(photo()),resource(movie,'clip.mov','motion')]
    uid = inbox.begin(dict(files=parts))['upload_id']
    inbox.chunk(uid,'main',0,photo())
    inbox.chunk(uid,'motion',0,movie)
    aid = inbox.finish(uid)['id']
    main = inbox.get('original',aid,1)[0]
    motion = inbox.get('original',aid+1,1)[0]
    purge = ticket_for(cfg,inbox,aid)
    motion.write_bytes(b'X'*len(movie))
    with pytest.raises(ValueError):
        selections.trash(cfg,inbox,purge)
    assert main.is_file() and motion.is_file()
    motion.write_bytes(movie)
    unlink = erasure.unlink_original
    def interrupt(source,identity,retry):
        if source[1].name==motion.name:
            raise OSError('injected')
        unlink(source,identity,retry)
    with monkeypatch.context() as patch:
        patch.setattr(erasure,'unlink_original',interrupt)
        with pytest.raises(OSError):
            selections.trash(cfg,inbox,purge)
    assert not main.exists() and motion.is_file()
    with pytest.raises(ValueError):
        selections.trash(cfg,inbox,dict(op='restore',items=purge['items']))
    assert selections.trash(cfg,inbox,dict(op='list'))['items'][0]['purge_pending']
    main.write_bytes(b'replacement')
    with pytest.raises(ValueError):
        selections.trash(cfg,inbox,purge)
    assert main.read_bytes()==b'replacement'
    main.unlink()
    assert selections.trash(cfg,PhoneInbox(inbox.root),purge)['changed']==1
    assert not main.exists() and not motion.exists()


def test_legacy_purge_virtual_snapshot_real_file(catalog,inbox):
    from hashlib import sha256
    cfg = catalog.cfg
    path = cfg.root/'2003'/'a.jpg'
    path.parent.mkdir(parents=True)
    path.write_bytes(photo())
    keep = path.with_name('b.jpg')
    keep.write_bytes(photo())
    with catalog.db:
        catalog.db.execute('UPDATE assets SET path=?,size=?,mtime_ns=?,content_hash=? WHERE id=1',
                           (str(path),path.stat().st_size,path.stat().st_mtime_ns,sha256(photo()).hexdigest()))
    album = save_selection(cfg,dict(name='Оставить подборку',items=[[1,1],[2,1]]))['collection_id']
    purge = ticket_for(cfg,inbox,1)
    path.rename(path.with_suffix('.save'))
    path.symlink_to(keep)
    with pytest.raises(ValueError):
        selections.trash(cfg,inbox,purge)
    path.unlink()
    path.with_suffix('.save').rename(path)
    with closing(Library(cfg)) as app:
        app.inbox = inbox
        before = imports.status(inbox,app,archive=True)
        assert selections.trash(cfg,inbox,purge)['changed']==1
        assert not path.exists() and keep.is_file()
        assert app.page({})['files']==9
        assert selections.trash(cfg,inbox,dict(op='list'))['total']==0
        assert download.members(cfg,album,'original',inbox)[1]==[(2,1)]
        assert app.navigation()['collections'][0]['total']==1
        after = imports.status(inbox,app,archive=True)
        assert before['original_files']==after['original_files']+1
        assert before['original_bytes']==after['original_bytes']+len(photo())
        with pytest.raises(ValueError):
            selections.trash(cfg,inbox,dict(op='restore',items=[[1,1]]))


def test_purge_manually_copied_file_only_inside_vault(catalog,tmp_path):
    from webapp import disk
    root = tmp_path/'vault'
    root.mkdir()
    (root/'.fotoarchive-vault').touch()
    box = PhoneInbox(root/'person',archive_id='test')
    box.root.mkdir()
    box.create_private()
    path = box.media/'test'/'entry.jpg'
    path.parent.mkdir()
    path.write_bytes(photo())
    part, info = disk.inspect(box,'test/entry.jpg',path.stat())
    disk.publish(box,part,info)
    item = box.catalog_page(None,{})['items'][0]
    purge = ticket_for(catalog.cfg,box,item['id'])
    assert selections.trash(catalog.cfg,box,purge)['changed']==1
    assert path.parent.is_dir() and not path.exists()
    assert box.catalog_page(None,{})['files']==0
    with closing(box._open()) as db:
        assert db.execute('SELECT count(*) FROM disk_files').fetchone()[0]==0
