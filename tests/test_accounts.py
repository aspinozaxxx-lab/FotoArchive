"""Synthetic archives only. Exercise the real LAN protocol over private loopback TLS."""
import asyncio
from contextlib import asynccontextmanager, closing
from hashlib import sha256
from io import BytesIO
import json
import secrets
import sqlite3
import ssl

from aiohttp import ClientSession, CookieJar, web
from PIL import Image
import pytest

from fotoarchive.config import Settings
from fotoarchive.catalog import Catalog
from webapp import phone, server
from webapp.accounts import Accounts
from webapp.setup import configure


@pytest.fixture
def archives(tmp_path, monkeypatch):
    monkeypatch.delenv('FOTOARCHIVE_ARCHIVES', raising=False)
    monkeypatch.setattr(server.Library, 'warm_search', lambda self: None)
    monkeypatch.setattr(phone, 'RESERVE', 0)
    cfg = Settings(data_dir=tmp_path/'data', root=tmp_path/'photos')
    cfg.root.mkdir()
    Catalog(cfg).close()
    keys = tmp_path/'keys'
    pw = secrets.token_urlsafe(24)
    configure(keys, '192.168.11.20/24', 'owner', pw)
    account = json.loads((keys/'account.json').read_text())
    return cfg, keys, account, pw


class Browser:
    def __init__(self, base, tls):
        host = '127.0.0.1:8743'
        self.c = ClientSession(base, cookie_jar=CookieJar(unsafe=True),
                               headers={'Host':host, 'Origin':'https://'+host, 'X-FotoArchive':'1'})
        self.tls = tls

    async def call(self, path, data=None, status=200, scope=None):
        headers = {} if scope is None else {'X-FotoArchive-Session':scope}
        if isinstance(data, bytes):
            op = self.c.put(path, data=data, ssl=self.tls, headers=headers)
        elif data is None:
            op = self.c.get(path, ssl=self.tls, headers=headers)
        else:
            op = self.c.post(path, json=data, ssl=self.tls, headers=headers)
        async with op as reply:
            assert reply.status == status, (path, reply.status)
            if reply.content_type == 'application/json':
                return await reply.json()
            return await reply.read()

    async def login(self, name, password, status=200):
        return await self.call('/api/login', dict(user=name, password=password), status)

    async def add(self, password, name, folder, secret, status=201):
        return await self.call('/api/users', dict(user=name, current_password=password,
                                                  new_password=secret, folder=folder), status)

    async def change(self, previous, password, status=200):
        return await self.call('/api/password', dict(current_password=previous, new_password=password), status)


@asynccontextmanager
async def running(archives):
    cfg, keys, account, _ = archives
    runner = web.AppRunner(server.create_app(account, cfg), access_log=None)
    await runner.setup()
    try:
        site = web.TCPSite(runner, '127.0.0.1', 0, ssl_context=server.context(keys))
        await site.start()
        tls = ssl.create_default_context(cafile=str(keys/'server.pem'))
        base = 'https://127.0.0.1:' + str(runner.addresses[0][1])
        clients = [Browser(base, tls) for _ in range(3)]
        try:
            yield clients
        finally:
            for client in clients:
                await client.c.close()
    finally:
        await runner.cleanup()


def fixture(color):
    buf = BytesIO()
    Image.new('RGB',(90,60),color).save(buf,'JPEG')
    blob = buf.getvalue()
    return blob, dict(files=[dict(role='main', filename='В пути.jpg', size=len(blob),
                                  sha256=sha256(blob).hexdigest())])


async def send(client, spec, raw, start=0):
    record = await client.call('/api/phone/begin', spec)
    assert record['offsets']['main'] == start
    uid = record['upload_id']
    await client.call(f'/api/phone/chunk/{uid}/main?offset={start}', raw[start:])
    return (await client.call('/api/phone/finish', dict(upload_id=uid)))['id']


