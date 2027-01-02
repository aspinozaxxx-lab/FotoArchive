"""Private catalogue tests. Install requirements-web.txt for the HTTPS suite."""
import asyncio
import json
import secrets
import ssl
from contextlib import closing
from io import BytesIO
from zipfile import ZipFile

import pytest

import webapp
pytest.importorskip('aiohttp')
pytest.importorskip('argon2')
pytest.importorskip('cryptography')
from aiohttp import ClientSession, CookieJar, web
from argon2 import PasswordHasher
from webapp.library import Files, Library, save_selection
from webapp.server import COOKIE, IDLE, MAX_AGE, Sessions, create_app, context
from webapp.setup import configure
from test_workspace_v07 import catalog


def test_details_show_one_effective_point_without_adding_gps_to_cards(catalog):
    with catalog.db:
        catalog.db.execute('UPDATE assets SET latitude=0,longitude=-12.25 WHERE id IN (1,2)')
        catalog.db.execute('UPDATE assets SET user_latitude=42,user_longitude=23 WHERE id=2')
        catalog.db.execute('UPDATE assets SET user_latitude=-56.0,user_longitude=38.0 WHERE id=3')
        catalog.db.execute('UPDATE assets SET latitude=91,longitude=40 WHERE id=4')
        catalog.db.execute('UPDATE assets SET latitude=12,longitude=NULL WHERE id=5')
    files = Files(catalog.cfg)
    for aid, coords in [(1, (0, -12.25)), (2, (42, 23)), (3, (-56, 38))]:
        details = files.get('details', aid, 1)
        assert (details['latitude'], details['longitude']) == coords
        assert not {'user_latitude', 'user_longitude', 'geo_json'} & details.keys()
    for aid in (4, 5):
        assert not {'latitude', 'longitude'} & files.get('details', aid, 1).keys()
    with closing(Library(catalog.cfg)) as app:
        cards = app.page(dict(stacks=False))['items']
        assert cards and all(not {'latitude', 'longitude'} & card.keys() for card in cards)


def test_map_includes_manual_coordinates_combines_filters_and_releases(catalog):
    with catalog.db:
        catalog.db.execute('UPDATE assets SET latitude=55.5,longitude=37.5 WHERE id IN (1,2,7)')
        catalog.db.execute('UPDATE assets SET user_latitude=42,user_longitude=23 WHERE id=2')
        catalog.db.execute('UPDATE assets SET user_latitude=56.0,user_longitude=38.0 WHERE id=9')
    with closing(Library(catalog.cfg)) as app:
        area = dict(geo_bounds='37,55,38,56')
        for stacks in [False,True]:
            selection=app.page(dict(**area,stacks=stacks))
            assert selection['files']==3 and sum(p['count'] for p in selection['points'])==3
            assert app.counts(area)['media']=={'video':1,'photo':2}
            videos=app.page(dict(**area,stacks=stacks,media_kind='video'))
            assert videos['files']==1 and [a['id'] for a in videos['items']]==[7]
            assert sum(p['count'] for p in videos['points'])==1
            assert app.page(dict(**area,date_from='2004-01-01',stacks=stacks))['files']==1
            assert app.page(dict(geo_bounds='-12,5,0,9',stacks=stacks))['files']==0
            assert app.page(dict(stacks=stacks))['files']==10
            visible=app.page(dict(**area,stacks=stacks),frozenset(['2003']))
            assert visible['files']==1 and sum(p['count'] for p in visible['points'])==1
        for bad in ['na','-184,-4,40,56','75,56,40,57','-40,-60,1,nan','12,13,14']:
            with pytest.raises(ValueError):
                app.page(dict(geo_bounds=bad))


