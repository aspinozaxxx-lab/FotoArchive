"""HTTPS access to private FotoArchive libraries on the local network."""
import asyncio
import errno
from collections import defaultdict, deque, OrderedDict
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from ipaddress import ip_address, ip_network
import json
import logging
import os
from pathlib import Path
import secrets
import signal
import ssl
import sqlite3
import time
from urllib.parse import quote

from aiohttp import web
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError

from fotoarchive.config import Settings
from . import CONFIG, RUNTIME, visibility
from .library import Library, Files, save_selection, string
from . import download, people, phone, mobile, imports as incoming
from .accounts import Accounts, username
from .maps import Maps
from .movies import Movies
from . import processing, selections
from .disk import Scanner
from .reconcile import Reconciler

PORT = 8743
STATIC = Path(__file__).parent
COOKIE = '__Host-fotoarchive'
IDLE = 3600*8
MAX_AGE = 86400
LOG = logging.getLogger('fotoarchive.web')
HEADERS = {
    'Cache-Control':'private, no-store', 'X-Content-Type-Options':'nosniff',
    'Referrer-Policy':'no-referrer', 'X-Frame-Options':'DENY',
    'Cross-Origin-Resource-Policy':'same-origin',
    'Permissions-Policy':'camera=(), microphone=(), geolocation=()',
    'Content-Security-Policy':"default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; "
        "worker-src 'self' blob:; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
}


class Sessions:
    def __init__(self, account, clock=time.monotonic, *, accounts=None):
        self.accounts = accounts
        self.clock = clock
        self.tokens = OrderedDict()
        self.attempts = defaultdict(deque)
        self.hasher = PasswordHasher()
        self.checking = asyncio.Semaphore(2)
        self.changing = asyncio.Lock()

    def valid(self, key):
        session = self.tokens.get(key)
        if not session:
            return False
        now = self.clock()
        started, used = session[:2]
        if now-used >= IDLE or now-started >= MAX_AGE:
            del self.tokens[key]
            return False
        self.tokens[key] = (started, now, *session[2:])
        self.tokens.move_to_end(key)
        return True

    def authenticate(self, request):
        key = request.cookies.get(COOKIE)
        if not self.valid(key):
            raise web.HTTPUnauthorized()
        user, scope = self.tokens[key][2:]
        supplied = [request.headers.get('X-FotoArchive-Session'), request.query.get('session')]
        if any(value is not None and value != scope for value in supplied):
            raise web.HTTPUnauthorized()
        if user.temporary and request.path not in ('/api/me', '/api/logout', '/api/password'):
            raise web.HTTPForbidden()
        request['account'], request['scope'] = user, scope

    @staticmethod
    def profile(user, scope):
        return dict(user=user.name, owner=user.owner, session=scope, needs_change=bool(user.temporary))

    def issue(self, request, user):
        now = self.clock()
        token, scope = secrets.token_urlsafe(32), secrets.token_hex(16)
        self.tokens.pop(request.cookies.get(COOKIE), None)
        self.tokens[token] = (now, now, user, scope)
        while len(self.tokens) > 128:
            self.tokens.popitem(last=False)
        response = web.json_response(self.profile(user, scope))
        response.set_cookie(COOKIE, token, secure=True, httponly=True, samesite='Strict', path='/')
        return response

    async def verify(self, request, user, pw):
        if not isinstance(pw, str) or len(pw) > 512:
            return False
        now = self.clock()
        for key in list(self.attempts):
            bucket = self.attempts[key]
            while bucket and now-bucket[0] >= 300:
                bucket.popleft()
            if not bucket:
                del self.attempts[key]
        for key, limit in [(request.remote, 6), ('*', 30)]:
            if len(self.attempts[key]) >= limit:
                raise web.HTTPTooManyRequests(headers={'Retry-After':'300'})
        for key in (request.remote, '*'):
            self.attempts[key].append(now)
        # Also do a real Argon2 verification for unknown names.
        candidate = user or next(iter(self.accounts.users.values()))
        async with self.checking:
            try:
                ok = await asyncio.to_thread(self.hasher.verify, candidate.password_hash, pw)
            except (VerificationError, UnicodeError):
                ok = False
        if not ok or not user or self.accounts.users.get(user.name.casefold()) != user:
            return False
        for key in (request.remote, '*'):
            if now in self.attempts[key]:
                self.attempts[key].remove(now)
        return True

    async def login(self, request):
        data = await body(request)
        try:
            name = username(data.get('user'))
        except ValueError:
            raise web.HTTPUnauthorized()
        user = self.accounts.users.get(name.casefold())
        if edge := request.get('mobile'):
            edge.authorize(request, user)
        if not await self.verify(request, user, data.get('password')):
            raise web.HTTPUnauthorized()
        return self.issue(request, user)

    async def edit(self, request):
        user = request['account']
        create = request.path == '/api/users'
        if create and not user.owner:
            raise web.HTTPForbidden()
        data = await body(request)
        password = data.get('new_password')
        if not isinstance(password, str) or not password.strip() or len(password) > 512:
            raise web.HTTPBadRequest()
        if create and len(password) < 6:
            raise web.HTTPBadRequest()
        if not create and password == data.get('current_password'):
            raise web.HTTPBadRequest()
        async with self.changing:
            if not await self.verify(request, user, data.get('current_password')):
                raise web.HTTPForbidden()
            async with self.checking:
                phc = await asyncio.to_thread(self.hasher.hash, password)
            self.authenticate(request)
            if create:
                name = username(data.get('user'))
                try:
                    self.accounts.add(name, data.get('folder'), phc, len(password) < 12)
                except (FileExistsError, sqlite3.IntegrityError):
                    raise web.HTTPConflict()
                return web.json_response(dict(user=name), status=201)
            self.accounts.change(user, phc)
            for key, session in list(self.tokens.items()):
                if session[2].archive_id == user.archive_id:
                    del self.tokens[key]
            return self.issue(request, self.accounts.users[user.name.casefold()])

    async def logout(self, request):
        self.tokens.pop(request.cookies.get(COOKIE), None)
        response = web.json_response({'ok': True})
        response.set_cookie(COOKIE, '', secure=True, httponly=True, samesite='Strict', path='/', max_age=0)
        return response