def test_isolated_originals_catalogue_resumption_and_stale_tabs(archives):
    cfg, _, _, pw = archives
    second, third = secrets.token_urlsafe(16), secrets.token_urlsafe(16)
    own, a = fixture('red')
    photo, b = fixture('green')
    b['directory'] = 'Карта/Лето'
    async def check():
        async with running(archives) as (owner, member, other):
            primary = await owner.login('owner', pw)
            await owner.add(pw, 'Второй', 'Second', second)
            await owner.add(pw, 'Третий', 'Third', third)
            me = await member.login('второй', second)
            assert me['user'] == 'Второй' and not me['owner']
            await other.login('Третий', third)
            await member.add(second, 'Someone', 'New', second, 403)
            await member.call('/api/admin',status=404)
            await member.call('/api/admin',dict(archive='owner',stage='all',enabled=False),404)
            await owner.call('/api/admin',dict(archive='Второй',stage='preview',enabled='true'),400)
            await owner.call('/api/admin',dict(archive='Второй',stage='unknown',enabled=True),400)
            await owner.call('/api/admin',dict(archive='Второй',stage='preview',enabled=False))
            await member.call('/api/page', {}, 401, primary['session'])
            for path in ('/media/details/1/1','/portrait/p','/face-frame/p','/download/'+'f'*32+'/original.zip'):
                await member.call(path, status=404)
            for path in ('person','save-person','suggestions'):
                await member.call('/api/'+path, {}, 404)
            await member.call('/api/collect', {}, 400)
            await member.call('/api/collect', dict(name='Чужие',items=[[1,1]]), 400)
            aid = await send(owner, a, own)
            page = await member.call('/api/page', {'include_phone':True})
            assert page['total'] == 0
            assert set(page['timing']) == {'server_ms','work_ms','queue_ms'}
            assert all(0 <= t <= page['timing']['server_ms'] for t in page['timing'].values())
            assert (await member.call('/api/navigation'))['folders'] == []
            await member.call(f'/media/original/{aid}/1', status=404)
            assert (await member.call('/api/phone/check', {'items':[a]}))['results'] == ['missing']
            uid = (await member.call('/api/phone/begin', b))['upload_id']
            await member.call(f'/api/phone/chunk/{uid}/main?offset=0', photo[:33])
            assert (await member.call('/api/status'))['original_bytes']==0
            await owner.call(f'/api/phone/chunk/{uid}/main?offset=33', photo[33:], 404)
            await other.call('/api/phone/finish', {'upload_id':uid}, 404)
            assert not (await other.call('/api/phone/begin', b))['offsets']['main']
        # A full process restart must preserve identities, partial files and credentials.
        async with running(archives) as (owner, member, other):
            await owner.login('owner', pw)
            me = await member.login('Второй', second)
            await other.login('Третий', third)
            bid = await send(member, b, photo, 33)
            assert aid == bid  # deliberately overlapping numeric ids in independent catalogues
            path = f'/media/original/{bid}/1'
            assert await owner.call(path) == own
            assert await member.call(path) == photo
            album = await member.call('/api/collect',dict(name='Поездка',items=[[bid,1]]))
            cid = album['collection_id']
            assert album['collections'][0]['total'] == 1
            assert (await member.call('/api/page', dict(collection_id=cid)))['files'] == 1
            assert not (await owner.call('/api/page', dict(include_phone=True,collection_id=cid)))['items']
            await owner.call('/api/collect',dict(id=cid,items=[[aid,1]]),404)
            await owner.call(f'/download/{cid}/original.zip',status=404)
            await member.call('/api/trash',dict(op='remove',items=[[bid,1]]))
            assert (await member.call('/api/page', {}))['files']==0
            assert (await member.call('/api/navigation'))['collections'][0]['total']==0
            assert (await owner.call('/api/trash',dict(op='list')))['total']==0
            assert (await member.call('/api/trash',dict(op='list')))['items'][0]['id']==bid
            await member.call('/api/trash',dict(op='restore',items=[[bid,1]]))
            assert (await member.call('/api/page', dict(collection_id=cid)))['files']==1
            info = await member.call('/api/status')
            assert (info['photos'],info['videos'],info['original_bytes'],info['original_files'])==(1,0,len(photo),1)
            report = await owner.call('/api/admin')
            sections = {a['name']:a for a in report['archives']}
            assert sections['owner']['original_bytes']==len(own)
            assert sections['Второй']['original_bytes']==len(photo)
            assert sections['Третий']['original_bytes']==0
            tasks = {s['id']:s for s in sections['Второй']['stages']}
            assert not any(t['enabled'] for t in tasks.values())
            assert tasks['preview']['pending']==tasks['embedding']['pending']==1
            assert tasks['video']['pending']==0 and 'filename' not in str(report)
            await member.call(f'/media/thumb/{bid}/1',status=503)
            await owner.call('/api/admin',dict(archive='Второй',stage='all',enabled=False))
            await owner.call('/api/admin',dict(archive='Второй',stage='preview',enabled=True))
            await member.call(f'/media/thumb/{bid}/1',status=503)
            await owner.call('/api/admin',dict(archive='Второй',stage='all',enabled=True))
            assert await member.call(f'/media/thumb/{bid}/1')
            await other.call(path, status=404)
            assert (await member.call('/api/phone'))['total'] == 0
            assert (await member.call('/api/phone/check',{'items':[a,b]}))['results']==['missing','inbox']
            assert (await owner.call('/api/phone/check',{'items':[a,b]}))['results']==['inbox','missing']
            assert (await member.call('/api/navigation'))['folders']==[['С диска/Карта/Лето',1]]
            assert (await member.call('/api/counts',{'folder':'С диска/Карта'}))['media']=={'photo':1}
            assert (await member.call('/api/page',{'q':'ПУТИ','folder':'С диска'}))['total']==1
            assert (await member.call('/api/page',{'media_kind':'video'}))['total']==0
            assert (await member.call('/api/phone/begin', b))['complete']
            assert (await owner.call('/api/page',{'include_phone':True}))['total']==1
            await send(other, b, photo)
            rule = dict(folder='С диска/Карта',hidden=True)
            assert (await member.call('/api/folders',rule))['hidden']==[rule['folder']]
            assert (await member.call('/api/navigation'))['folders']==[]
            assert (await member.call('/api/navigation'))['formats']==[]
            assert (await member.call('/api/page',{'q':'ПУТИ'}))['total']==0
            assert (await member.call('/api/counts',{}))['media']=={}
            assert (await member.call('/api/phone/check',{'items':[b]}))['results']==['inbox']
            assert (await member.call('/api/status'))['original_bytes']==len(photo)
            assert (await other.call('/api/folders'))['hidden']==[]
            assert (await other.call('/api/page',{'q':'ПУТИ'}))['total']==1
            assert (await member.call('/api/folders',dict(rule,hidden=False)))['hidden']==[]
            assert (await member.call('/api/page',{}))['items'][0]['id']==bid
            assert (await member.call(f'/media/thumb/{bid}/1'))
            await member.login('owner', pw)
            await member.call('/api/phone/begin',b,401,me['session'])
            await member.call(path+'?session='+me['session'],status=401)
            one, two = [cfg.data_dir/'archives'/name/'originals'/uid[:2]/uid/'main.jpg'
                        for name in ('Second','Third')]
            assert one.read_bytes() == two.read_bytes() == photo and not one.samefile(two)
            assert not (cfg.data_dir/'phone-inbox'/'originals'/uid[:2]/uid).exists()
    asyncio.run(check())
    # Distinct physical files even when item IDs and the uploaded content coincide.
    roots = [cfg.data_dir/'phone-inbox', cfg.data_dir/'archives'/'Second', cfg.data_dir/'archives'/'Third']
    files = [root/'imports.sqlite3' for root in roots]
    assert len({(f.stat().st_dev, f.stat().st_ino) for f in files}) == 3
    for path, spec in zip(files, (a, b, b)):
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
            assert db.execute("SELECT json_extract(spec,'$.parts.main.sha256') FROM imports").fetchall() == [
                (spec['files'][0]['sha256'],)]
    with closing(sqlite3.connect(cfg.data_dir/'web-accounts'/'users.sqlite3')) as db:
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [('users',)]