@pytest.mark.parametrize("portable",[False,True])
def test_web_faces_suggestions_multi_example_review_and_save(catalog,portable,monkeypatch):
    from PIL import Image
    import numpy as np
    from webapp.people import save_person,person,PersonChanged
    from fotoarchive.search import SearchIndex
    portrait=Image.new('RGB',(112,112),'gray')
    ids=[]
    for i,score in enumerate([1.,.4,.34,.36,.38,.42,.3,.28]):
        v=np.zeros(128,np.float32)
        v[0],v[1+i]=score,(1-score**2)**.5
        aid=(i+1 if i<6 else i+2)
        record=dict(box=[.15,.22,.59,.78],landmarks=[[.2,.2]]*5,confidence=.97,vector=v,portrait=portrait)
        catalog.complete_faces(dict(asset_id=aid,file_version=1),[record])
        ids.append(catalog.faces_for(aid)[0]['id'])
    index = SearchIndex(catalog)
    index.write_auxiliary(*index.auxiliary_rows([catalog.get(i) for i in range(1,11)]))
    if portable:
        pytest.importorskip('Stemmer')
        from webapp.snapshot import export_snapshot
        index.flush_all()
        export_snapshot(catalog,catalog.cfg.data_dir/'portable')
        monkeypatch.setenv('FOTOARCHIVE_SEARCH','portable')
    files=Files(catalog.cfg)
    assert files.get('details',1,1)['faces']==[{'id':ids[0],'box':[.15,.22,.59,.78]}]
    assert files.portrait(ids[1]).is_file()
    with closing(Library(catalog.cfg)) as app:
        suggestions=app.suggestions(dict(examples=ids[:1],excluded=[ids[1]],folder='2003'))
        assert {f['inside_filter'] for f in suggestions['items']}=={False,True}
        assert all('thumbnail' not in f and 'vector' not in f and f['id'] not in ids[:2] for f in suggestions['items'])
        query=dict(examples=[ids[0],ids[2]],rejected=[ids[1]])
        hits=app.page(query)['items']
        assert {a['id'] for a in hits}=={1,3,5,6}
        assert [a['id'] for a in hits]==[3,1,6,5]
        assert app.page(dict(**query,sort='relevance',limit=1))['items'][0]['id'] in (1,3)
        assert [app.page(dict(**query,sort='newest',offset=i,limit=1))['items'][0]['id'] for i in range(4)]==[3,1,6,5]
        assert not catalog.db.execute('SELECT * FROM people').fetchone()
        saved=save_person(catalog.cfg,dict(name='Ирина',**query))
        assert person(catalog,saved['id'])==saved
        assert [a['id'] for a in app.page(dict(people=[saved['id']]))['items']]==[a['id'] for a in hits]
        change=dict(**query,id=saved['id'],previous=saved,name='Ира')
        assert save_person(catalog.cfg,change)['name']=='Ира'
        with pytest.raises(PersonChanged):
            save_person(catalog.cfg,change)
        for bad in [dict(examples=['unknown']),dict(examples=ids[:1],q='text'),dict(examples=ids*18)]:
            with pytest.raises(ValueError):
                app.page(bad)
    if portable:
        # A static snapshot must refuse a changed media library.
        catalog.set_state('browse_revision',catalog.state('browse_revision')+1)
        with pytest.raises(ValueError,match='different catalogue'):
            files.portrait(ids[0])
        return
    with catalog.db:
        catalog.db.execute('UPDATE assets SET present=0 WHERE id=1')
    with pytest.raises(FileNotFoundError):
        files.portrait(ids[0])


