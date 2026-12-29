"""Mac/Linux/Windows smoke test. No Qt, GPU, physical phone, credentials or LAN."""
import asyncio
import hashlib
from io import BytesIO
import json
from pathlib import Path
import secrets
import ssl
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import webapp  # Also locates an existing optional web runtime on Windows.
from aiohttp import ClientSession, CookieJar, web
from PIL import Image
from ios.fixture import populate
from fotoarchive.config import Settings
from webapp import phone, server
from webapp.setup import configure


async def run(root):
    cfg = Settings(data_dir=root / "data", root=root / "originals")
    populate(cfg)
    keys = root / "keys"
    password = secrets.token_urlsafe(24)
    configure(keys, "192.168.11.20/24", "test", password)
    account = json.loads((keys / "account.json").read_text())
    server.Library.warm_search = lambda self: None
    phone.RESERVE = 0  # disposable local fixture only
    runner = web.AppRunner(server.create_app(account, cfg), access_log=None)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=server.context(keys))
        await site.start()
        host = "127.0.0.1:8743"
        base = "https://127.0.0.1:" + str(runner.addresses[0][1])
        tls = ssl.create_default_context(cafile=str(keys / "server.pem"))
        async with ClientSession(base, headers={"Host": host, "Origin": "https://" + host,
                                               "X-FotoArchive": "1"}, cookie_jar=CookieJar(unsafe=True)) as c:
            async def post(name, data):
                async with c.post("/api/" + name, ssl=tls, json=data) as reply:
                    reply.raise_for_status()
                    return await reply.json()

            async with c.get("/api/navigation", ssl=tls) as response:
                assert response.status == 401
            await post("login", {"user": "test", "password": password})
            async with c.get("/api/navigation", ssl=tls) as response:
                assert (await response.json())["media"] == {"photo": 148, "video": 1}
            page = await post("page", {"folder": "2003", "stacks": False, "limit": 160})
            assert page["files"] == 149
            items = page["items"]
            assert len(items) == 149
            dates = [i["captured_at"] for i in items]
            assert dates == sorted(dates, reverse=True)
            pic = next(i for i in items if i["media_kind"] == "photo")
            async with c.get(f"/media/tiny/{pic['id']}/{pic['version']}", ssl=tls) as r:
                assert max(Image.open(BytesIO(await r.read())).size) <= 88
            data = BytesIO()
            Image.new("RGB", (81, 113), "yellow").save(data, "JPEG")
            image = data.getvalue()
            spec = {"files": [{"role": "main", "filename": "test.jpg", "size": len(image),
                               "sha256": hashlib.sha256(image).hexdigest()}]}

            async def check(state):
                assert (await post("phone/check", {"items": [spec]}))["results"] == [state]

            await check("missing")
            uid = (await post("phone/begin", spec))["upload_id"]
            for start, chunk in [(0, image[:70]), (70, image[70:])]:
                async with c.put(f"/api/phone/chunk/{uid}/main?offset={start}", data=chunk, ssl=tls) as r:
                    r.raise_for_status()
                await check("missing")
            await post("phone/finish", dict(upload_id=uid))
            await check("inbox")
            assert (await post("phone/begin", spec))["complete"]
            async with c.get("/api/phone", ssl=tls) as r:
                assert (await r.json())["files"] == 1
            await post("logout", {})
            async with c.post("/api/phone/check", json={"items": [spec]}, ssl=tls) as r:
                assert r.status == 401
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    if not __debug__:
        sys.exit("Run tests without -O")
    with tempfile.TemporaryDirectory() as sandbox:
        asyncio.run(run(Path(sandbox)))
    print("OK: local HTTPS, authorization, 149-item catalogue, thumbnails, upload and reconciliation")
