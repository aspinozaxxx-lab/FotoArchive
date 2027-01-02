"""Parity of the web grid with the original browse session, on synthetic data."""
import asyncio
from contextlib import closing
from threading import Event

import pytest

from test_accounts import archives, running
from test_import_stacks import add
from test_workspace_v07 import catalog
from webapp import grid, imports, processing, selections, visibility
from webapp.library import Library
from webapp.phone import PhoneInbox


@pytest.fixture
def unified(catalog, monkeypatch):
    cfg = catalog.cfg
    (cfg.data_dir.parent/'.fotoarchive-vault').touch()
    (cfg.data_dir/'.catalog-v2').touch()
    (cfg.data_dir/'Media').mkdir()
    link = cfg.data_dir/'phone-inbox'
    try:
        link.symlink_to(cfg.data_dir, target_is_directory=True)
    except OSError:
        pytest.skip('test needs a directory symlink')
    with catalog.db as db:
        db.execute('CREATE TABLE snapshot_info(identity TEXT,revision TEXT)')
        db.execute("INSERT INTO snapshot_info VALUES('test','{}')")
        db.execute('CREATE TABLE live_cache(motion_id INTEGER PRIMARY KEY,photo_id INTEGER)')
        db.execute('CREATE TABLE stack_map(asset_id INTEGER PRIMARY KEY,stack_key TEXT)')
        db.executemany("INSERT INTO stack_map VALUES(?,?)",
                       [(1,'s:1'),(2,'s:1'),(3,'s:1'),(4,'s:4'),(9,'s:9'),(10,'s:9')])
        db.execute("INSERT INTO stack_covers VALUES('s:1',2)")
        db.execute("UPDATE assets SET captured_at=NULL,filename='Ёж.JPG' WHERE id=5")
        db.execute("UPDATE assets SET captured_at=NULL,filename='ёж.jpg' WHERE id=6")
        db.execute("INSERT INTO units(id,asset_id,kind,timestamp_ms) VALUES('v',7,'frame',125)")
        db.execute("INSERT INTO unit_details(unit_id,file_version,thumbnail) VALUES('v',1,'missing')")
    monkeypatch.setenv('FOTOARCHIVE_SEARCH','portable')
    box = PhoneInbox(link)
    assert box.unified and box.database.samefile(cfg.data_dir/'catalog.sqlite3')
    for seconds in (2,6,9,37,42):
        add(box,seconds)
    return cfg, box


