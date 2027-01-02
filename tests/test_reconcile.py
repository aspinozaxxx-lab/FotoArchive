from contextlib import closing
import os
from hashlib import sha256
import pytest
from test_phone import inbox, resource, photo
from test_workspace_v07 import catalog
from fotoarchive.live_photos import remember
from webapp.reconcile import Reconciler
from webapp.phone import TransferError


def install(catalog, aid, name, data):
    path = catalog.cfg.root/name
    path.parent.mkdir(exist_ok=True,parents=True)
    path.write_bytes(data)
    with catalog.db:
        catalog.db.execute('UPDATE assets SET path=?,size=?,mtime_ns=?,content_hash=? WHERE id=?',
                           (str(path),len(data),path.stat().st_mtime_ns,sha256(data).hexdigest(),aid))
    return path


def test_live_requires_both_originals_in_same_pair_and_rechecks_files(inbox,catalog):
    still,movie = photo(), b'video data'
    first = install(catalog,1,'original.jpg',still)
    second = install(catalog,7,'original.mov',movie)
    one = dict(files=[resource(still,'changed.jpeg')])
    pair = dict(files=one['files']+[resource(movie,'V.MOV','motion')])
    with closing(Reconciler(catalog.cfg,inbox)) as checker:
        def check():
            return checker.check(dict(items=[one,pair]))['results']
        assert check()==['archive','missing']
        with catalog.db:
            remember(catalog.db,1,1,'same',False)
            remember(catalog.db,7,1,'same',True)
        assert check()==['archive','archive']
        st = second.stat()
        second.write_bytes(bytes(len(movie)))
        os.utime(second,ns=(st.st_atime_ns,st.st_mtime_ns))
        assert check()==['archive','unavailable']
        first.unlink()
        assert check()==['unavailable','unavailable']
        with catalog.db:
            catalog.db.execute('UPDATE assets SET present=0 WHERE id=1')
        assert check()==['missing','missing']
        assert not inbox.page(0,10)['items']
        with pytest.raises(ValueError):
            checker.check(dict(items=[{'files':[{'role':'main','size':1,'sha256':'../'}]}]))


def test_miss_upload_recheck_and_inbox_corruption(inbox,catalog):
    catalog.cfg.root.mkdir(exist_ok=True)
    data = photo()
    spec = dict(files=[resource(data)])
    with closing(Reconciler(catalog.cfg,inbox)) as checker:
        def status():
            return checker.check(dict(items=[spec]))['results'][0]
        assert status()=='missing'
        uid = inbox.begin(spec)['upload_id']
        inbox.chunk(uid,'main',0,data)
        assert status()=='missing'
        aid = inbox.finish(uid)['id']
        assert status()=='inbox'
        path,_ = inbox.get('original',aid,1)
        path.write_bytes(bytes(len(data)))
        assert status()=='unavailable'
        with pytest.raises(TransferError,match='inconsistent_storage'):
            inbox.begin(spec)
        path.unlink()
        assert status()=='unavailable'
