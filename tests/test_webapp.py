"""Private catalogue tests. Install requirements-web.txt for the HTTPS suite."""
import asyncio
import json
import secrets
import ssl
from contextlib import closing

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
                assert (await get('/')).status==200
                assert (await get('/',Host='attacker.test')).status==403
                for route in ['api/me','api/navigation','api/status','media/thumb/1/1','media/details/1/1',
                              'media/preview/1/1','media/original/1/1','media/video/7/1']:
                    assert (await get('/'+route)).status==401
                assert (await post('login',auth,'https://attacker.test')).status==403
                assert (await post('counts',{})).status==401
                assert (await post('login',auth|dict(user='bogus'))).status==401
                r = await post('login',auth)
                assert r.status==200
                token = r.cookies[COOKIE]
                assert token['secure'] and token['httponly'] and token['samesite']=='Strict'
                assert (await post('page',{'limit':10000})).status==400
                assert (await post('page',{})).status==200
                nav = await (await get('/api/navigation')).json()
                assert nav['bounds']==['2003-05-01','2004-05-01']
                assert sum(n for _,n in nav['folders'])==10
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
                r = await get('/media/video/7/1',Range='bytes=1-3')
                assert r.status==206 and await r.read()==b'ide'
                assert 'no-store' in r.headers['Cache-Control']
                assert (await get('/media/original/7/2')).status==404
                assert (await get('/media/video/7/1',Range='bytes=999-')).status==416
                assert (await post('logout',{})).status==200
                assert (await get('/api/me',Cookie=COOKIE+'='+token.value)).status==401
                for _ in range(5):
                    assert (await post('login',auth|dict(password='bad'))).status==401
                assert (await post('login',auth)).status==429
        finally:
            await runner.cleanup()
    asyncio.run(check())
