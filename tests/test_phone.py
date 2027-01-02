"""No LAN traffic, real credentials or user media required."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import json
import secrets
import ssl
import sqlite3
from threading import Event

import pytest
from PIL import Image

import webapp
from webapp import phone
from test_media_formats import make_video
from test_workspace_v07 import catalog


def photo(fmt='JPEG'):
    buffer = BytesIO()
    exif = Image.Exif()
    exif[36867] = '2002:03:04 05:06:07'
    exif[274] = 6
    Image.new('RGB', (160, 110), '#617bc0').save(buffer, fmt, exif=exif)
    return buffer.getvalue()


def multi_picture_jpeg():
    buffer = BytesIO()
    main = Image.new('RGB', (160, 110), '#617bc0')
    auxiliary = Image.new('RGB', (40, 28), '#14203e')
    main.save(buffer, 'MPO', save_all=True, append_images=[auxiliary])
    return buffer.getvalue()


def resource(data, name='В парке.JPG', role='main'):
    return dict(filename=name, size=len(data), sha256=sha256(data).hexdigest(), role=role)


@pytest.fixture
def inbox(tmp_path, monkeypatch):
    monkeypatch.setattr(phone, 'RESERVE', 0)
    return phone.PhoneInbox(tmp_path / 'phone')


def publish(inbox, data, name='test.jpg'):
    spec = dict(files=[resource(data, name)])
    uid = inbox.begin(spec)['upload_id']
    inbox.chunk(uid, 'main', 0, data)
    return uid, inbox.finish(uid)['id']


def test_original_is_durable_before_render_and_recovers(inbox, monkeypatch):
    from fotoarchive import media
    still = photo('HEIF')
    with monkeypatch.context() as patch:
        patch.setattr(media, 'open_rgb', lambda path: pytest.fail('decoded in foreground'))
        patch.setattr(Image.Image, 'thumbnail', lambda *args: pytest.fail('resized in foreground'))
        uid, aid = publish(inbox, still, 'original.heic')
    folder = inbox._folder(uid, True)
    assert not (folder / 'thumb.jpg').exists()
    assert not (folder / 'preview.jpg').exists()
    assert inbox.get('original', aid, 1)[0].read_bytes() == still
    assert inbox.page(0, 10)['items'][0]['id'] == aid
    assert inbox.finish(uid)['id'] == aid
    restarted = phone.PhoneInbox(inbox.root)
    assert restarted.render_next()
    assert not restarted.render_next()
    for kind in ('thumb', 'preview'):
        with Image.open(restarted.get(kind, aid, 1)) as image:
            image.verify()
    assert restarted.get('original', aid, 1)[0].read_bytes() == still


@pytest.mark.parametrize('fmt, name', [('JPEG', 'gps.jpg'), ('HEIF', 'gps.heic')])
def test_photo_coordinates_only_in_details_even_after_restart(inbox, fmt, name, monkeypatch):
    from fotoarchive import location, media
    from PIL.TiffImagePlugin import IFDRational
    exif = Image.Exif()
    exif[34853] = {1: 'S', 2: tuple(map(IFDRational, [12, 30, 0])),
                   3: 'W', 4: tuple(map(IFDRational, [45, 15, 0]))}
    buf = BytesIO()
    Image.new('RGB', (40, 30), 'teal').save(buf, fmt, exif=exif)
    _, aid = publish(inbox, buf.getvalue(), name)
    restarted = phone.PhoneInbox(inbox.root)
    assert not {'latitude', 'longitude'} & restarted.page(0, 10)['items'][0].keys()
    details = restarted.get('details', aid, 1)
    assert (details['latitude'], details['longitude']) == (-12.5, -45.25)
    assert 'geo_json' not in details
    assert restarted.get('original', aid, 1)[0].read_bytes() == buf.getvalue()
    def broken(path):
        raise ValueError('bad EXIF')
    monkeypatch.setattr(location, 'extract_location', broken)
    fallback = restarted.get('details', aid, 1)
    assert fallback['filename'] == name and 'latitude' not in fallback


def test_slow_decoder_does_not_block_finish_or_repeat_work(inbox, monkeypatch):
    from fotoarchive import media
    started, release = Event(), Event()
    real, calls = media.open_rgb, []

    def blocked(path):
        calls.append(path)
        started.set()
        assert release.wait(timeout=15)
        return real(path)

    monkeypatch.setattr(media, 'open_rgb', blocked)
    _, first = publish(inbox, photo())
    with ThreadPoolExecutor(max_workers=3) as pool:
        background = pool.submit(inbox.render_next)
        try:
            assert started.wait(timeout=5)
            visible = pool.submit(inbox.get, 'thumb', first, 1)
            other = pool.submit(publish, inbox, photo('HEIF'), 'other.heic')
            _, second = other.result(timeout=5)
            assert first != second and inbox.page(0, 10)['total'] == 2
        finally:
            release.set()
        assert background.result() and visible.result().is_file()
    assert len(calls) == 1
    assert inbox.render_next() and not inbox.render_next()


def test_renderer_failure_leaves_original_and_other_jobs_intact(inbox, monkeypatch):
    data = photo()
    uid, aid = publish(inbox, data)
    folder = inbox._folder(uid, True)
    _, other = publish(inbox, photo('HEIF'), 'other.heic')
    with monkeypatch.context() as patch:
        def broken(*args, **kwargs):
            raise OSError('simulated disk failure')
        patch.setattr(Image.Image, 'save', broken)
        assert inbox.render_next()
    assert not any(folder.glob('.render-*')) and not (folder / 'thumb.jpg').exists()
    assert inbox.get('original', aid, 1)[0].read_bytes() == data
    with pytest.raises(phone.TransferError, match='preview_pending'):
        inbox.get('thumb', aid, 1)
    assert inbox.render_next() and not inbox.render_next()
    assert inbox.get('thumb', other, 1).is_file()
    with sqlite3.connect(inbox.database) as db:
        db.execute('UPDATE preview_jobs SET due=0')
    db.close()
    assert phone.PhoneInbox(inbox.root).render_next()
    assert inbox.get('thumb', aid, 1).is_file()
    assert inbox.get('original', aid, 1)[0].read_bytes() == data


def test_validation_and_reserve(inbox, monkeypatch):
    good = resource(photo())
    for bad in [None, [], [None], [good,good], [good | {'role':'motion'}],
                [good | {'size':True}], [good | {'sha256':'../'}],
                [good,good | {'role':'motion'}], [good | {'filename':'../private.jpg'}],
                [good | {'filename':r'C:\other.jpg'}], [good | {'filename':'other.py'}]]:
        with pytest.raises(ValueError):
            inbox.begin(dict(files=bad))
    monkeypatch.setattr(phone, 'RESERVE', 2**65)
    with pytest.raises(phone.TransferError) as err:
        inbox.begin(dict(files=[good]))
    assert err.value.status == 507
    assert inbox.page(0, 5)['total'] == 0


def test_bad_chunk_recovery_publish_and_replay(inbox):
    image = photo()
    spec = dict(files=[resource(image)], captured_at='2024-01-01T04:05:06')
    uid = inbox.begin(spec)['upload_id']
    inbox.chunk(uid, 'main', 0, bytes(len(image)))
    with pytest.raises(phone.TransferError, match='checksum'):
        inbox.finish(uid)
    assert inbox.begin(spec)['offsets'] == {'main':0}
    assert inbox.chunk(uid, 'main', 0, image[:101])['offset'] == 101
    again = phone.PhoneInbox(inbox.root)
    assert again.begin(spec)['offsets'] == {'main':101}
    with pytest.raises(phone.TransferError, match='check_offset'):
        again.chunk(uid, 'main', 0, image[:101])
    with pytest.raises(phone.TransferError, match='incomplete'):
        again.finish(uid)
    again.chunk(uid, 'main', 101, image[101:])
    with ThreadPoolExecutor(max_workers=3) as pool:
        ids = list(pool.map(again.finish, [uid]*3))
    assert ids[0] == ids[1] == ids[2]
    aid = ids[0]['id']
    assert again.begin(dict(files=[resource(image,'copy.jpeg')]))['complete']
    page = again.page(0, 10)
    assert page['total'] == page['files'] == 1
    assert page['items'][0]['captured_at'] == '2002-03-04T05:06:07'
    assert page['items'][0]['width'] == 110
    with sqlite3.connect(again.database) as db:
        db.execute('UPDATE imports SET item=NULL')
    db.close()
    assert inbox.begin(spec)['complete']  # crash between rename and commit
    assert inbox.get('original', aid, 1)[0].read_bytes() == image
    with pytest.raises(FileNotFoundError):
        inbox.get('original', aid, 2)
    with pytest.raises(FileNotFoundError):
        inbox.get('video', aid, 1)
    with pytest.raises(phone.TransferError):
        inbox.chunk(uid, 'main', 0, b'x')


@pytest.mark.parametrize('name', ['Camera.JPG', 'Camera.jpeg'])
def test_retry_multiframe_jpeg_without_resending_or_flattening(inbox, name):
    data = multi_picture_jpeg()
    spec = dict(files=[resource(data, name)])
    uid = inbox.begin(spec)['upload_id']
    inbox.chunk(uid, 'main', 0, data)
    # A previous server may have received all bytes but rejected the format.
    restarted = phone.PhoneInbox(inbox.root)
    receipt = restarted.begin(spec)
    assert not receipt['complete'] and receipt['offsets'] == {'main': len(data)}
    aid = restarted.finish(uid)['id']
    assert restarted.begin(spec)['complete'] and restarted.finish(uid)['id'] == aid
    assert restarted.page(0, 10)['total'] == 1
    path, exported = restarted.get('original', aid, 1)
    assert exported == name and path.read_bytes() == data
    with Image.open(path) as original:
        assert original.format == 'MPO' and original.n_frames == 2
        original.seek(1)
        original.load()
    assert restarted.render_next()
    with Image.open(restarted.get('thumb', aid, 1)) as thumb:
        assert thumb.size == (160, 110)
    assert path.read_bytes() == data


@pytest.mark.parametrize('renamed', [False, True])
def test_wrong_jpg_suffix_recovery_on_either_side_of_rename(inbox, renamed):
    data = photo('PNG')
    spec = dict(files=[resource(data, 'Shot.02.JPG')])
    uid = inbox.begin(spec)['upload_id']
    inbox.chunk(uid, 'main', 0, data)
    with sqlite3.connect(inbox.database) as db:
        db.row_factory = sqlite3.Row
        item = inbox._verify(inbox._lookup(db, uid))
    db.close()
    folder = inbox._folder(uid, True)
    if renamed:
        (folder / 'main.jpg').rename(folder / 'main.png')
    restarted = phone.PhoneInbox(inbox.root)
    assert restarted.begin(spec)['complete']
    aid = item['id']
    assert restarted.finish(uid)['id'] == aid
    path, exported = restarted.get('original', aid, 1)
    assert exported == 'Shot.02.png' and path.name == 'main.png'
    assert not (folder / 'main.jpg').exists() and path.read_bytes() == data
    assert restarted.page(0, 10)['items'][0]['extension'] == '.png'
    assert restarted.get('details', aid, 1)['filename'] == exported
    assert restarted.get('preview', aid, 1).is_file()
    assert restarted.begin(dict(files=[resource(data, 'Copy.png')]))['complete']
    assert restarted.page(0, 10)['total'] == 1


def test_recovery_will_not_publish_an_unverified_replacement(inbox):
    data = photo('PNG')
    spec = dict(files=[resource(data, 'Shot.JPG')])
    uid = inbox.begin(spec)['upload_id']
    inbox.chunk(uid, 'main', 0, data)
    with sqlite3.connect(inbox.database) as db:
        db.row_factory = sqlite3.Row
        inbox._verify(inbox._lookup(db, uid))
    db.close()
    folder = inbox._folder(uid, True)
    old, new = folder / 'main.jpg', folder / 'main.png'
    new.write_bytes(bytes(len(data)))
    with pytest.raises(phone.TransferError, match='inconsistent_storage'):
        inbox.finish(uid)
    assert old.read_bytes() == data and new.read_bytes() == bytes(len(data))
    old.rename(folder / 'saved.jpg')
    with pytest.raises(phone.TransferError, match='inconsistent_storage'):
        inbox.finish(uid)
    assert inbox.page(0, 10)['total'] == 0


def test_jpg_correction_does_not_accept_broken_files_or_bypass_digest(inbox):
    png = photo('PNG')
    truncated = png[:len(png)//2]
    with pytest.raises(phone.TransferError, match='unreadable_media'):
        publish(inbox, truncated, 'Broken.JPG')
    uid = inbox.begin(dict(files=[resource(png, 'Still.JPG')]))['upload_id']
    inbox.chunk(uid, 'main', 0, png[:-1] + bytes([png[-1] ^ 1]))
    with pytest.raises(phone.TransferError, match='checksum'):
        inbox.finish(uid)
    assert inbox.page(0, 10)['total'] == 0


def test_failure_codes_do_not_expose_names_or_media(inbox):
    movie = b'not a movie'
    still = photo()
    files = [resource(still), resource(movie, "private.MOV", "motion")]
    uid = inbox.begin(dict(files=files))["upload_id"]
    inbox.chunk(uid, 'main', 0, still)
    inbox.chunk(uid, 'motion', 0, movie)
    with pytest.raises(phone.TransferError) as err:
        inbox.finish(uid)
    assert err.value.response() == dict(error='unreadable_media', role='motion', detail='invalid_container')
    assert inbox.page(0, 5)['total'] == 0
    with pytest.raises(phone.TransferError) as err:
        publish(inbox, still, "private.HEIC")
    assert err.value.response() == dict(error='unreadable_media', role='main', detail='format_mismatch')


def test_readable_file_with_bad_tags_and_photokit_date(inbox, monkeypatch):
    from fotoarchive import media
    def broken(*args, **kwargs):
        raise ValueError('bad date')
    monkeypatch.setattr(media, 'metadata_from_image', broken)
    date = '2026-03-15T10:21:29'
    data = photo()
    uid = inbox.begin(dict(files=[resource(data)], captured_at=date))['upload_id']
    inbox.chunk(uid, 'main', 0, data)
    aid = inbox.finish(uid)['id']
    assert inbox.page(0, 5)['items'][0]['captured_at'] == date
    assert inbox.get('original', aid, 1)[0].read_bytes() == data
    assert inbox.render_next()


def test_phone_and_catalog_have_stable_mixed_pages(inbox):
    class Archive:
        def page(self, data, hidden=None):
            ordered = list(range(1, 21))
            if data['sort'] in ('newest', 'added'):
                ordered.reverse()
            start = data.get('offset', 0)
            items = [dict(id=i, filename=f'a{i:02}.jpg', captured_at=f'2026-03-{i:02}T00:00:00')
                     for i in ordered[start:start+data['limit']]]
            return dict(items=items, total=20, files=26, offset=start, more=False)
    reader = Archive()
    for day in (14, 2, 20, 1, 22):
        data = photo()+bytes([day])
        uid = inbox.begin(dict(files=[resource(data, f'b{day:02}.jpg')],
                               captured_at=f'2026-03-{day:02}T00:00:00'))['upload_id']
        inbox.chunk(uid, 'main', 0, data)
        inbox.finish(uid)
        # Older versions left the capture date null for files without EXIF.
        with sqlite3.connect(inbox.database) as db:
            db.execute("UPDATE imports SET item=json_set(item,'$.captured_at',NULL) WHERE uid=?", (uid,))
        db.close()
    assert inbox.page(0, 1)['items'][0]['captured_at'].startswith('2026-03-22')
    for order in ('newest', 'oldest', 'added', 'name'):
        full = inbox.catalog_page(reader, dict(sort=order, limit=72, offset=0))
        assert (full['total'], full['files'], full['phone_total']) == (25, 31, 5)
        assert len({item['id'] for item in full['items']}) == 25
        if order == 'newest':
            assert full['items'][0]['captured_at'].startswith('2026-03-22')
        for size in (1, 3, 10):
            items = []
            for start in range(0, 29, size):
                result = inbox.catalog_page(reader, dict(sort=order, limit=size, offset=start))
                items += result['items']
                assert result['more'] == (start + size < 25)
            assert items == full['items']
        assert inbox.catalog_page(reader, dict(sort=order, limit=5, q='x'))['total'] == 20
        assert inbox.catalog_page(reader, dict(sort=order, limit=5, media_kind='video'))['phone_total'] == 0
        assert inbox.catalog_page(reader, dict(sort=order, limit=5, date_from='2026-03-20'))['phone_total'] == 2


def test_video_pagination_and_invalid_media(inbox, tmp_path):
    for bad, filename in [(b'#EXTM3U\nfile:///tmp/x', 'bad.mov'), (b'bad', 'bad.jpg'), (photo(), 'bad.heic')]:
        uid = inbox.begin(dict(files=[resource(bad,filename)]))['upload_id']
        inbox.chunk(uid, 'main', 0, bad)
        with pytest.raises(phone.TransferError, match='unreadable_media'):
            inbox.finish(uid)
    # A bad extension must not permanently poison a later retry as a JPEG.
    movie = make_video(tmp_path / 'x.mov', 2).read_bytes()
    assert inbox.begin(dict(files=[resource(photo())]))['offsets']['main'] == len(photo())
    inbox.finish(inbox.begin(dict(files=[resource(photo())]))['upload_id'])
    for data, name in [(movie,'clip.MOV'), (photo('PNG'),'a.PNG')]:
        uid = inbox.begin(dict(files=[resource(data,name)]))['upload_id']
        inbox.chunk(uid, 'main', 0, data)
        inbox.finish(uid)
    assert inbox.page(0,1)['more']
    page = inbox.page(1,1)
    assert page['more'] and page['total'] == 3
    assert not inbox.page(2,1)['more']
    card = page['items'][0]
    assert card['duration_ms'] == 2000 and card['media_kind'] == 'video'
    assert inbox.get('video',card['id'],1).read_bytes() == movie


def test_vault_files_index_in_place_and_reconcile(tmp_path,catalog,monkeypatch):
    from webapp import disk, processing, imports
    from webapp.reconcile import Reconciler
    monkeypatch.setattr(phone,'RESERVE',0)
    root = tmp_path/'vault'
    root.mkdir()
    (root/'.fotoarchive-vault').touch()
    box = phone.PhoneInbox(root/'archive',archive_id='test')
    box.root.mkdir()
    box.create_private()
    folder = box.media/'2020'/'Поездка'
    folder.mkdir(parents=True)
    original = folder/'Снимок.JPG'
    data = photo()
    original.write_bytes(data)
    hidden = box.media/'.private'
    hidden.mkdir()
    (hidden/'copy.jpg').write_bytes(data)
    foreign = tmp_path/'foreign.jpg'
    foreign.write_bytes(data)
    (folder/'linked.jpg').symlink_to(foreign)
    (folder/'folder').symlink_to(tmp_path,target_is_directory=True)
    scanner = disk.Scanner(catalog.cfg)
    scanner.scan(box,False)
    assert imports.status(box,None,archive=True)['photos']==0  # still being copied
    processing.change(box,'disk',False)
    scanner.scan(box,False,0)
    assert imports.status(box,None,archive=True)['photos']==0
    processing.change(box,'disk',True)
    scanner.scan(box,False,0)
    assert box.page(0,20)['total']==0
    assert imports.status(box,None,archive=True)['photos']==1
    item = box.catalog_page(None,{'folder':'С диска/2020'})['items'][0]
    aid = item['id']
    assert box.get('original',aid,1)[0].samefile(original)
    assert box.render_next() and box.get('thumb',aid,1).is_file()
    check = Reconciler(None,box)
    assert check.check({'items':[{'files':[resource(data,'image.jpg')]}]})['results']==['inbox']
    scanner.scan(box,False,0)
    assert not box.render_next()
    assert [p for p in box.media.rglob('main.jpg')]==[]
    original.write_bytes(photo('PNG'))
    with pytest.raises(FileNotFoundError):
        box.get('original',aid,1)
    scanner.scan(box,False,0)
    assert box.catalog_page(None,{})['total']==1
    assert box.catalog_page(None,{})['items'][0]['id']!=aid
    assert original.read_bytes()==photo('PNG')
    original.unlink()
    original.symlink_to(foreign)
    with pytest.raises(FileNotFoundError):
        box.get('original',aid+2,1)


def test_hidden_disk_folder_keeps_jobs_and_retries_only_old_errors(tmp_path,catalog,monkeypatch):
    from webapp import disk, visibility
    from contextlib import closing
    monkeypatch.setattr(phone,'RESERVE',0)
    root = tmp_path/'vault'
    root.mkdir()
    (root/'.fotoarchive-vault').touch()
    box = phone.PhoneInbox(root/'archive',archive_id='test')
    box.root.mkdir()
    box.create_private()
    name = "2020_100%'"
    folder = box.media/name
    folder.mkdir()
    (folder/'photo.jpg').write_bytes(photo())
    scanner = disk.Scanner(catalog.cfg)
    scanner.scan(box,False,0)
    aid = box.catalog_page(None,{})['items'][0]['id']
    assert box.render_next()
    thumbnail = box.get('thumb',aid,1)
    saved = thumbnail.stat().st_mtime_ns
    with closing(box._open()) as db:
        db.execute("""INSERT INTO analysis(stage,asset,version,model,state,value)
                   VALUES('embedding',?,1,'test','done',x'01')""",(aid,))
    rule = dict(folder='С диска/'+name,hidden=True)
    visibility.folders(box,None,rule)
    (folder/'new').mkdir()
    (folder/'new'/'photo.jpg').write_bytes(photo())
    sibling = box.media/(name+'1')
    sibling.mkdir()
    (sibling/'other.jpg').write_bytes(photo())
    with monkeypatch.context() as patch:
        inspect = disk.inspect
        def selective(box, rel, st):
            if '/new/' in rel:
                raise ValueError('older decoder')
            return inspect(box,rel,st)
        patch.setattr(disk,'inspect',selective)
        scanner.scan(box,False,0)
    assert box.render_next() and not box.render_next()
    scanner.scan(box,False,0)
    assert not box.render_next()
    disk.Scanner(catalog.cfg).scan(box,False,0)
    assert box.render_next() and not box.render_next()
    assert [a['filename'] for a in box.catalog_page(None,{})['items']]==['other.jpg']
    assert box.catalog_page(None,dict(q='photo'))['total']==0
    assert dict(visibility.folders(box,None)['folders'])[rule['folder']]==2
    visibility.folders(box,None,dict(rule,hidden=False))
    assert box.catalog_page(None,dict(q='photo'))['total']==2
    assert box.get('thumb',aid,1).stat().st_mtime_ns==saved
    with closing(box._open()) as db:
        assert db.execute('SELECT state, value FROM analysis WHERE asset=?',(aid,)).fetchone()[:]==('done',b'\x01')
        assert db.execute('SELECT sum(error) FROM disk_files').fetchone()[0]==0
    assert not box.render_next()


def test_vault_owner_keeps_snapshot_and_archive_separate(catalog,monkeypatch):
    from webapp import disk,imports,processing
    from webapp.library import Library
    from contextlib import closing
    from types import SimpleNamespace
    monkeypatch.setattr(phone,'RESERVE',0)
    root = catalog.cfg.data_dir/'archives'
    root.mkdir(exist_ok=True)
    (root/'.fotoarchive-vault').touch()
    media = root/'primary'/'Media'
    folder = media/'2003'
    folder.mkdir(parents=True)
    (folder/'a.jpg').write_bytes(photo())
    (folder/'new.jpg').write_bytes(photo())
    try:
        (catalog.cfg.data_dir/'phone-inbox').symlink_to('archives/primary',target_is_directory=True)
    except OSError:
        pytest.skip('requires links')
    box = phone.PhoneInbox(catalog.cfg.data_dir/'phone-inbox')
    uid,aid = publish(box,photo('PNG'),'still.png')
    original = box.get('original',aid,1)[0]
    assert original.is_relative_to(media/'FotoArchive-Uploads')
    scanner = disk.Scanner(catalog.cfg)
    scanner.scan(box,True,0)
    assert box.page(0,20)['total']==1
    with closing(Library(catalog.cfg)) as lib:
        assert imports.status(box,lib,archive=True)['original_files']==12
    controller = processing.Controller(catalog.cfg)
    report = controller.report([(SimpleNamespace(owner=True,name='primary'),box)])
    controller.library.close()
    assert report['archives'][0]['photos']==11
    assert not any(s['active'] for s in report['archives'][0]['stages'])
    assert original.read_bytes()==photo('PNG')


def test_gpu_queue_scoped_resume_and_local_results(inbox,catalog,monkeypatch):
    from webapp import processing
    from types import SimpleNamespace
    from fotoarchive.remote_protocol import unpack
    _,aid = publish(inbox,photo())
    accounts = [(SimpleNamespace(name='sample',owner=False,archive_id='sample'),inbox)]
    controller = processing.Controller(catalog.cfg)
    class Fake:
        def __init__(self,path):
            pass
        def request(self,op,data=b'',**kw):
            if op=='cache':
                return {'state':'miss'}
            if op=='start':
                assert kw['stage']=='caption' and kw['scope']=='sample'
                assert 'exif' not in Image.open(BytesIO(unpack(data))).info
                return {'state':'submitted'}
            if op=='poll':
                return {'state':'done','value':{'description':'Тест'}}
            assert op=='ack' and kw['saved']
            return {'state':'ok'}
        def close(self):
            pass
    monkeypatch.setattr(processing,'Gateway',Fake)
    monkeypatch.setattr(processing.time,'sleep',lambda _:None)
    assert not controller.next_job(accounts)
    processing.change(inbox,'caption',True)
    job = controller.next_job(accounts)
    assert job and job[2][1]==aid
    processing.change(inbox,'all',False)
    controller.run(*job)
    assert not controller.next_job(accounts)
    processing.change(inbox,'all',True)
    controller.run(*controller.next_job(accounts))
    assert not controller.next_job(accounts)
    assert processing.describe(inbox,aid,1,{})['description']=='Тест'
    assert not processing.describe(inbox,aid,2,{})
    controller.disconnect()


def test_gpu_cache_shared_between_models_reconnect_and_eviction(inbox,catalog,monkeypatch):
    from webapp import processing
    from types import SimpleNamespace
    _,aid = publish(inbox,photo())
    cache, sent = set(), []
    user = SimpleNamespace(archive_id='test')
    class Connection:
        def request(self,op,data=b'',**kw):
            if op=='cache':
                return {'state':'hit' if kw['blob'] in cache else 'miss'}
            assert op=='start'
            if kw['blob'] not in cache:
                assert data and sha256(data).hexdigest()==kw['blob']
                cache.add(kw['blob'])
            else:
                assert not data
            sent.append(len(data))
            return {'state':'submitted'}
    def run(stage):
        box = phone.PhoneInbox(inbox.root)
        processing.change(box,stage,True)
        job = (stage,aid,1,processing.MODELS[stage],0)
        return processing.dispatch(catalog.cfg,user,box,job,Connection(),lambda:False)
    run('embedding')
    with monkeypatch.context() as patch:
        patch.setattr(processing,'material',lambda *args:pytest.fail('second decode'))
        run('caption')
        run('faces')
    assert sent[0]>0 and sent[1:]==[0,0]
    cache.clear()
    run('caption')
    assert sent[3]==sent[0]


def test_real_https_live_pair_and_permissions(inbox, tmp_path, catalog):
    pytest.importorskip('aiohttp')
    from aiohttp import web, ClientSession, CookieJar
    from webapp.server import context, create_app
    from webapp.setup import configure
    folder = tmp_path / 'keys'
    pw = secrets.token_urlsafe(24)
    configure(folder,'192.168.11.20/24','user',pw)
    cfg = json.loads((folder/'account.json').read_text())
    movie = make_video(tmp_path / 'scene.mov', 2).read_bytes()
    still = photo('HEIF')
    spec = dict(files=[resource(still,'Парк.HEIC'), resource(movie,'Парк.MOV','motion')])

    async def check():
        runner = web.AppRunner(create_app(cfg,catalog.cfg))
        await runner.setup()
        site = web.TCPSite(runner,'127.0.0.1',0,ssl_context=context(folder))
        await site.start()
        base = 'https://127.0.0.1:'+str(runner.addresses[0][1])
        host = '127.0.0.1:8743'
        tls = ssl.create_default_context(cafile=str(folder/'server.pem'))
        headers = {'Host':host, 'X-FotoArchive':'1','Origin':'https://'+host}
        try:
            async with ClientSession(base, headers=headers, cookie_jar=CookieJar(unsafe=True)) as c:
                async def post(url, data):
                    return await c.post('/api/'+url, json=data, ssl=tls)
                async def get(url, **extra):
                    return await c.get(url, ssl=tls, headers=extra)
                async def put(role, data, offset=0, **extra):
                    return await c.put(f'/api/phone/chunk/{uid}/{role}?offset={offset}',
                                       data=data, ssl=tls, headers=extra)
                assert (await get('/api/phone')).status == 401
                assert (await post('phone/check',dict(items=[spec]))).status == 401
                assert (await post('phone/begin',spec)).status == 401
                assert (await post('login',dict(user='user',password=pw))).status == 200
                assert (await post('phone/check',dict(items=[spec]*65))).status == 400
                assert (await post('phone/check',dict(items=[dict(files=[])]))).status == 400
                for bad, reason in [('a.AVI','unsupported_format'), ('../a.png','invalid_filename')]:
                    failure = await post('phone/begin',dict(files=[spec['files'][0] | {'filename':bad}]))
                    assert failure.status == 400
                    assert await failure.json() == dict(error=reason, role='main')
                begin = await (await post('phone/begin',spec)).json()
                assert begin['offsets'] == {'main':0,'motion':0}
                uid = begin['upload_id']
                key = dict(upload_id=uid)
                assert (await put('main',still,Origin='https://invalid')).status == 403
                assert (await put('main',still,**{'X-FotoArchive':'0'})).status == 403
                assert (await put('main',still,**{'Content-Type':'text/plain'})).status == 403
                assert (await put('main',bytes(phone.CHUNK+1))).status == 413
                assert (await put('main',still)).status == 200
                assert (await put('main',still)).status == 409
                assert (await post('phone/finish',key)).status == 409
                assert (await (await get('/api/phone')).json())['total'] == 0
                assert (await (await post('phone/check',dict(items=[spec]))).json())['results'][0]!='inbox'
                assert (await put('motion',movie[:80])).status == 200
                assert (await (await post('phone/begin',spec)).json())['offsets']['motion'] == 80
                assert (await put('motion',movie[80:],80)).status == 200
                finished = await post('phone/finish',key)
                assert finished.status == 200, await finished.text()
                aid = (await finished.json())['id']
                page = await (await get('/api/phone?offset=0&limit=72')).json()
                assert page['total'] == 1 and not page['more']
                item = page['items'][0]
                assert item['media_kind'] == 'photo' and item['live_id'] == aid+1
                stats = await (await get('/api/status')).json()
                assert (stats['photos'],stats['videos'],stats['original_files']) == (10,1,12)
                assert stats['original_bytes'] == 10+len(still)+len(movie)
                legacy = await (await post('page', dict(sort='added', limit=4))).json()
                mixed = await (await post('page', dict(sort='added', limit=4, include_phone=True))).json()
                assert mixed['phone_total'] == 1 and mixed['items'][0]['id'] == aid
                assert mixed['total'] == legacy['total']+1 and mixed['files'] == legacy['files']+1
                assert all(x['id'] != aid for x in legacy['items'])
                assert (await (await get(f'/media/details/{aid}/1')).json())['filename'] == 'Парк.HEIC'
                assert (await (await post('phone/check',dict(items=[spec]))).json())=={'results':['inbox']}
                assert (await (await post('phone/check',dict(items=[dict(files=[resource(movie)])]))).json())=={'results':['inbox']}
                for kind in ['thumb','preview','tiny']:
                    result = await get(f'/media/{kind}/{aid}/1')
                    assert result.status == 200 and result.content_type == 'image/jpeg'
                    if kind=='tiny':
                        assert max(Image.open(BytesIO(await result.read())).size)<=88
                original = await get(f'/media/original/{aid}/1')
                assert await original.read() == still and '.HEIC' in original.headers['Content-Disposition']
                assert await (await get(f'/media/original/{aid+1}/1')).read() == movie
                part = await get(f'/media/video/{aid+1}/1', Range='bytes=8-99')
                assert part.status == 206 and await part.read() == movie[8:100]
                assert (await get(f'/media/live/{aid+1}/1')).status == 200
                assert (await get(f'/media/hover/{aid+1}/1')).status == 200
                assert (await get(f'/media/live/{aid}/1')).status == 404
                # The unchanged iPhone client sends a generic JPG name. Both
                # the download and the archive audit must resolve the same bytes.
                for data, name in [(multi_picture_jpeg(), 'Shot.JPG'), (photo('PNG'), 'Shot.png')]:
                    upload = dict(files=[resource(data, 'Shot.JPG'), resource(movie, 'Shot.MOV', 'motion')])
                    uid = (await (await post('phone/begin',upload)).json())['upload_id']
                    assert (await put('main', data)).status == 200
                    assert (await put('motion', movie)).status == 200
                    answer = await post('phone/finish', dict(upload_id=uid))
                    assert answer.status == 200
                    photo_id = (await answer.json())['id']
                    assert (await (await post('phone/begin', upload)).json())['complete']
                    assert (await (await post('phone/check', dict(items=[upload]))).json())['results'] == ['inbox']
                    assert (await (await get(f'/media/details/{photo_id}/1')).json())['filename'] == name
                    original = await get(f'/media/original/{photo_id}/1')
                    assert original.headers['Content-Disposition'].endswith(name)
                    assert await original.read() == data
                    assert await (await get(f'/media/original/{photo_id+1}/1')).read() == movie
                    assert (await get(f'/media/thumb/{photo_id}/1')).status == 200
                assert (await post('logout',{})).status == 200
                assert (await get(f'/media/original/{aid}/1')).status == 401
        finally:
            await runner.cleanup()
    asyncio.run(check())