async def body(request):
    try:
        data = json.loads(await request.read())
    except (ValueError,RecursionError):
        raise web.HTTPBadRequest()
    if not isinstance(data,dict):
        raise web.HTTPBadRequest()
    return data


class MediaResponse(web.FileResponse):
    def _make_response(self,request,accept_encoding):
        # aiohttp also looks for .gz/.br siblings. Serve only the catalogued file.
        return super()._make_response(request,'')


def tiny_image(source, asset_id, version):
    """Derive dense-grid tiles only from a validated, bounded thumbnail."""
    from io import BytesIO
    from PIL import Image
    path = source.get('thumb',asset_id,version)
    with Image.open(path) as image:
        image.thumbnail((88,88))
        target = BytesIO()
        image.convert('RGB').save(target,'JPEG',quality=78)
        return target.getvalue()


def create_app(account,cfg, *, edge=None):
    accounts = Accounts(cfg, account)
    sessions = Sessions(account, accounts=accounts)
    lan = ip_network(account['network'])
    additional = tuple(ip_network(value) for value in account.get('additional_networks', ()))
    if any(not net.is_private or net.prefixlen < 16 for net in additional):
        raise ValueError('Additional access must be limited to private subnets')
    hosts = {f'{host}:{PORT}' for host in ('localhost','127.0.0.1',account['host'])}
    public = {'/':'index.html','/app.js':'app.js','/studio.css':'studio.css','/iris.svg':'iris.svg'}
    public.update({'/people.js':'people.js','/places.js':'places.js'})
    public.update({'/account.js':'account.js','/import.js':'import.js','/digest.js':'digest.js',
                   '/sha256.js':'sha256.js'})
    reader = Library(cfg)
    ranked = Library(cfg)
    tree = Library(cfg)
    files = Files(cfg)
    movies = Movies(cfg)
    maps = Maps(cfg)
    cartography = ThreadPoolExecutor(5,thread_name_prefix='map')
    exports = ThreadPoolExecutor(1,thread_name_prefix='zip')
    transfers = asyncio.Semaphore(2)
    views = ThreadPoolExecutor(1,thread_name_prefix='browse')
    navigation = ThreadPoolExecutor(1,thread_name_prefix='navigation')
    search = ThreadPoolExecutor(1,thread_name_prefix='search')
    media = ThreadPoolExecutor(4,thread_name_prefix='files')
    images = ThreadPoolExecutor(2,thread_name_prefix='decode')
    stores = {}
    def store(user):
        if user.archive_id not in stores:
            if user.owner:
                box = phone.PhoneInbox(cfg.data_dir / 'phone-inbox')
                reader.inbox = ranked.inbox = tree.inbox = box
                files.inbox = box
            else:
                box = phone.PhoneInbox(accounts.folder(user), archive_id=user.archive_id,
                                       check_root=partial(accounts.folder, user))
            stores[user.archive_id] = (box, Reconciler(cfg if user.owner else None, box))
        return stores[user.archive_id]

    for user in accounts.users.values():
        try:
            store(user)
        except OSError:
            LOG.error('Account storage unavailable')
    audits = ThreadPoolExecutor(1,thread_name_prefix='reconcile')
    checking = asyncio.Semaphore(2)
    imports = ThreadPoolExecutor(1,thread_name_prefix='phone')
    previews = ThreadPoolExecutor(1,thread_name_prefix='phone-preview')
    panels = ThreadPoolExecutor(1,thread_name_prefix='admin')
    compute = ThreadPoolExecutor(1,thread_name_prefix='archive-gpu')
    controller = processing.Controller(cfg)
    scanner = Scanner(cfg)
    scans = ThreadPoolExecutor(2,thread_name_prefix='media-scan')
    scan_wakeup = asyncio.Event()
    compute_wakeup = asyncio.Event()
    preview_wakeup = asyncio.Event()
    uploads = asyncio.Semaphore(3)
    waiting = asyncio.Semaphore(80)

    @web.middleware
    async def gate(request,handler):
        if edge and edge.on_tunnel(request):
            if not mobile.allowed(request.method, request.path):
                raise web.HTTPNotFound()
            request['mobile'] = edge
        peer = ip_address(request.remote)
        allowed = peer.is_loopback or peer in lan or any(peer in net for net in additional)
        if not request.secure or not allowed or request.host.lower() not in hosts:
            raise web.HTTPForbidden()
        mime = {'POST':'application/json','PUT':'application/octet-stream'}.get(request.method)
        if mime and (request.headers.get('Origin')!='https://'+request.host
                or request.content_type!=mime or request.headers.get('X-FotoArchive')!='1'
                or request.headers.get('Content-Encoding','identity')!='identity'):
            raise web.HTTPForbidden()
        if waiting.locked():
            raise web.HTTPServiceUnavailable()
        try:
            if request.path not in public and request.path != '/api/login':
                sessions.authenticate(request)
                user = request['account']
                if request.get('mobile'):
                    edge.authorize(request, user)
                if request.path not in ('/api/me','/api/password','/api/logout','/api/users','/api/mobile/pair'):
                    if not user.owner:
                        if not (request.path in ('/api/navigation','/api/status','/api/counts','/api/page','/api/phone','/api/folders',
                                                '/api/collect','/api/trash')
                                or request.path.startswith(('/api/phone/','/media/','/map/','/download/'))):
                            raise web.HTTPNotFound()
                        accounts.folder(user)
                    request['inbox'], request['reconcile'] = store(user)
            async with waiting:
                return await handler(request)
        except web.HTTPException:
            raise
        except (FileNotFoundError,PermissionError):
            raise web.HTTPNotFound()
        except people.PersonChanged:
            raise web.HTTPConflict()
        except phone.InvalidResource as exc:
            return web.json_response(exc.problem.response(),status=exc.problem.status)
        except phone.TransferError as exc:
            return web.json_response(exc.response(),status=exc.status)
        except OSError as exc:
            if exc.errno in (errno.ENOSPC,errno.EDQUOT):
                raise web.HTTPInsufficientStorage()
            LOG.error('I/O failed (%s)',type(exc).__name__)
            raise web.HTTPServiceUnavailable()
        except (ValueError,OverflowError):
            raise web.HTTPBadRequest()
        except Exception as exc:
            LOG.error('Request failed (%s)',type(exc).__name__)
            raise web.HTTPServiceUnavailable()

    async def headers(request,response):
        response.headers.update(HEADERS)

    async def static(request):
        return web.FileResponse(STATIC/public[request.path])

    async def pair(request):
        if not edge or request.get('mobile'):
            raise web.HTTPNotFound()
        return web.json_response(edge.pairing(request['account']))

    def available():
        result = []
        for user in accounts.users.values():
            try:
                result.append((user,store(user)[0]))
            except OSError:
                result.append((user,None))
        return result

    gpu_probe = None

    async def admin(request):
        nonlocal gpu_probe
        if not request['account'].owner:
            raise web.HTTPNotFound()
        loop = asyncio.get_running_loop()
        # A slow or offline GPU must not stall either the dashboard or the
        # queue scheduler. Share one probe across concurrent admin clients.
        if gpu_probe is None or gpu_probe.done():
            gpu_probe = loop.run_in_executor(None,controller.health)
        if request.method=='POST':
            data = await body(request)
            name = string(data,'archive',100)
            target = accounts.users.get(name.casefold())
            if not target or target.name!=name:
                raise web.HTTPNotFound()
            await loop.run_in_executor(panels,processing.change,store(target)[0],
                                       data.get('stage'),data.get('enabled'))
            preview_wakeup.set()
            compute_wakeup.set()
            scan_wakeup.set()
        report = partial(controller.report,available(),probe=False)
        return web.json_response(await loop.run_in_executor(panels,report))

    async def api(request):
        action = request.match_info['name']
        loop = asyncio.get_running_loop()
        pool = views
        if action=='me':
            return web.json_response(sessions.profile(request['account'], request['scope']))
        owner = request['account'].owner
        inbox = request['inbox']
        if action=='page':
            started = time.perf_counter()
            timing = {}
            data = await body(request)
            # Earlier iPhone clients explicitly skip imported IDs when expanding a stack.
            if data.get('include_phone') is True and 'import_stacks' not in data:
                data['import_stacks'] = False
            if not owner:
                fn = partial(inbox.catalog_page, None, data)
            elif any(data.get(k) for k in ('q','similar','people','examples')):
                pool = search
                fn = partial(ranked.page,data,timing=timing)
            elif data.get('include_phone') is True:
                fn = partial(inbox.catalog_page,reader,data)
            else:
                fn = partial(reader.page, data)
        elif action=='folders':
            pool = navigation
            change = await body(request) if request.method=='POST' else None
            fn = partial(visibility.folders, inbox, tree if owner else None, change)
        elif action=='person':
            pool = navigation
            pid = string(await body(request),'id',64)
            fn = lambda: people.person(tree.open(),pid)
        elif action=='suggestions':
            pool = search
            fn = partial(ranked.suggestions,await body(request))
        elif action=='save-person':
            pool = navigation
            fn = partial(people.save_person,cfg,await body(request))
        elif action=='navigation':
            if owner and not warming:
                warming.append(loop.run_in_executor(search,ranked.prepare_search))
            pool = navigation
            fn = partial(incoming.navigation, inbox, tree if owner else None)
        elif action=='counts':
            pool = navigation
            fn = partial(incoming.navigation, inbox, tree if owner else None, await body(request))
        elif action=='status':
            pool = navigation
            fn = partial(incoming.status, inbox, tree if owner else None, archive=True)
        elif action=='collect':
            fn = partial(save_selection,cfg,await body(request),inbox)
        elif action=='trash':
            payload = await body(request)
            if payload.get('op')=='purge':
                pool = media
            fn = partial(selections.trash,cfg,inbox,payload)
        else:
            raise web.HTTPNotFound()
        if action=='page':
            queued = time.perf_counter()
            def timed():
                begin = time.perf_counter()
                timing['queue_ms'] = round((begin - queued)*1000,1)
                result = fn()
                timing['work_ms'] = round((time.perf_counter() - begin)*1000,1)
                return result
            result = await loop.run_in_executor(pool,timed)
            timing['server_ms'] = round((time.perf_counter() - started)*1000,1)
            header = ', '.join(f'{k[:-3]};dur={v}' for k,v in timing.items() if k.endswith('_ms'))
            return web.json_response(dict(result,timing=timing),headers={'Server-Timing':header})
        result = await loop.run_in_executor(pool,fn)
        return web.json_response(result)

    async def download_collection(request):
        if transfers.locked():
            raise web.HTTPTooManyRequests()
        loop = asyncio.get_running_loop()
        async with transfers:
            cid,mode = request.match_info['cid'],request.match_info['mode']
            title,assets = await loop.run_in_executor(exports,download.members,cfg,cid,mode,request['inbox'])
            response = web.StreamResponse(headers={'Content-Type':'application/zip',
                    'Content-Disposition':"attachment; filename*=UTF-8''"+quote(title)})
            await response.prepare(request)
            stream = download.chunks(cfg,assets,mode,request['inbox'])
            try:
                while part:=await loop.run_in_executor(exports,next,stream,None):
                    await response.write(part)
                await response.write_eof()
            except (ConnectionResetError,BrokenPipeError):
                pass
            finally:
                await loop.run_in_executor(exports,stream.close)
            return response

    async def map_resource(request):
        name = request.match_info['name']
        data,kind = await asyncio.get_running_loop().run_in_executor(cartography,maps.read,name)
        return web.Response(body=data,content_type=kind)

    async def portrait(request):
        if request.path.startswith('/face-frame/'):
            path = await asyncio.get_running_loop().run_in_executor(images,files.frame,request.match_info['face'])
            return MediaResponse(path,headers={'Content-Type':'image/jpeg'})
        path = await asyncio.get_running_loop().run_in_executor(media,files.portrait,request.match_info['face'])
        return MediaResponse(path,headers={'Content-Type':'image/webp'})

    async def phone_page(request):
        inbox = request['inbox']
        offset = int(request.query.get('offset','0'))
        limit = int(request.query.get('limit','72'))
        result = await asyncio.get_running_loop().run_in_executor(media,inbox.page,offset,limit)
        return web.json_response(result)

    async def upload_folder(request):
        from .folders import prepare
        if request.get('mobile'):
            raise web.HTTPNotFound()
        payload = await body(request)
        result = await asyncio.get_running_loop().run_in_executor(imports,prepare,request['inbox'],payload)
        return web.json_response(result)

    async def reconcile_phone(request):
        reconcile = request['reconcile']
        from threading import Event
        if checking.locked():
            raise web.HTTPTooManyRequests(headers={'Retry-After':'2'})
        async with checking:
            cancelled = Event()
            try:
                data = await body(request)
                result = await asyncio.get_running_loop().run_in_executor(audits,reconcile.check,data,cancelled.is_set)
                return web.json_response(result)
            finally:
                cancelled.set()

    async def transfer(request):
        inbox = request['inbox']
        if uploads.locked():
            raise web.HTTPTooManyRequests(headers={'Retry-After':'2'})
        async with uploads:
            if request.method=='PUT':
                length = request.content_length
                if length is None or length==0:
                    raise web.HTTPLengthRequired()
                if length>phone.CHUNK:
                    raise web.HTTPRequestEntityTooLarge(max_size=phone.CHUNK,actual_size=length)
                offset = int(request.query.get('offset','-1'))
                async with asyncio.timeout(90):
                    chunk = await request.content.readexactly(length)
                fn = partial(inbox.chunk,request.match_info['uid'],request.match_info['role'],offset,chunk)
            else:
                data = await body(request)
                fn = (partial(inbox.begin,data) if request.path.endswith('/begin') else
                      partial(inbox.finish,data.get('upload_id')))
            result = await asyncio.get_running_loop().run_in_executor(imports,fn)
            if request.path == '/api/phone/finish':
                preview_wakeup.set()
            return web.json_response(result)

    async def serve(request):
        inbox = request['inbox']
        args = request.match_info
        kind = args['kind']
        asset_id,version = int(args['id']),int(args['version'])
        if not request['account'].owner and asset_id < phone.BASE:
            raise web.HTTPNotFound()
        source = inbox if asset_id>=phone.BASE else files
        # A fresh phone thumbnail may still need a decoder. Keep file workers
        # available for paging, originals and the existing archive.
        decode = kind in ('preview','live','hover') or (source is inbox and kind == 'thumb')
        pool = images if decode else media
        if kind=='tiny':
            data = await asyncio.get_running_loop().run_in_executor(images,tiny_image,source,asset_id,version)
            return web.Response(body=data,content_type='image/jpeg')
        result = await asyncio.get_running_loop().run_in_executor(pool,source.get,kind,asset_id,version)
        if kind=='details':
            result = await asyncio.get_running_loop().run_in_executor(
                media,processing.describe,inbox,asset_id,version,result)
            return web.json_response(result)
        if kind=='video' and result.suffix.lower()=='.avi':
            result = await movies.playback(result,asset_id,version,
                                            request.headers.get('Prefer')=='respond-async',
                                            None if source is files else inbox.root/'movies')
            if result is None:
                return web.Response(status=202,headers={'Retry-After':'2'})
        # Read exactly the validated file, never a sibling with a precompressed suffix.
        if kind=='original':
            result,name = result if source is inbox else (result,result.name)
            extra = {'Content-Type':'application/octet-stream',
                     'Content-Disposition':"attachment; filename*=UTF-8''"+quote(name)}
        elif kind in ('video','live','hover'):
            extra = {'Content-Type':{'.mp4':'video/mp4','.m4v':'video/mp4','.mov':'video/mp4',
                     '.webm':'video/webm','.mkv':'video/x-matroska','.avi':'video/x-msvideo'}.get(
                     result.suffix.lower(),'application/octet-stream')}
        else:
            extra = {'Content-Type':{'.jpg':'image/jpeg','.webp':'image/webp','.png':'image/png'}[result.suffix.lower()]}
        return MediaResponse(result,headers=extra)

    warming = []

    async def scan_media():
        loop = asyncio.get_running_loop()
        while True:
            scan_wakeup.clear()
            jobs = [loop.run_in_executor(scans,scanner.scan,box,user.owner)
                    for user,box in available() if box and box.media]
            for result in await asyncio.gather(*jobs,return_exceptions=True):
                if isinstance(result,Exception):
                    LOG.warning('Folder scan deferred (%s)',type(result).__name__)
            if jobs:
                preview_wakeup.set()
                compute_wakeup.set()
            try:
                await asyncio.wait_for(scan_wakeup.wait(),timeout=120)
            except asyncio.TimeoutError:
                pass

    async def run_gpu():
        loop = asyncio.get_running_loop()
        while True:
            compute_wakeup.clear()
            try:
                job = await loop.run_in_executor(panels,partial(controller.next_job,available(),grouped=True))
                if job:
                    await loop.run_in_executor(compute,controller.run,*job)
                    continue
                await loop.run_in_executor(compute,controller.disconnect)
            except Exception as exc:
                LOG.warning('GPU worker postponed (%s)',type(exc).__name__)
            try:
                await asyncio.wait_for(compute_wakeup.wait(),timeout=20)
            except asyncio.TimeoutError:
                pass

    async def render_previews():
        loop = asyncio.get_running_loop()
        while True:
            preview_wakeup.clear()
            rendered = False
            for inbox, _ in list(stores.values()):
                try:
                    if await loop.run_in_executor(previews, inbox.render_next):
                        rendered = True
                        await asyncio.sleep(0.02)
                except Exception as exc:
                    LOG.warning('Preview worker error (%s)', type(exc).__name__)
            if rendered:
                continue
            try:
                await asyncio.wait_for(preview_wakeup.wait(), timeout=20)
            except asyncio.TimeoutError:
                pass

    async def lifecycle(app):
        loop = asyncio.get_running_loop()
        warm = loop.run_in_executor(views,reader.page,{})
        # A dedicated portable server can start the text model and read the
        # search index before anyone opens the library. Don't block HTTP startup.
        if (os.environ.get('FOTOARCHIVE_SEARCH') == 'portable'
                and (cfg.data_dir/'portable'/'manifest.json').is_file()):
            warming.append(loop.run_in_executor(search, ranked.prepare_search))
        worker = asyncio.create_task(render_previews())
        gpu = asyncio.create_task(run_gpu())
        folders = asyncio.create_task(scan_media())
        yield
        scanner.stopping = True
        folders.cancel()
        controller.stopping = True
        gpu.cancel()
        worker.cancel()
        await asyncio.gather(worker,gpu,folders,return_exceptions=True)
        await loop.run_in_executor(None,lambda:scans.shutdown(cancel_futures=True))
        await loop.run_in_executor(compute,controller.disconnect)
        await loop.run_in_executor(panels,controller.library.close)
        compute.shutdown(cancel_futures=True)
        panels.shutdown(cancel_futures=True)
        await asyncio.gather(warm,*warming,return_exceptions=True)
        if gpu_probe is not None:
            await asyncio.gather(gpu_probe,return_exceptions=True)
        await loop.run_in_executor(views,reader.close)
        await loop.run_in_executor(navigation,tree.close)
        await loop.run_in_executor(search,ranked.close)
        maps.close()
        movies.close()
        for _, reconcile in stores.values():
            await loop.run_in_executor(audits,reconcile.close)
        for pool in (views,media,images,search,navigation,cartography,exports,imports,audits,previews):
            pool.shutdown(cancel_futures=True)

    app = web.Application(client_max_size=65536,middlewares=[gate])
    app.on_response_prepare.append(headers)
    app.cleanup_ctx.append(lifecycle)
    for route in public:
        app.router.add_get(route,static)
    app.router.add_post('/api/login',sessions.login)
    app.router.add_post('/api/mobile/pair',pair)
    app.router.add_post('/api/password',sessions.edit)
    app.router.add_post('/api/users',sessions.edit)
    app.router.add_get('/api/admin',admin)
    app.router.add_post('/api/admin',admin)
    app.router.add_post('/api/logout',sessions.logout)
    app.router.add_get('/api/phone',phone_page)
    app.router.add_post('/api/phone/check',reconcile_phone)
    app.router.add_post('/api/phone/folder',upload_folder)
    app.router.add_post('/api/phone/begin',transfer)
    app.router.add_post('/api/phone/finish',transfer)
    app.router.add_put(r'/api/phone/chunk/{uid:[a-f0-9]{64}}/{role:main|motion}',transfer)
    app.router.add_get('/api/{name:me|status|navigation|folders}',api)
    app.router.add_post('/api/{name:page|collect|trash|counts|person|save-person|suggestions|folders}',api)
    app.router.add_get(r'/media/{kind:tiny|thumb|preview|details|original|video|live|hover}/{id:[0-9]{1,16}}/{version:[0-9]{1,12}}',serve)
    app.router.add_get(r'/portrait/{face:[A-Za-z0-9:_-]{1,128}}',portrait)
    app.router.add_get(r'/face-frame/{face:[A-Za-z0-9:_-]{1,128}}',portrait)
    app.router.add_get(r'/map/{name:.+}',map_resource)
    app.router.add_get(r'/download/{cid:[a-f0-9]{32}}/{mode:original|jpeg}.zip',download_collection)
    return app


