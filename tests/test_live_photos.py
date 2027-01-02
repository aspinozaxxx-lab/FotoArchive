"""Live Photo grouping is a presentation choice. Both originals remain catalogued."""
from contextlib import closing
import hashlib
import json
import struct
from uuid import uuid4

import pytest

from fotoarchive import live_photos as live
from fotoarchive.catalog import Filters
from fotoarchive.collections_store import edit, summary
from fotoarchive.config import Settings
from fotoarchive.library import Library
from fotoarchive.navigation import navigation_counts
from fotoarchive.search_session import SearchSession
from test_workspace_v07 import catalog


def maker_note(uid,key=17):
    return b'Apple iOS\x00\x00\x01MM'+struct.pack('>HHHII',1,key,2,37,32)+bytes(4)+str(uid).encode()+b'\0'


def test_metadata_is_required_even_for_short_movies(tmp_path):
    uid = uuid4()
    note = maker_note(uid)
    assert live.photo_id(note)==uid.hex
    for malformed in (None,note[:-2],maker_note(uid,19),b'Not Apple'+note[9:],b'Apple iOS\0',b''):
        assert not live.photo_id(malformed)
    movie = tmp_path/'clip.MOV'
    def atom(key,body):
        return struct.pack('>I',len(body)+8)+key+body
    marker = b'com.apple.quicktime.still-image-time'
    tags = {'com.apple.quicktime.content.identifier':str(uid)}
    movie.write_bytes(atom(b'mdat',marker)+atom(b'moov',b'other'))
    assert not live.live_motion(movie,tags,1000)
    assert live.live_motion(movie,tags|{'com.apple.quicktime.live-photo.auto':'1'},1000)==uid.hex
    movie.write_bytes(atom(b'mdat',bytes(200))+atom(b'moov',marker))
    assert live.live_motion(movie,tags,3200)==uid.hex
    assert not live.live_motion(movie,{},3200)
    assert not live.live_motion(movie,tags,65000)
    assert not live.live_motion(movie.with_suffix('.mp4'),tags,3000)
    movie.write_bytes(bytes(7))
    assert not live.still_time(movie)


def add_live(catalog):
    uid = uuid4().hex
    with catalog.db:
        catalog.db.execute("UPDATE assets SET extension='.mov',filename='a.mov' WHERE id=7")
        catalog.db.execute("""UPDATE assets SET extension='.mov',filename='g.mov',media_kind='video'
             WHERE id=6""")
        catalog.db.execute("""UPDATE assets SET extension='.mov',filename='regular.mov',media_kind='video'
             WHERE id=4""")
    records = [(1,1,uid,0),(7,1,uid,1),(6,1,uuid4().hex,1)]
    assert live.install(catalog,(records,True))==3
    assert not live.install(catalog,(records,True))
    assert live.links(catalog)=={7:1,6:None}


def test_one_photo_without_video_duplicate_and_reversible_visibility(catalog):
    add_live(catalog)
    photos,total = catalog.browse(Filters(media_kind='photo'))
    assert total==8 and {a['id'] for a in photos if a.get('live_id')}=={1,6}
    assert [a['id'] for a in catalog.browse(Filters(media_kind='video'))[0]]==[4]
    assert catalog.browse(Filters())[1]==9
    assert catalog.get(7)['media_kind']=='video'
    nav = navigation_counts(catalog,Filters())
    assert nav['media']=={'photo':8,'video':1}
    assert sum(x['count'] for x in nav['folders'])==9
    assert navigation_counts(catalog,Filters(date_from='2003-05-01',date_to='2003-05-01'))['media']=={'photo':4,'video':1}
    with catalog.db:
        catalog.db.execute('UPDATE assets SET present=0 WHERE id=1')
    assert live.links(catalog)[7] is None
    assert catalog.browse(Filters(media_kind='photo'))[1]==8
    with catalog.db:
        catalog.db.execute('UPDATE assets SET present=1 WHERE id=1')
        catalog.db.execute('UPDATE assets SET version=2 WHERE id=7')
    assert 7 not in live.links(catalog)
    assert catalog.browse(Filters(media_kind='video'))[1]==2


def test_ranked_motion_hits_collapse_to_still(catalog):
    add_live(catalog)
    import numpy as np
    from fotoarchive.search import SearchIndex
    idx = SearchIndex.__new__(SearchIndex)
    idx.catalog = catalog
    f = Filters(media_kind='photo',date_from='2003-05-01',date_to='2003-05-01')
    assert live.searchable_pairs(catalog,f)=={7:(1,1)}
    assert 'asset_id IN (7)' in idx.filter_where(f)
    assert not live.searchable_pairs(catalog,Filters(media_kind='video'))
    assert not live.searchable_pairs(catalog,Filters(folder='2004'))
    class Index:
        def candidates(self,*args,offset,**kwargs):
            return [] if offset else [catalog.get(7)|dict(unit_id='7:frame:0'),catalog.get(1)]
    session = SearchSession(catalog,Index(),1,f,'движение',np.ones(768),[])
    items = session.page(expand=True)['items']
    assert len(items)==1 and items[0]['id']==1 and items[0]['live_id']==7 and not items[0].get('unit_id')


