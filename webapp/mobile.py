"""Outgoing-only connector. The mobile TLS listener exists only on loopback."""
import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import ssl

from aiohttp import web

from .relay_io import pipe

LOG = logging.getLogger(__name__)
HEADER = 'X-FotoArchive-Device'
READ = {'/api/me', '/api/navigation', '/api/status', '/api/phone', '/api/admin', '/api/folders'}
POST = {'/api/login', '/api/logout', '/api/password', '/api/page', '/api/counts', '/api/folders',
        '/api/person', '/api/save-person', '/api/suggestions', '/api/collect', '/api/trash',
        '/api/phone/check', '/api/phone/begin', '/api/phone/finish', '/api/admin'}


def allowed(method, path):
    if method in ('GET', 'HEAD'):
        return path in READ or path.startswith(('/media/', '/portrait/', '/face-frame/', '/download/'))
    if method == 'POST':
        return path in POST
    return method == 'PUT' and path.startswith('/api/phone/chunk/')


class Edge:
    def __init__(self, cfg):
        self.cfg = cfg
        self.host = str(ipaddress.IPv4Address(cfg['host']))
        self.port = int(cfg['port'])
        if not (1 <= self.port <= 65535 and re.fullmatch('[a-f0-9]{32}', cfg['route']) and
                all(re.fullmatch('[a-f0-9]{64}', cfg[k]) for k in ('home', 'client', 'device')) and
                len({cfg[k] for k in ('home','client','device')}) == 3):
            raise ValueError('invalid relay configuration')
        self.tls = ssl.create_default_context(cadata=cfg['certificate'])
        self.tls.minimum_version = ssl.TLSVersion.TLSv1_2
        der = ssl.PEM_cert_to_DER_cert(cfg['certificate'])
        self.pin = hashlib.sha256(der).hexdigest()
        self.local_port = None
        self.workers = set()
        self.active = set()

    def on_tunnel(self, request):
        address = request.transport.get_extra_info('sockname')
        if not address:
            raise web.HTTPForbidden()
        return address[1] == self.local_port

    def proof(self, user):
        # This key never goes to the broker. Scope the proof to one archive.
        return hmac.digest(bytes.fromhex(self.cfg['device']),
                           ('mobile/1/' + user.archive_id).encode(), 'sha256').hex()

    def authorize(self, request, user):
        proof = request.headers.get(HEADER, '')
        if not user or not proof.isascii() or not hmac.compare_digest(self.proof(user), proof):
            raise web.HTTPForbidden()

    def pairing(self, user):
        return dict(host=self.host, port=self.port, pin=self.pin, route=self.cfg['route'],
                    client=self.cfg['client'], proof=self.proof(user))

    async def start(self, runner, tls, count=6):
        site = web.TCPSite(runner, '127.0.0.1', 0, ssl_context=tls)
        old = set(runner.addresses)
        await site.start()
        address, = set(runner.addresses) - old
        self.local_port = address[1]
        self.workers = {asyncio.create_task(self.worker()) for _ in range(count)}

    async def close(self):
        tasks = [*self.workers, *self.active]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.workers.clear()

    async def worker(self):
        delay = 1
        while True:
            remote = local = None
            try:
                async with asyncio.timeout(12):
                    reader, remote = await asyncio.open_connection(self.host, self.port, ssl=self.tls,
                                                                  server_hostname=self.host, limit=65536)
                    der = remote.get_extra_info('ssl_object').getpeercert(binary_form=True)
                    if hashlib.sha256(der).hexdigest() != self.pin:
                        raise ssl.SSLError('relay certificate')
                    remote.write('FOTO/1 {route} {home}\r\n\r\n'.format(**self.cfg).encode('ascii'))
                    await remote.drain()
                    if await reader.readline() != b'READY\n':
                        raise ConnectionError
                delay = 1
                while True:
                    async with asyncio.timeout(40):
                        command = await reader.readline()
                        if command == b'GO\n':
                            break
                        if command != b'PING\n':
                            raise ConnectionError
                        remote.write(b'PONG\n')
                        await remote.drain()
                if len(self.active) >= 16:
                    raise ConnectionError
                async with asyncio.timeout(6):
                    incoming, local = await asyncio.open_connection('127.0.0.1', self.local_port)
                    remote.write(b'OK\n')
                    await remote.drain()
                task = asyncio.create_task(pipe((reader, remote), (incoming, local)))
                self.active.add(task)
                task.add_done_callback(self.active.discard)
                remote = local = None
                continue
            except (OSError, EOFError, ValueError):
                if delay == 16:
                    LOG.warning('Mobile relay unavailable. Local access unaffected.')
            finally:
                for stream in (remote, local):
                    if stream is not None:
                        stream.close()
            await asyncio.sleep(delay + secrets.randbelow(1000)/1000)
            delay = min(delay * 2, 60)


def load(folder):
    path = folder / 'mobile-relay.json'
    if not path.exists():
        return None
    try:
        if path.is_symlink():
            raise ValueError
        return Edge(json.loads(path.read_text('utf8')))
    except (ValueError, KeyError, TypeError, OSError):
        LOG.error('Invalid mobile relay configuration. Only LAN access is available.')
        return None