def legacy(reader, box, options, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(grid, 'indexed', lambda cat: False)
        return box.catalog_page(reader, options)


@pytest.mark.parametrize('sort', ['newest','oldest','added','name'])
def test_all_sorts_cover_choice_hidden_and_paginated(unified, sort, monkeypatch):
    cfg, box = unified
    with closing(Library(cfg)) as old, closing(Library(cfg)) as new:
        old.inbox = new.inbox = box
        assert grid.indexed(new.open())
        opts = dict(sort=sort, include_phone=True, import_stacks=True)
        for option in ({}, {'stacks':False}, {'media_kind':'video'}, {'media_kind':'photo'},
                       {'folder':'2003'}, {'camera':'B'}, {'unknown_date':True},
                       {'date_from':'2003-05-01', 'date_to':'2003-05-01'}, {'extension':'.jpg'}):
            data = dict(opts, **option)
            expected = legacy(old, box, data, monkeypatch)
            assert box.catalog_page(new,data) == expected
        keys = [r['stack_key'] for r in legacy(old,box,opts,monkeypatch)['items'] if r.get('stack_count',1)>1]
        for expanded in [keys, ['s:1'], []]:
            full = legacy(old,box,dict(opts,expanded=expanded),monkeypatch)
            assert box.catalog_page(new,dict(opts,expanded=expanded)) == full
            pages = [box.catalog_page(new,dict(opts,offset=k,limit=2,expanded=expanded))
                     for k in range(0,full['total']+1,2)]
            assert [i for p in pages for i in p['items']] == full['items']
        assert not new.views.views


def test_reuse_orders_and_invalidate_library_edits(unified, monkeypatch):
    cfg,box = unified
    with closing(Library(cfg)) as lib:
        lib.inbox = box
        cat = lib.open()
        traces = []
        cat.db.set_trace_callback(traces.append)
        data = dict(include_phone=True,import_stacks=True)
        first = box.catalog_page(lib,data)
        for sort in ('added','oldest','name','newest'):
            box.catalog_page(lib,dict(data,sort=sort,offset=1,limit=2))
        assert len([s for s in traces if 'LEFT JOIN stack_map' in s])==1
        assert not any('active_search' in s or 'metadata_json' in s for s in traces)
        target = [[2,1]]
        for op,delta in [('remove',-1),('restore',0)]:
            selections.trash(cfg,box,dict(op=op,items=target))
            assert box.catalog_page(lib,data)['files']==first['files']+delta
        visibility.folders(box,lib,dict(folder='2004', hidden=True))
        assert box.catalog_page(lib,data)['files']==first['files']-2
        visibility.folders(box,lib,dict(folder='2004', hidden=False))
        aid = add(box, 180)
        assert box.catalog_page(lib,data)['files']==first['files']+1
        album = selections.collect(cfg,box,dict(name='Совместная',items=[[aid,1],[2,1]]))
        assert {it['id'] for it in box.catalog_page(lib,dict(data,collection_id=album['collection_id']))['items']}=={2,aid}


def test_live_pair_and_stats_invalidation(unified, catalog, monkeypatch):
    cfg,box = unified
    with catalog.db:
        catalog.db.execute("INSERT INTO live_parts VALUES(7,1,'test-live',1),(8,1,'test-live',0)")
        catalog.db.execute('INSERT INTO live_cache VALUES (7,8)')
    with closing(Library(cfg)) as lib, closing(Library(cfg)) as old:
        lib.inbox = old.inbox = box
        data = dict(stacks=False,include_phone=True,import_stacks=True)
        assert box.catalog_page(lib,data)==legacy(old,box,data,monkeypatch)
        assert any(it.get('live_id')==7 for it in lib.page(data)['items'])
        logs=[]
        lib.open().db.set_trace_callback(logs.append)
        before = imports.status(box,lib,archive=True)
        assert imports.status(box,lib,archive=True)==before
        assert len([sql for sql in logs if 'sum(a.size)' in sql])==1
        with closing(box._open()) as db:
            db.execute("INSERT INTO recycled(asset,version,removed,ticket,purged) VALUES(3,1,1,'',1)")
        assert imports.status(box,lib,archive=True)['original_files']==before['original_files']-1
        add(box,200)
        assert imports.status(box,lib,archive=True)['original_files']==before['original_files']


def test_dashboard_does_not_wait_on_gpu(archives,monkeypatch):
    started, release = Event(), Event()
    calls = []
    def slow_health(self):
        calls.append(True)
        started.set()
        release.wait(5)
        return {'state':'ready'}
    monkeypatch.setattr(processing.Controller,'health',slow_health)
    async def exercise():
        async with running(archives) as (owner, _, _):
            await owner.login('owner',archives[3])
            try:
                info = await asyncio.wait_for(owner.call('/api/admin'),2)
                assert started.is_set() and info['gpu']['state']=='checking'
                assert info['archives'][0]['original_bytes']==0
                updated = await asyncio.wait_for(owner.call('/api/admin',dict(
                    archive='owner',stage='preview',enabled=False)),2)
                assert not next(s for s in updated['archives'][0]['stages'] if s['id']=='preview')['enabled']
                assert len(calls)==1
            finally:
                release.set()
    asyncio.run(exercise())


def test_unified_dashboard_index_and_thumbnail_guards(unified, catalog):
    from types import SimpleNamespace
    from webapp.library import Files
    from webapp.processing import MODELS
    cfg,box = unified
    test = cfg.data_dir/'thumbnails'/'test.jpg'
    test.write_bytes(b'test')
    with catalog.db:
        catalog.db.execute('UPDATE assets SET thumbnail=? WHERE id=2',(str(test),))
        catalog.db.execute("""INSERT INTO jobs(asset_id,stage,file_version,model_version)
                            VALUES(2,'faces',1,?)""",(MODELS['faces'],))
    host = processing.Controller(cfg)
    try:
        user = SimpleNamespace(owner=True,name='owner')
        def report():
            return host.report([(user, box)],probe=False)['archives'][0]
        result = report()
        assert result['photos']==14 and result['videos']==1
        counts = {s['id']:s for s in result['stages']}
        assert counts['preview']['done']==6
        assert counts['faces']['pending']==6
        processing.save(box,('faces',2,1,MODELS['faces'],0),[],failed=True)
        assert next(s for s in report()['stages'] if s['id']=='faces')['errors']==1
        files = Files(cfg)
        files.inbox = box
        assert files.get('thumb',2,1)==test
        with pytest.raises(FileNotFoundError):
            files.get('thumb',2,2)
        with closing(box._open()) as db:
            db.execute("INSERT INTO recycled(asset,version,removed,ticket,purged) VALUES(2,1,1,'',1)")
        with pytest.raises(FileNotFoundError):
            files.get('thumb',2,1)
    finally:
        host.library.close()