def test_new_databases_bound_before_first_login_and_never_adopted(archives):
    cfg, _, account, _ = archives
    accounts = Accounts(cfg, account)
    accounts.add('One', 'First', 'unused', True)
    accounts.add('Two', 'Second', 'unused', True)
    one, two = (accounts.users[key] for key in ('one', 'two'))
    first, second = (phone.PhoneInbox(accounts.folder(u), archive_id=u.archive_id) for u in (one, two))
    for inbox in (first, second):
        assert inbox.database.is_file()
        with closing(sqlite3.connect(inbox.database.as_uri()+'?mode=ro', uri=True)) as db:
            assert db.execute('SELECT archive_id FROM archive_identity').fetchall() == [(inbox.archive_id,)]
            assert not db.execute('SELECT * FROM imports').fetchall()
    assert first.page(0, 10)['total'] == 0
    backup = first.database.rename(first.root/'original.sqlite3')
    with pytest.raises(FileNotFoundError):
        first.page(0, 10)
    assert not first.database.exists()
    second.database.rename(first.database)
    for inbox in (first, phone.PhoneInbox(first.root, archive_id=one.archive_id),
                  phone.PhoneInbox(first.root)):
        with pytest.raises(FileNotFoundError):
            inbox.page(0, 10)
    first.database.rename(second.database)
    first.database.hardlink_to(backup)
    with pytest.raises(FileNotFoundError):
        first.page(0, 10)
    first.database.unlink()
    backup.rename(first.database)
    assert first.page(0, 10)['total'] == second.page(0, 10)['total'] == 0