def test_web_portable_snapshot_search_and_saved_views(catalog,monkeypatch):
    pytest.importorskip('Stemmer')
    import numpy as np
    from fotoarchive.search import SearchIndex
    from fotoarchive.catalog import Filters
    from webapp.snapshot import export_snapshot
    directory = catalog.cfg.data_dir/'portable'
    with closing(SearchIndex(catalog)) as index:
        for i in (1,2,3,9):
            job = dict(asset_id=i,file_version=1)
            catalog.db.execute("INSERT INTO units(id,asset_id,kind) VALUES(?,?,'photo')",(f'{i}:photo',i))
            catalog.complete_embedding(job,np.eye(1,768,i,dtype=np.float32)[0])
            catalog.complete_caption(job,dict(description='две собаки' if i==3 else 'горы'))
        with pytest.raises(ValueError,match='pending'):
            export_snapshot(catalog,directory)
        index.flush_all()
        assert {a for a,_,_ in index.chronological(catalog.vector(1),'',Filters())} == {1,2,3,9}
        assert [a for a,_,_ in index.chronological(catalog.vector(1),'',Filters(folder='2004'))] == [9]
        export_snapshot(catalog,directory)
    monkeypatch.setenv('FOTOARCHIVE_SEARCH','portable')
    with closing(Library(catalog.cfg)) as app:
        assert app.page({})['files']==10 and app.views.cache.saved_signature
        assert app.page(dict(folder='2003'))['files']==8
        assert app.page(dict(media_kind='video'))['files']==1
        assert app.navigation()['media']=={'video':1,'photo':9}
        assert app.page(dict(similar=1))['items'][0]['id']!=1
        assert [a['id'] for a in app.page(dict(similar=1))['items']]==[9,3,2]
        assert [a['id'] for a in app.page(dict(similar=1,sort='oldest'))['items']]==[2,3,9]
        assert {a['id'] for a in app.page(dict(similar=1,sort='relevance'))['items']}=={9,3,2}
        index=app.search_index()
        vector=app.open().vector(2)
        assert index.candidates(vector,'',Filters())[0]['id']==2
        assert index.candidates(vector,'собака',Filters())[0]['id']==3
        assert [x['id'] for x in index.candidates(vector,'',Filters(folder='2004'))]==[9]
        assert index.candidates(vector,'',Filters(folder='none'))==[]
        cid=save_selection(catalog.cfg,dict(name='Альбом',items=[[2,1]]))['collection_id']
        assert app.page(dict(collection_id=cid))['files']==1
        assert [x['id'] for x in index.candidates(vector,'',Filters(collection_id=cid))]==[2]
        hidden = frozenset(['2003'])
        assert app.page(dict(collection_id=cid),hidden)['files']==0
        assert app.page(dict(collection_id=cid))['files']==1
        assert [x['id'] for x in app.page(dict(similar=1),hidden)['items']]==[9]
        assert index.candidates(vector,'собака',app.filtered({},hidden))[0]['id']==9
        assert [x['id'] for x in app.page(dict(similar=1))['items']]==[9,3,2]


def test_hidden_tree_keeps_stacks_and_reuses_catalogue_after_restart(catalog):
    from webapp.phone import PhoneInbox
    from webapp.visibility import folders
    box = PhoneInbox(catalog.cfg.data_dir/'phone-inbox')
    with closing(Library(catalog.cfg)) as app:
        app.inbox = box
        from webapp.download import members
        album = save_selection(catalog.cfg,dict(name='Подборка',items=[[1,1],[9,1]]))['collection_id']
        original = app.page({})
        listing = folders(box,app)
        assert listing['hidden']==[] and dict(listing['folders'])['2004']==2
        for path in ('2004/sub/web','2004','2004'):
            folders(box,app,dict(folder=path,hidden=True))
        assert app.page({})['files']==8 and app.page(dict(folder='2004'))['total']==0
        assert app.navigation()['folders']==[['2003',8]]
        assert app.navigation()['collections'][0]['total']==1
        assert members(catalog.cfg,album,'original',box)[1]==[(1,1)]
    with closing(Library(catalog.cfg)) as app:
        app.inbox = PhoneInbox(box.root)
        assert app.page({})['files']==8
        assert folders(box,app,dict(folder='2004',hidden=False))['hidden']==['2004/sub/web']
        restored = app.page(dict(folder='2004',include_phone=True))
        assert restored['files']==restored['items'][0]['stack_count']==1
        assert restored['items'][0]['folder']=='2004/sub'
        folders(box,app,dict(folder='2004/sub/web',hidden=False))
        assert app.page({})==original
        assert folders(box,app)==listing
        assert app.navigation()['collections'][0]['total']==2
        assert members(catalog.cfg,album,'original',box)[1]==[(1,1),(9,1)]


