"""Compare portable card ordering with the complete desktop search, without models."""
from collections import OrderedDict
from contextlib import closing
from types import SimpleNamespace

import numpy as np
import pyarrow as pa
import pytest
import Stemmer

from test_fast_grid import unified, catalog
from webapp.library import Library
from webapp.portable import Matrix, PortableIndex
from webapp import grid, portable


def search(lib, db, calls):
    photo = Matrix.__new__(Matrix)
    photo.ids = np.array([3, 5, 6, 9, 7, 7, 2, 1, 4], dtype=np.int64)
    photo.vectors = np.linspace(0, 1, len(photo.ids), dtype='float32')[:,None]
    photo.rows = pa.table(dict(asset_id=photo.ids,version=[1]*len(photo.ids),
                               unit_id=[None,None,None,None,'v','v',None,None,None]))
    empty = Matrix.__new__(Matrix)
    empty.ids, empty.vectors, empty.rows = photo.ids[:0], photo.vectors[:0], photo.rows.slice(0,0)
    index = PortableIndex.__new__(PortableIndex)
    index.tables = {'photos':photo,'places':empty,'video_descriptions':empty}
    index.results, index.catalog, index.db = OrderedDict(), lib.open(), db
    index.stem = Stemmer.Stemmer('russian')
    index.close = lambda: None
    lib.index = index
    lib.encoder = SimpleNamespace(text=lambda word: calls.append(1) or [1])
    lib.open().vector = lambda aid: [1]


@pytest.mark.parametrize('paired',[False,True])
def test_search_reuses_metadata_and_preserves_every_order(unified, catalog, monkeypatch, paired):
    cfg, box = unified
    with catalog.db as db:
        db.execute('CREATE VIRTUAL TABLE IF NOT EXISTS docs USING fts5(body)')
        if paired:
            db.execute('INSERT INTO live_cache VALUES (7,2)')
    with closing(Library(cfg)) as old, closing(Library(cfg)) as new:
        old.inbox = new.inbox = box
        calls = []
        search(old,db,[])
        search(new,db,calls)
        for extra in ({}, {'folder':'2003'}, {'media_kind':'video'}, {'folder':'nothing'}, {'similar':2}):
            for n, sort in enumerate(('relevance','newest','oldest','added','name','relevance')):
                opts = dict(q='' if 'similar' in extra else 'jpg', sort=sort, **extra)
                with monkeypatch.context() as patch:
                    patch.setattr(grid, 'indexed', lambda cat: False)
                    expected = old.page(opts)
                timing = {}
                assert new.page(opts,timing=timing) == expected
                assert timing['cached'] == bool(n)
                for start in range(0,expected['total'],3):
                    part = new.page(dict(opts,offset=start,limit=3))
                    assert part['items'] == expected['items'][start:start+3]
        # Only the filter changes. The model sees the same text every time.
        assert len(calls)==1
        opts = dict(q='jpg',sort='oldest')
        before = new.page(opts)
        hidden = new.page(opts,frozenset({'2003'}))
        assert hidden['items'] and hidden['total'] < before['total']
        assert all(not item['folder'].startswith('2003') for item in hidden['items'])
        assert new.page(opts) == before


@pytest.mark.parametrize('paired', [False, True])
def test_mobile_and_web_can_share_search_without_losing_moments(unified, catalog, paired):
    cfg, box = unified
    with catalog.db as db:
        db.execute('CREATE VIRTUAL TABLE IF NOT EXISTS docs USING fts5(body)')
        if paired:
            db.execute('INSERT INTO live_cache VALUES (7,2)')
    with closing(Library(cfg)) as mobile, closing(Library(cfg)) as web:
        mobile.inbox = web.inbox = box
        calls = []
        search(mobile, db, calls)
        search(web, db, [])
        seen = []
        mobile.open().db.set_trace_callback(seen.append)
        for extra in ({'q':'jpg'}, {'q':'город'}, {'q':'город', 'folder':'2003'},
                      {'q':'город','media_kind':'video'}, {'similar':2}, {'q':'jpg','folder':'missing'}):
            for sort in ('relevance','newest','added','oldest','name'):
                data = dict(extra, sort=sort)
                expected = web.page(data)
                seen.clear()
                got = mobile.page(dict(data, video_moments=False))
                assert not any('unit_details' in s for s in seen)
                without = [{k:v for k,v in item.items() if k != 'timestamp_ms'} for item in expected['items']]
                assert got == dict(expected, items=without)
                part = mobile.page(dict(data, video_moments=False, offset=1, limit=2))
                assert part['items'] == without[1:3]
            assert mobile.page(data) == expected
        assert len(calls) == 2
        data = dict(q='город', sort='newest', video_moments=False)
        hidden = mobile.page(data, frozenset({'2003'}))
        assert len(mobile.page(data)['items']) > len(hidden['items'])
        assert all(not i['folder'].startswith('2003') for i in hidden['items'])