def context(folder):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(folder/'server.pem',folder/'key.pem')
    return ctx


async def listen(account,cfg):
    """Wait for a local, access-controlled stop signal, never an HTTP command."""
    edge = mobile.load(CONFIG)
    app = create_app(account,cfg,edge=edge)
    runner = web.AppRunner(app,access_log=None,handler_cancellation=True,keepalive_timeout=20)
    await runner.setup()
    pid = RUNTIME/'server.pid'
    stop_file = RUNTIME/'stop'
    stop = asyncio.Event()
    if os.name == 'posix':
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM,stop.set)
    try:
        tls = context(CONFIG)
        bind = os.environ.get('FOTOARCHIVE_BIND')
        for host in ([bind] if bind else ('127.0.0.1',account['host'])):
            await web.TCPSite(runner,host,PORT,ssl_context=tls).start()
        if edge:
            await edge.start(runner, tls)
        stop_file.unlink(missing_ok=True)
        pid.write_text(str(os.getpid()),'ascii')
        while not stop_file.exists() and not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(),.8)
            except TimeoutError:
                pass
    finally:
        if edge:
            await edge.close()
        await runner.cleanup()
        if pid.exists() and pid.read_text('ascii')==str(os.getpid()):
            pid.unlink(missing_ok=True)
            stop_file.unlink(missing_ok=True)


def main():
    import socket
    from logging.handlers import RotatingFileHandler
    RUNTIME.mkdir(mode=0o700,parents=True,exist_ok=True)
    logging.basicConfig(level=logging.WARNING,handlers=[RotatingFileHandler(
        RUNTIME/'service.log',maxBytes=200000,backupCount=1,encoding='utf8')])
    logging.getLogger('aiohttp.server').disabled = True
    account = json.loads((CONFIG/'account.json').read_text('utf8'))
    cfg = Settings.load()
    # Windows can start the shortcut before Ethernet has acquired its lease.
    for attempt in range(90):
        try:
            with socket.socket() as check:
                check.bind((os.environ.get('FOTOARCHIVE_BIND') or account['host'],0))
            break
        except OSError:
            time.sleep(2)
    try:
        asyncio.run(listen(account,cfg))
    except Exception as exc:
        LOG.error('Startup failed (%s)',type(exc).__name__)
        raise


if __name__=='__main__':
    main()