def test_collection_zip_streams_duplicate_names_video_and_failures(catalog):
    from PIL import Image
    from webapp import download
    root=catalog.cfg.root
    before=[]
    for aid,name in [(1,'А.png'),(2,'а.png'),(3,'А (2).png'),(7,'V.mp4')]:
        path=root/str(aid)/name
        path.parent.mkdir(parents=True)
        if aid==7:
            path.write_bytes(b'v'*(2*download.BLOCK+7))
        else:
            Image.new('RGB',(62,45),'red').save(path)
        before.append((path,path.read_bytes()))
        with catalog.db:
            catalog.db.execute('UPDATE assets SET path=?,extension=?,size=?,mtime_ns=? WHERE id=?',
             (str(path),path.suffix,path.stat().st_size,path.stat().st_mtime_ns,aid))
    cid=save_selection(catalog.cfg,dict(name='На даче',items=[[i,1] for i in [1,2,3,4,7]]))['collection_id']
    for mode in ('original','jpeg'):
        name,items=download.members(catalog.cfg,cid,mode)
        assert name=='На даче.zip'
        chunks=list(download.chunks(catalog.cfg,items,mode))
        assert len(chunks)>5
        with ZipFile(BytesIO(b''.join(chunks))) as archive:
            assert archive.testzip() is None
            assert len(set(n.casefold() for n in archive.namelist()))==5
            assert archive.read('V.mp4')==before[-1][1]
            assert str(root).encode() not in archive.read('Ошибки экспорта.txt')
            if mode=='jpeg':
                assert Image.open(BytesIO(archive.read('А.jpg'))).size==(62,45)
            else:
                assert archive.read('А.png')==before[0][1]
    assert all(p.read_bytes()==data for p,data in before)
    with pytest.raises(FileNotFoundError):
        download.members(catalog.cfg,'missing','original')


def test_windows_snapshot_paths_and_original_zip(catalog, tmp_path, monkeypatch):
    from webapp.download import chunks
    from webapp.library import mounted_path
    cfg=catalog.cfg
    root = r'F:\MyFoto'
    data = r'D:\FotoArchiveData'
    monkeypatch.setenv('FOTOARCHIVE_SOURCE_ROOT', root)
    monkeypatch.setenv('FOTOARCHIVE_SOURCE_DATA', data)
    path = cfg.root/'2003'/'Вечер дома.jpg'
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_bytes(b'original')
    thumb=cfg.data_dir/'thumbnails'/'0'/'1_1.webp'
    thumb.parent.mkdir(parents=True,exist_ok=True)
    thumb.write_bytes(b'preview')
    old=root+r'\2003\Вечер дома.jpg'
    with catalog.db:
        catalog.db.execute('UPDATE assets SET path=?,size=?,mtime_ns=?,thumbnail=? WHERE id=1',
            (old,path.stat().st_size,path.stat().st_mtime_ns,data+r'\thumbnails\0\1_1.webp'))
    files=Files(cfg)
    assert files.get('original',1,1)==path
    assert files.get('thumb',1,1)==thumb
    assert catalog.get(1)['path']==old
    with ZipFile(BytesIO(b''.join(chunks(cfg,[(1,1)],'original')))) as archive:
        assert archive.read(path.name)==b'original'
    for bad in (r'F:\MyFoto2\1.jpg',r'F:\MyFoto\..\1.jpg',r'..\1.jpg',r'F:\MyFoto\x:stream',
                r'\\server\folder\x.jpg',r'C:\x.jpg'):
        with pytest.raises(FileNotFoundError):
            mounted_path(bad,root,cfg.root)


