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
from webapp import grid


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
        assert len(calls)==4
        opts = dict(q='jpg',sort='oldest')
        before = new.page(opts)
        hidden = new.page(opts,frozenset({'2003'}))
        assert hidden['items'] and hidden['total'] < before['total']
        assert all(not item['folder'].startswith('2003') for item in hidden['items'])
        assert new.page(opts) == before
