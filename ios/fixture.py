"""Loopback-only HTTPS fixture for simulator integration tests. No user library."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import secrets
import signal
import tempfile

from aiohttp import web
import av
from PIL import Image, ImageDraw

from fotoarchive.config import Settings
from fotoarchive.catalog import Catalog
from webapp import server, phone
from webapp.setup import configure


def populate(cfg):
    cfg.root.mkdir()
    cfg.initialize()
    catalog = Catalog(cfg)
    try:
        with catalog.db:
            for n in range(1, 150):
                source = cfg.root / ('Фото-%03d.jpg' % n)
                thumb = cfg.data_dir / 'thumbnails' / source.name
                image = Image.new('RGB', (480, 360), (40+n*31%130, 55+n*49%140, 80+n*13%150))
                draw = ImageDraw.Draw(image)
                draw.ellipse((230, 28, 330, 128), fill=(252, 221, 130))
                draw.polygon([(0, 170), (70, 90), (330, 360), (0, 360)], fill=(30, 66, 77))
                draw.polygon([(80, 360), (400, 140), (480, 200), (480, 360)], fill=(12, 38, 45))
                movie = n == 1
                if movie:
                    source = source.with_suffix('.mov')
                    with av.open(str(source), mode='w') as stream:
                        track = stream.add_stream('libx264', rate=12)
                        track.width, track.height, track.pix_fmt = 480, 360, 'yuv420p'
                        for k in range(36):
                            frame = image.copy()
                            ImageDraw.Draw(frame).ellipse((k*10, 170, k*10+80, 250), fill='white')
                            for packet in track.encode(av.VideoFrame.from_image(frame)):
                                stream.mux(packet)
                        for packet in track.encode():
                            stream.mux(packet)
                else:
                    image.save(source)
                image.thumbnail((220, 220))
                image.save(thumb)
                st = source.stat()
                catalog.db.execute('''INSERT INTO assets
                    (id,source_id,relative_path,path_key,path,folder,filename,extension,size,mtime_ns,
                    metadata_ready,width,height,pixels,captured_at,camera,media_kind,updated_at,thumbnail)
                    VALUES(?,?,?,?,?,?,?,?,?,?,1,480,360,172800,?,?,?,0,?)''',
                    (n, catalog.source_id, source.name, str(n), str(source), '2003/Июль',
                     source.name, source.suffix, st.st_size, st.st_mtime_ns,
                     f'2003-07-{1+n%28:02d}T12:{n%60:02d}:00', 'Test', 'video' if movie else 'photo', str(thumb)))
                catalog.db.execute('UPDATE assets SET content_hash=? WHERE id=?',
                                   (hashlib.sha256(source.read_bytes()).hexdigest(), n))
    finally:
        catalog.close()


async def run(root, ready):
    cfg = Settings(data_dir=root / 'data', root=root / 'originals')
    populate(cfg)
    phone.RESERVE = 0  # disposable scratch on a CI worker
    keys = root / 'cert'
    secret = secrets.token_urlsafe(24)
    configure(keys, '192.168.11.20/24', 'test', secret)
    account = json.loads((keys / 'account.json').read_text())
    server.Library.warm_search = lambda self: None  # no models or photo data on the runner
    app = server.create_app(account, cfg)
    async def status(request, response):
        if not request.path.startswith('/media/thumb'):
            print(request.method, request.path.split('/')[1:3], response.status, flush=True)
    app.on_response_prepare.append(status)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, '127.0.0.1', server.PORT, ssl_context=server.context(keys)).start()
        pin = hashlib.sha256((keys / 'FotoArchive.cer').read_bytes()).hexdigest()
        disposable = os.getenv('GITHUB_ACTIONS') == 'true' and os.getenv('RUNNER_ENVIRONMENT') == 'github-hosted'
        ready.write_text(json.dumps(dict(pin=pin, password=secret, disposable=disposable)))
        stop = asyncio.Event()
        if hasattr(signal, 'SIGTERM'):
            try:
                asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
            except NotImplementedError:
                pass
        await stop.wait()
    finally:
        await runner.cleanup()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('ready', type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        asyncio.run(run(Path(folder), args.ready))