def test_files_and_selection(catalog,tmp_path):
    cfg = catalog.cfg
    cfg.root.mkdir(exist_ok=True)
    file = cfg.root/'demo.jpg'
    file.write_bytes(b'original')
    thumbnail = cfg.data_dir/'thumbnails'/'demo.webp'
    thumbnail.parent.mkdir(exist_ok=True)
    thumbnail.write_bytes(b'thumb')
    with catalog.db:
        catalog.db.execute('UPDATE assets SET path=?,size=?,mtime_ns=?,thumbnail=? WHERE id=1',
            (str(file),file.stat().st_size,file.stat().st_mtime_ns,str(thumbnail)))
    data = Files(cfg)
    assert data.get('thumb',1,1)==thumbnail
    assert data.get('original',1,1)==file
    assert 'path' not in data.get('details',1,1)
    for args in [('video',1,1),('original',1,2),('thumb',1,2)]:
        with pytest.raises(FileNotFoundError):
            data.get(*args)
    result = save_selection(cfg,dict(name='Поездка',items=[[1,1],[1,1],[4,1]]))
    assert result['changed']==2
    with pytest.raises(ValueError):
        save_selection(cfg,dict(id=result['collection_id'],items=[[2,2]]))
    with closing(Library(cfg)) as lib:
        page = lib.page(dict(collection_id=result['collection_id'],stacks=False))
        assert {a['id'] for a in page['items']}=={1,4}
        assert all('path' not in a and 'thumbnail' not in a for a in page['items'])
        assert lib.page(dict(media_kind='video'))['total']==1
        assert lib.page(dict(unknown_date=True))['total']==2
        assert not lib.page(dict(folder="x' OR 1=1 --"))['items']
        with pytest.raises(ValueError):
            lib.page(dict(sort='unsafe'))
    file.write_bytes(b'updated')
    with pytest.raises(FileNotFoundError):
        data.get('original',1,1)
    external = tmp_path/'foreign.webp'
    external.write_bytes(b'external')
    with catalog.db:
        catalog.db.execute('UPDATE assets SET thumbnail=? WHERE id=1',(str(external),))
    with pytest.raises(FileNotFoundError):
        data.get('thumb',1,1)
    with catalog.db:
        catalog.db.execute("INSERT INTO trash VALUES(1,'token','old',0,'id','moving')")
    with pytest.raises(FileNotFoundError):
        data.get('details',1,1)


def test_archive_totals_count_live_once_include_both_sizes_and_ignore_trash(catalog):
    from webapp.imports import status
    from webapp.phone import PhoneInbox
    with catalog.db:
        catalog.db.execute("INSERT INTO live_parts VALUES(1,1,'test',0)")
        catalog.db.execute("INSERT INTO live_parts VALUES(7,1,'test',1)")
        catalog.db.execute("UPDATE assets SET size=5000000000 WHERE id=7")
        catalog.db.execute("UPDATE assets SET present=0 WHERE id=8")
        catalog.db.execute("INSERT INTO trash VALUES(9,'token','old',0,'id','moving')")
    with closing(Library(catalog.cfg)) as lib:
        result = status(PhoneInbox(catalog.cfg.data_dir/'inbox'),lib,archive=True)
        assert (result['photos'],result['videos'],result['original_files'])==(7,0,8)
        assert result['original_bytes']==5000000007


def test_expiry():
    s = Sessions(dict(user='user',password_hash='unused'),lambda:now)
    s.tokens['idle'] = (1,1)
    now = IDLE+1
    assert not s.valid('idle')
    s.tokens['max'] = (1,MAX_AGE-60)
    now = MAX_AGE+1
    assert not s.valid('max')