def test_collection_counts_and_browse_modes(catalog):
    add_live(catalog)
    from webapp.library import Library as Web
    both = edit(catalog.db,'create',name='Пара',items=[(7,1),(1,1)])['collection_id']
    just_motion = edit(catalog.db,'create',name='Часть',items=[(7,1)])['collection_id']
    assert all(c['videos']==0 and c['total']==1 for c in summary(catalog.db)['collections'])
    with closing(Web(catalog.cfg)) as app:
        for stacks in [True,False]:
            assert app.page(dict(stacks=stacks))['files']==9
            p = app.page(dict(media_kind='photo',stacks=stacks))
            assert p['files']==8 and all(a['media_kind']=='photo' for a in p['items'])
            p = app.page(dict(media_kind='video',stacks=stacks))
            assert p['files']==1 and [a['id'] for a in p['items']]==[4]
            for cid,aid in [(both,1),(just_motion,7)]:
                p = app.page(dict(collection_id=cid,stacks=stacks,media_kind='photo'))
                assert p['files']==1 and p['items'][0]['id']==aid and p['items'][0]['live_id']==7
                assert 'live_path' not in p['items'][0]
                picked=Library(catalog).command(dict(action='library_pick_page',collection_id=cid))
                assert [a['id'] for a in picked['items']]==[aid]
        p = app.page(dict(media_kind='photo',stacks=False))
        assert sorted(a['live_id'] for a in p['items'] if a.get('live_id'))==[6,7]


def test_upgrade_reads_only_likely_pairs_and_web_preview(catalog):
    import av
    from PIL import Image
    from fotoarchive.playback_smoke import make_clip
    from webapp.library import Files
    uid = uuid4()
    root = catalog.cfg.root
    root.mkdir(exist_ok=True,parents=True)
    still,clip = root/'a.jpg',root/'a.mov'
    tags = Image.Exif()
    tags[34665] = {37500:maker_note(uid)}
    Image.new('RGB',(140,70),'#008888').save(still,exif=tags)
    make_clip(clip)
    md = json.dumps({'video_tags':{'com.apple.quicktime.content.identifier':str(uid),
                      'com.apple.quicktime.live-photo.auto':'1'}})
    def digest():
        return [hashlib.sha256(p.read_bytes()).digest() for p in (still,clip)]
    original = digest()
    with catalog.db:
        for i,path in [(1,still),(7,clip)]:
            stat = path.stat()
            catalog.db.execute('UPDATE assets SET path=?,filename=?,extension=?,size=?,mtime_ns=? WHERE id=?',
                (str(path),path.name,path.suffix,stat.st_size,stat.st_mtime_ns,i))
        catalog.db.execute('UPDATE assets SET metadata_json=?,duration_ms=750 WHERE id=7',(md,))
    files = Files(catalog.cfg)
    with pytest.raises(FileNotFoundError):
        files.get('live',7,1)
    assert live.scan_existing(catalog.cfg,lambda:True)==([],False)
    assert live.install(catalog,live.scan_existing(catalog.cfg))==2
    assert live.scan_existing(catalog.cfg)==([],True)
    assert files.get('details',1,1)['live_id']==7
    assert files.get('original',1,1)==still
    assert files.get('original',7,1)==clip
    target = files.get('live',7,1)
    with av.open(str(target)) as movie:
        assert movie.streams.video[0].name=='h264' and not movie.streams.audio
        assert sum(1 for _ in movie.decode(video=0))==18
    assert files.get('live',7,1)==target and digest()==original
    small = files.get('hover',7,1)
    assert small!=target
    with av.open(str(small)) as movie:
        assert max(movie.streams.video[0].width,movie.streams.video[0].height)<=480
        assert not movie.streams.audio and sum(1 for _ in movie.decode(video=0))==18
    with catalog.db:
        catalog.db.execute('UPDATE assets SET present=0 WHERE id=7')
    with pytest.raises(FileNotFoundError):
        files.get('live',7,1)
    assert not files.get('details',1,1).get('live_id')


def test_compact_bars_in_library_and_table(qtbot,tmp_path):
    from fotoarchive.ui import MainWindow
    from test_ui import FakeBackend
    from test_canvas_v071 import photo
    w = MainWindow(Settings(data_dir=tmp_path),FakeBackend())
    qtbot.addWidget(w)
    w.resize(1060,705)
    w.show()
    w.on_event(dict(type='results',id=w.request_id,items=[photo(i+1) for i in range(80)],total=80))
    for mode in [0,1]:
        w.view_mode.setCurrentIndex(mode)
        qtbot.wait(60)
        top = w.gallery.mapTo(w,w.gallery.rect().topLeft()).y()
        bottom = w.height()-w.gallery.mapTo(w,w.gallery.rect().bottomLeft()).y()
        assert 0<top<=73 and 0<bottom<=35
        assert all(b.isVisible() for b in (w.thumbnail_size,w.processing_toggle,w.stacks_check,w.layout_button))
    w.close()