def test_unfiltered_membership_keeps_filename_only_hits_and_version_checks(unified, catalog):
    cfg, box = unified
    with catalog.db as db:
        db.execute('CREATE VIRTUAL TABLE IF NOT EXISTS docs USING fts5(body)')
    with closing(Library(cfg)) as lib:
        lib.inbox = box
        search(lib, db, [])
        matrix = lib.index.tables['photos']
        matrix.rows = matrix.rows.set_column(1, 'version', pa.array([999]+[1]*8))
        opts = dict(q='unrelated', sort='newest', video_moments=False)
        before = lib.page(opts)
        assert 3 not in {i['id'] for i in before['items']}
        lib.index._names = lambda text, filters: [(3,1,None)] if text=='extra' else []
        extra = lib.page(dict(opts, q='extra'))
        assert 3 in {i['id'] for i in extra['items']}
        assert lib.page(dict(opts,q='third')) == before


def test_preloaded_matrix_obeys_budget_and_keeps_stable_rank(tmp_path, monkeypatch):
    index = PortableIndex.__new__(PortableIndex)
    index.tables = {}
    for name in ('photos','places','video_descriptions','faces'):
        storage = tmp_path / (name+'.npy')
        np.save(storage, np.array([[1, 0],[0, 1],[1, 0]], dtype=np.float32))
        table = index.tables[name] = Matrix.__new__(Matrix)
        table.vectors = np.load(storage, mmap_mode='r')
        table.ids = np.arange(3)
    photo = index.tables['photos']
    vector = np.array([1,0], dtype=np.float32)
    expected = photo.rank(vector, None)
    monkeypatch.setattr(portable, 'vector_budget', lambda: 0)
    index.warm_vectors()
    assert isinstance(photo.vectors,np.memmap)
    monkeypatch.setattr(portable, 'vector_budget', lambda: photo.vectors.nbytes)
    index.warm_vectors()
    assert not isinstance(photo.vectors,np.memmap)
    assert isinstance(index.tables['places'].vectors,np.memmap)
    assert isinstance(index.tables['faces'].vectors,np.memmap)
    assert photo.rank(vector,None).tolist() == expected.tolist() == [0,2,1]
    np.testing.assert_array_equal(photo.rank(vector, np.ones(3, dtype=bool)), expected)
    assert photo.rank(vector,np.array([False,True,True])).tolist() == [2,1]


def test_prepare_search_primes_first_sort_and_isolates_hidden_folders(unified, catalog):
    cfg, box = unified
    with catalog.db as db:
        db.execute('CREATE VIRTUAL TABLE IF NOT EXISTS docs USING fts5(body)')
    with closing(Library(cfg)) as lib:
        calls = []
        search(lib, db, calls)
        lib.prepare_search()
        cat = lib.open()
        assert cat._vector_members[1]
        lib.inbox = box
        timing = {}
        q = dict(q='фотография', sort='newest', video_moments=False)
        all_items = lib.page(q,timing=timing)
        assert timing['cached'] and len(calls) == 1
        filtered = lib.page(q, frozenset({'2003'}), timing=timing)
        assert not timing['cached'] and filtered['total'] < all_items['total']
        assert all(not i['folder'].startswith('2003') for i in filtered['items'])