def test_https_auth_boundaries(catalog,tmp_path):
    folder = tmp_path/'keys'
    pw = secrets.token_urlsafe(24)
    configure(folder,'192.168.11.20/24','user',pw)
    cfg = json.loads((folder/'account.json').read_text())
    assert pw not in json.dumps(cfg) and PasswordHasher().verify(cfg['password_hash'],pw)
    path = catalog.cfg.root/'clip.mp4'
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b'video-example')
    path.with_suffix('.mp4.gz').write_bytes(b'wrong')
    with catalog.db:
        catalog.db.execute('UPDATE assets SET path=?,size=?,mtime_ns=? WHERE id=7',
            (str(path),path.stat().st_size,path.stat().st_mtime_ns))
    async def check():
        runner = web.AppRunner(create_app(cfg,catalog.cfg))
        await runner.setup()
        site = web.TCPSite(runner,'127.0.0.1',0,ssl_context=context(folder))
        await site.start()
        base = 'https://127.0.0.1:'+str(runner.addresses[0][1])
        host = '127.0.0.1:8743'
        origin = 'https://'+host
        tls = ssl.create_default_context(cafile=str(folder/'server.pem'))
        try:
            async with ClientSession(base,headers={'Host':host},cookie_jar=CookieJar(unsafe=True)) as c:
                async def post(url,data,source=origin):
                    return await c.post('/api/'+url,json=data,ssl=tls,
                        headers={'X-FotoArchive':'1','Origin':source})
                async def get(url,**headers):
                    return await c.get(url,ssl=tls,headers=headers)
                auth = dict(user='user',password=pw)
                home=await get('/')
                assert home.status==200
                markup=await home.text()
                assert 'id="theme"' not in markup and 'id="logout"' in markup
                assert 'id="layout"' in markup and 'id="zoom"' in markup
                assert (await get('/',Host='attacker.test')).status==403
                for route in ['api/me','api/navigation','api/status','api/folders','media/thumb/1/1','media/details/1/1',
                              'media/preview/1/1','media/original/1/1','media/video/7/1',
                              'media/hover/7/1','portrait/1','face-frame/1','map/tiles/0/0/0.mvt',
                              'download/'+'f'*32+'/original.zip']:
                    assert (await get('/'+route)).status==401
                assert (await post('login',auth,'https://attacker.test')).status==403
                assert (await post('counts',{})).status==401
                assert (await post('folders',{})).status==401
                assert (await post('save-person',{})).status==401
                assert (await post('suggestions',{})).status==401
                assert (await post('login',auth|dict(user='bogus'))).status==401
                r = await post('login',auth)
                assert r.status==200
                token = r.cookies[COOKIE]
                assert token['secure'] and token['httponly'] and token['samesite']=='Strict'
                assert (await post('page',{'limit':10000})).status==400
                assert (await post('save-person',{'name':'bad','examples':['missing']})).status==400
                assert (await get('/portrait/unknown')).status==404
                assert (await get('/map/maplibre-gl.js')).status==200
                assert (await get('/media/hover/7/1')).status==404
                assert (await post('page',{})).status==200
                nav = await (await get('/api/navigation')).json()
                assert nav['bounds']==['2003-05-01','2004-05-01']
                assert sum(n for _,n in nav['folders'])==10
                rule = dict(folder='2003',hidden=True)
                for bad in [dict(rule,hidden=1),dict(rule,folder='../'),dict(rule,archive='another')]:
                    assert (await post('folders',bad)).status==400
                assert (await post('folders',rule,'https://attacker.test')).status==403
                assert (await (await post('folders',rule)).json())=={'hidden':['2003']}
                assert (await (await post('page',{'include_phone':True,'hidden':[]})).json())['files']==2
                assert (await (await get('/api/navigation')).json())['bounds']==['2004-05-01','2004-05-01']
                assert (await (await get('/api/folders')).json())['hidden']==['2003']
                assert (await (await post('folders',dict(rule,hidden=False))).json())=={'hidden':[]}
                args = dict(folder='2004',date_from='2004-05-01',date_to='2004-05-01')
                matches = await (await post('counts',args)).json()
                assert matches['folders']==[['2004/sub',1],['2004/sub/web',1]]
                assert matches['media']=={'photo':2}
                p = await (await post('page',args)).json()
                assert p['files']==2 and p['total']==1 and p['items'][0]['stack_count']==2
                videos = await (await post('counts',dict(folder='2004',media_kind='video'))).json()
                assert videos['folders']==[['2003',1]] and videos['dates']==[]
                assert (await post('counts',dict(date_from='2020-12-01',date_to='2020-01-01'))).status==400
                assert (await post('collect',{'name':'one','items':[[1,1]]})).status==200
                selected=await (await post('collect',{'name':'clip','items':[[7,1]]})).json()
                zipfile=await get('/download/'+selected['collection_id']+'/original.zip')
                assert zipfile.status==200 and zipfile.content_type=='application/zip'
                assert ZipFile(BytesIO(await zipfile.read())).read('clip.mp4')==b'video-example'
                r = await get('/media/video/7/1',Range='bytes=1-3')
                assert r.status==206 and await r.read()==b'ide'
                assert 'no-store' in r.headers['Cache-Control']
                assert (await get('/media/original/7/2')).status==404
                assert (await get('/media/video/7/1',Range='bytes=999-')).status==416
                import av
                avi = path.with_suffix('.AVI')
                with av.open(str(avi),'w') as stream:
                    track = stream.add_stream('mpeg4',rate=25)
                    track.width,track.height,track.pix_fmt = 96,64,'yuv420p'
                    track.codec_context.codec_tag='XVID'
                    audio = stream.add_stream('libmp3lame',rate=48000)
                    audio.layout = 'stereo'
                    for n in range(310):
                        frame = av.VideoFrame(96,64,'yuv420p')
                        for plane in frame.planes:
                            plane.update(bytes([n%255])*plane.buffer_size)
                        stream.mux(track.encode(frame))
                        samples = av.AudioFrame(format='s16',layout='stereo',samples=1920)
                        samples.sample_rate=48000
                        samples.planes[0].update(bytes(samples.planes[0].buffer_size))
                        stream.mux(audio.encode(samples))
                    stream.mux(track.encode())
                    stream.mux(audio.encode())
                original = avi.read_bytes()
                with catalog.db:
                    catalog.db.execute("UPDATE assets SET path=?,extension='.avi',size=?,mtime_ns=?,version=2 WHERE id=7",
                        (str(avi),len(original),avi.stat().st_mtime_ns))
                url = '/media/video/7/2'
                cold = await get(url,Range='bytes=0-1',Prefer='respond-async')
                assert cold.status==202 and cold.headers['Retry-After']=='2'
                playback = await get(url)
                assert playback.content_type=='video/mp4'
                data = await playback.read()
                assert 0<data.index(b'moov')<data.index(b'mdat')
                with av.open(BytesIO(data)) as decoded:
                    assert [s.name for s in decoded.streams]==['h264','aac']
                    assert len(list(decoded.decode(video=0)))==310
                with av.open(BytesIO(data)) as decoded:
                    assert sum(frame.samples for frame in decoded.decode(audio=0))>=590000
                part = await get(url,Range='bytes=201-301',Prefer='respond-async')
                assert part.status==206 and (await part.read())==data[201:302]
                assert await (await get('/media/original/7/2')).read()==original==avi.read_bytes()
                assert (await get('/media/video/7/1')).status==404
                assert (await post('logout',{})).status==200
                assert (await get('/api/me',Cookie=COOKIE+'='+token.value)).status==401
                for _ in range(5):
                    assert (await post('login',auth|dict(password='bad'))).status==401
                assert (await post('login',auth)).status==429
        finally:
            await runner.cleanup()
    asyncio.run(check())
