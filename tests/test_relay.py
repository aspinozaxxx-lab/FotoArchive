"""Loopback-only integration with independent relay and home certificates."""
import asyncio
import base64
from contextlib import asynccontextmanager
import json
import secrets
import ssl

from aiohttp import web
import pytest

from relay.broker import Broker, digest
from test_accounts import archives, Browser
from webapp import mobile, server
from webapp.setup import configure


def new_route():
    return dict(route=secrets.token_hex(16), home=secrets.token_hex(32),
                client=secrets.token_hex(32), device=secrets.token_hex(32))


def auth(cfg):
    return base64.b64encode((cfg['route']+':'+cfg['client']).encode())


async def until(check):
    async with asyncio.timeout(5):
        while not check():
            await asyncio.sleep(.01)


@asynccontextmanager
async def network(archives):
    cfg, keys, account, pw = archives
    relay = keys.parent/'broker'
    configure(relay, '192.168.11.21/24', 'test', secrets.token_urlsafe(24))
    a, b = new_route(), new_route()
    broker = Broker({item['route']:{key:digest(item[key]) for key in ('home','client')} for item in (a, b)})
    listener = await asyncio.start_server(broker.accept, '127.0.0.1', 0,
                                          ssl=server.context(relay), limit=8192)
    outer = ssl.create_default_context(cafile=str(relay/'server.pem'))
    inner = ssl.create_default_context(cafile=str(keys/'server.pem'))
    port = listener.sockets[0].getsockname()[1]
    edge = mobile.Edge(dict(**a, host='127.0.0.1', port=port,
                            certificate=(relay/'server.pem').read_text()))
    runner = web.AppRunner(server.create_app(account, cfg, edge=edge), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, '127.0.0.1', 0, ssl_context=server.context(keys)).start()
    lan = Browser('https://127.0.0.1:'+str(runner.addresses[0][1]), inner)
    await edge.start(runner, server.context(keys), count=3)
    async def open_channel(secret=None, status=200, target='127.0.0.1:8743', tls=inner):
        reader, writer = await asyncio.open_connection('127.0.0.1', port, ssl=outer)
        try:
            connect = ('CONNECT '+target+' HTTP/1.1\r\n').encode()
            writer.write(connect+b'\r\n')
            assert (await reader.readuntil(b'\r\n\r\n')).startswith(b'HTTP/1.1 407')
            writer.write(connect+b'Proxy-Authorization: Basic '+auth(secret or a)+b'\r\n\r\n')
            line = await reader.readuntil(b'\r\n\r\n')
            assert line.startswith(('HTTP/1.1 '+str(status)+' ').encode())
            if status == 200:
                await writer.start_tls(tls, server_hostname='127.0.0.1')
                return reader, writer
        except BaseException:
            writer.close()
            raise
        writer.close()
    try:
        await until(lambda:len(broker.waiting[a['route']]) == 3)
        yield lan, edge, broker, open_channel, b, outer
    finally:
        await lan.c.close()
        await edge.close()
        await runner.cleanup()
        listener.close()
        await listener.wait_closed()


async def request(ch, method, path, *, data=None, token=None, cookie=None, expected=200):
    r, w = ch
    payload = b'' if data is None else json.dumps(data).encode()
    headers = {'Host':'127.0.0.1:8743', 'Origin':'https://127.0.0.1:8743',
               'X-FotoArchive':'1','Content-Type':'application/json','Content-Length':str(len(payload))}
    if token:
        headers[mobile.HEADER] = token
    if cookie:
        headers['Cookie'] = cookie
    block = [method+' '+path+' HTTP/1.1'] + [k+': '+v for k, v in headers.items()]
    w.write(('\r\n'.join(block)+'\r\n\r\n').encode()+payload)
    header = (await r.readuntil(b'\r\n\r\n')).decode()
    assert int(header.split()[1]) == expected
    info = dict(line.split(': ',1) for line in header.splitlines()[1:] if ': ' in line)
    content = await r.readexactly(int(info['Content-Length']))
    return info, content


def test_end_to_end_and_no_public_website_or_registration(archives):
    async def check():
        async with network(archives) as (lan, edge, broker, channel, other, outer):
            password = archives[-1]
            await lan.call('/api/mobile/pair', {}, 401)
            await lan.login('owner', password)
            pair = await lan.call('/api/mobile/pair', {})
            assert set(pair) == {'route','client','host','port','pin','proof'}
            assert pair['pin'] == edge.pin and pair['route'] == edge.cfg['route']
            proof = pair['proof']
            ch = await channel()
            try:
                for path in ('/', '/index.html', '/app.js', '/map/private'):
                    await request(ch, 'GET', path, expected=404)
                login = dict(user='owner',password=password)
                await request(ch, 'POST', '/api/login', data=login, expected=403)
                await request(ch, 'POST', '/api/login', data=login, token=secrets.token_hex(32), expected=403)
                info, _ = await request(ch, 'POST', '/api/login', data=login, token=proof)
                cookie = info['Set-Cookie'].split(';')[0]
                await request(ch, 'GET', '/api/me', cookie=cookie, expected=403)
                for path in ('/api/users','/api/mobile/pair'):
                    await request(ch,'POST',path,data={},token=proof,cookie=cookie,expected=404)
                _, page = await request(ch, 'POST', '/api/page', data={}, token=proof, cookie=cookie)
                assert json.loads(page)['total']==0
                member = secrets.token_urlsafe(20)
                await lan.add(password,'Other','Guest',member)
                await request(ch, 'POST', '/api/login', data=dict(user='Other',password=member),
                              token=proof, expected=403)
            finally:
                ch[1].close()
    asyncio.run(asyncio.wait_for(check(), 30))


def test_separate_routes_invalid_proxy_and_wrong_inner_certificate(archives):
    async def check():
        async with network(archives) as (_, edge, broker, channel, other, outer):
            await channel(other, status=503)
            await channel(edge.cfg | {'client':edge.cfg['home']}, status=403)
            await channel(edge.cfg | {'route':other['route']}, status=403)
            with pytest.raises(ssl.SSLCertVerificationError):
                await channel(tls=outer)
            # Even a different CONNECT destination only reaches the registered home API.
            ch = await channel(target='unused.invalid:1')
            await request(ch, 'GET', '/', expected=404)
            ch[1].close()
            await until(lambda:not broker.in_use[edge.cfg['route']])
            await until(lambda:len(broker.waiting[edge.cfg['route']])==3)
            await edge.close()
            await until(lambda:not broker.waiting[edge.cfg['route']])
            await channel(status=503)
    asyncio.run(asyncio.wait_for(check(), 30))