def test_api_refuses_swapped_databases_without_changing_either(archives):
    cfg, _, _, pw = archives
    secret = secrets.token_urlsafe(16)
    paths = [cfg.data_dir/'archives'/name/'imports.sqlite3' for name in ('First','Second')]
    async def check():
        async with running(archives) as (owner, _, _):
            await owner.login('owner', pw)
            for name in ('First', 'Second'):
                await owner.add(pw, name, name, secret)
        first, second = paths
        temp = first.rename(first.parent/'saved.sqlite3')
        second.rename(first)
        temp.rename(second)
        before = [p.read_bytes() for p in paths]
        async with running(archives) as (_, member, other):
            for name, client in [('First', member), ('Second', other)]:
                await client.login(name, secret)
                await client.call('/api/page', {}, 404)
                await client.call('/api/phone/begin', fixture('red')[1], 404)
        assert [p.read_bytes() for p in paths] == before
    asyncio.run(check())


def test_accounts_password_change_privileges_and_persistence(archives):
    cfg, _, _, pw = archives
    short, new, admin = secrets.token_hex(3), secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    async def check():
        async with running(archives) as (owner, user, phone):
            await owner.login('owner',pw)
            await owner.add(pw,'Other','../photos',new,400)
            await owner.add(pw,'Other','Private',short)
            await owner.add(pw,'other','Other',new,409)
            await owner.add(pw,'Another','PRIVATE',new,409)
            assert (await user.login('Other',short))['needs_change']
            await user.call('/api/navigation',status=403)
            await user.call('/api/phone/begin',{},403)
            await phone.login('Other',short)
            await user.change(new,admin,403)
            await user.change(short,short,400)
            identity = await user.change(short,new)
            assert not identity['needs_change']
            await phone.call('/api/me',status=401)
            await user.call('/api/navigation')
            await owner.change(pw,admin)
            await user.call('/api/me')
        async with running(archives) as (owner, user, phone):
            await owner.login('owner',pw,401)
            await owner.login('owner',admin)
            await user.login('Other',short,401)
            await user.login('Other',new)
            assert (await user.call('/api/me'))['user']=='Other'
            storage = (cfg.data_dir/'web-accounts'/'users.sqlite3').read_bytes()
            assert new.encode() not in storage and admin.encode() not in storage
    asyncio.run(check())


def test_short_personal_password_survives_restart_and_can_be_changed_again(archives):
    _, _, _, pw = archives
    initial = secrets.token_hex(3)
    personal = secrets.choice('яфёж')
    replacement = secrets.token_hex(2)
    async def check():
        async with running(archives) as (owner, member, _):
            await owner.login('owner', pw)
            await owner.add(pw, 'Member', 'Member', initial)
            assert (await member.login('Member', initial))['needs_change']
            for value in ('', ' \t ', initial, 'a'*513, None):
                await member.change(initial, value, 400)
            await member.call('/api/navigation', status=403)
            assert not (await member.change(initial, personal))['needs_change']
            await member.call('/api/navigation')
        async with running(archives) as (_, member, phone):
            await member.login('Member', initial, 401)
            assert not (await member.login('Member', personal))['needs_change']
            await member.call('/api/navigation')
            assert not (await member.change(personal, replacement))['needs_change']
            assert not (await phone.login('Member', replacement))['needs_change']
            await phone.call('/api/navigation')
    asyncio.run(check())


def test_invalid_or_swapped_directories_never_become_another_library(archives):
    cfg, _, account, _ = archives
    db = Accounts(cfg,account)
    db.add('One','First','unused',False)
    db.add('Two','Second','unused',False)
    first, second = db.folder(db.users['one']), db.folder(db.users['two'])
    first.rename(first.parent/'displaced')
    second.rename(first)
    with pytest.raises(FileNotFoundError):
        db.folder(db.users['one'])
    with pytest.raises(FileExistsError):
        db.add('Third','displaced','unused',False)
    assert 'third' not in db.users
    for attempt in ('../sibling','/abs','A/../B','A\\B','C:/bad','A//B'):
        with pytest.raises(ValueError):
            phone.manifest(fixture('blue')[1] | dict(directory=attempt))
