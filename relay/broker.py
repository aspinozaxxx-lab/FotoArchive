"""Rendezvous for FotoArchive. No DNS lookup, outbound dialing or HTTP forwarding.

The phone starts a second, end-to-end TLS session after CONNECT. This service
has neither the home TLS private key nor the additional per-account proof.
"""
import asyncio
import base64
from collections import defaultdict, deque
import hashlib
import hmac
import json
from pathlib import Path
import re
import ssl
import sys

if __package__:
    from webapp.relay_io import pipe
else:  # standalone two-file deployment
    from relay_io import pipe


def digest(value):
    return hashlib.sha256(value.encode('ascii')).hexdigest()


class Broker:
    def __init__(self, routes):
        self.routes = routes
        if not routes or any(not re.fullmatch('[a-f0-9]{32}', name) or
                not all(re.fullmatch('[a-f0-9]{64}', pair[key]) for key in ('home', 'client')) or
                pair['home'] == pair['client'] for name, pair in routes.items()):
            raise ValueError('invalid route configuration')
        self.waiting = {name: deque() for name in routes}
        self.in_use = defaultdict(int)
        self.total = 0

    def valid(self, route, kind, secret):
        expected = self.routes.get(route, {}).get(kind)
        return bool(expected and re.fullmatch('[a-f0-9]{64}', secret) and
                    hmac.compare_digest(expected, digest(secret)))

    async def accept(self, reader, writer):
        self.total += 1
        try:
            if self.total > 256:
                return
            async with asyncio.timeout(10):
                header = await reader.readuntil(b'\r\n\r\n')
                if header.startswith(b'FOTO/1 '):
                    _, route, secret = header[:-4].decode('ascii').split(' ')
                    if not self.valid(route, 'home', secret):
                        return
                    mode = 'home'
                else:
                    route = await self.client_header(reader, writer, header)
                    if route is None:
                        return
                    mode = 'client'
            if mode == 'home':
                await self.reserve(route, reader, writer)
            else:
                await self.connect(route, reader, writer)
        except (OSError, EOFError, ValueError, asyncio.LimitOverrunError):
            pass
        finally:
            self.total -= 1
            writer.close()

    async def client_header(self, reader, writer, header):
        for attempt in range(2):
            lines = header[:-4].split(b'\r\n')
            # Never use the supplied destination. An authenticated route can
            # only be paired to its own reverse connection.
            if not re.fullmatch(rb'CONNECT [a-zA-Z0-9.-]{1,253}:[0-9]{1,5} HTTP/1\.[01]', lines[0]):
                writer.write(b'HTTP/1.1 404 Not Found\r\nConnection: close\r\nContent-Length: 0\r\n\r\n')
                return
            keys = [line.split(b':', 1)[1].strip() for line in lines[1:]
                    if line.lower().startswith(b'proxy-authorization:')]
            if len(keys) == 1 and keys[0][:6].lower() == b'basic ':
                decoded = base64.b64decode(keys[0][6:], validate=True).decode('ascii')
                route, _, secret = decoded.partition(':')
                if self.valid(route, 'client', secret):
                    return route
            if keys or attempt:
                writer.write(b'HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n')
                return
            writer.write(b'HTTP/1.1 407 Proxy Authentication Required\r\n'
                         b'Proxy-Authenticate: Basic realm="FotoArchive"\r\nContent-Length: 0\r\n\r\n')
            await writer.drain()
            header = await reader.readuntil(b'\r\n\r\n')

    async def reserve(self, route, reader, writer):
        queue = self.waiting[route]
        if len(queue) >= 12 or self.in_use[route] >= 24:
            return
        slot = asyncio.get_running_loop().create_future()
        queue.append(slot)
        try:
            writer.write(b'READY\n')
            await writer.drain()
            while not slot.done():
                eof = asyncio.create_task(reader.read(1))
                try:
                    done, _ = await asyncio.wait([slot, eof], timeout=20,
                                                 return_when=asyncio.FIRST_COMPLETED)
                finally:
                    eof.cancel()
                    await asyncio.gather(eof, return_exceptions=True)
                if eof in done:
                    return
                if not done:
                    async with asyncio.timeout(10):
                        writer.write(b'PING\n')
                        await writer.drain()
                        if await reader.readline() != b'PONG\n':
                            return
            client, peer, finished = slot.result()
            if finished.is_set():
                return
            async with asyncio.timeout(8):
                writer.write(b'GO\n')
                await writer.drain()
                if await reader.readline() != b'OK\n':
                    return
                peer.write(b'HTTP/1.1 200 Connection Established\r\n\r\n')
                await peer.drain()
            async with asyncio.timeout(3600):
                await pipe((reader, writer), (client, peer))
        finally:
            if slot in queue:
                queue.remove(slot)
            if slot.done() and not slot.cancelled():
                slot.result()[2].set()

    async def connect(self, route, reader, writer):
        queue = self.waiting[route]
        if not queue or self.in_use[route] >= 16:
            writer.write(b'HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\nContent-Length: 0\r\n\r\n')
            return
        finished = asyncio.Event()
        self.in_use[route] += 1
        try:
            queue.popleft().set_result((reader, writer, finished))
            await finished.wait()
        finally:
            finished.set()
            self.in_use[route] -= 1


async def serve(folder):
    cfg = json.loads((folder/'routes.json').read_text())
    broker = Broker(cfg['routes'])
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.set_alpn_protocols(['http/1.1'])
    tls.load_cert_chain(folder/'server.pem', folder/'key.pem')
    service = await asyncio.start_server(broker.accept, '0.0.0.0', cfg['port'], ssl=tls,
                                         ssl_handshake_timeout=8, limit=8192, backlog=64)
    async with service:
        await service.serve_forever()


if __name__ == '__main__':
    asyncio.run(serve(Path(sys.argv[1])))
