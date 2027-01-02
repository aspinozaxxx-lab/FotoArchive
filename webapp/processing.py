"""Per-archive processing queues. The Windows snapshot is always read-only."""
from collections import Counter, deque
from contextlib import closing
from functools import cached_property
import io
import json
import os
import socket
import sqlite3
import time
import zlib

from fotoarchive.config import VIDEO_SEGMENT_MS, VIDEO_VERSION
from fotoarchive.remote_protocol import digest, pack
from fotoarchive.remote_store import VERSIONS
from . import grid, import_stacks, imports, phone
from .library import Library, Files

MODELS = dict(VERSIONS, video=VIDEO_VERSION+':omni')
STAGES = ('preview','disk','embedding','faces','caption','location','video')
KEY = 'stage=? AND asset=? AND version=? AND model=? AND offset_ms=?'
# Do not switch large incompatible models on every item. Short turns keep
# other archives and enabled stages moving, including when one queue is huge.
TURN = dict(embedding=24, faces=24, caption=24, location=24, video=4)
LOCAL_RESULT = object()


def flags(db):
    return {'all': True, 'preview': True, 'disk': True} | {
        name: bool(value) for name, value in db.execute('SELECT stage,enabled FROM processing_flags')
    }


def enabled(db, stage):
    switches = flags(db)
    return switches['all'] and switches.get(stage, False)


def change(box, stage, value):
    if stage not in ('all', *STAGES) or type(value) is not bool:
        raise ValueError('invalid switch')
    with closing(box._open()) as db:
        db.execute('INSERT OR REPLACE INTO processing_flags VALUES(?,?)',(stage,int(value)))


class Gateway:
    """One SSH channel per active worker. The web container never has a key or token."""
    def __init__(self, path):
        self.socket = socket.socket(socket.AF_UNIX)
        try:
            self.socket.settimeout(45)
            self.socket.connect(str(path))
            self.stream = self.socket.makefile('rb')
        except Exception:
            self.socket.close()
            raise

    def request(self, op, data=b'', **fields):
        self.socket.sendall(json.dumps(dict(op=op, **fields)).encode()+b'\n')
        if data:
            self.socket.sendall(data)
        line = self.stream.readline(24*1024**2)
        if not line.endswith(b'\n'):
            raise ConnectionError
        reply = json.loads(line)
        if reply.get('state')=='unavailable':
            raise ConnectionError
        return reply

    def close(self):
        self.stream.close()
        self.socket.close()

    @cached_property
    def window(self):
        size = self.request('status').get('window', 1)
        return min(4, max(1, size)) if type(size) is int else 1


def original(cfg,box,job):
    _,aid,version,_,_ = job
    source = box if aid>=phone.BASE else Files(cfg)
    raw = source.get('original', aid, version)
    path = raw[0] if source is box else raw
    return source,path,path.stat()


def material(cfg, source, path, job):
    """No paths, names, credentials or EXIF in the outbound media."""
    stage, aid, version, _, offset = job
    point, more = '', None
    if stage=='video':
        from fotoarchive.video_content import decode_segment
        duration = source.get('details',aid,version).get('duration_ms') or 0
        if not duration:
            import av
            with av.open(str(path)) as clip:
                duration = (clip.duration or 0)//1000
        if duration<=offset:
            raise ValueError('duration')
        end = min(offset+VIDEO_SEGMENT_MS, duration)
        st = path.stat()
        segment = decode_segment(dict(path=path,size=st.st_size,mtime_ns=st.st_mtime_ns,
                                      video_start_ms=offset,video_end_ms=end))
        if end<duration:
            more = end
        payload = segment.encode()
    else:
        from PIL import Image
        output = io.BytesIO()
        if stage=='location':
            from fotoarchive.location import Places, extract_location
            with closing(Places(cfg)) as places:
                point = places.enrich(extract_location(path)).get('geo_text') or ''
            # The worker accepts a picture for every still-image job. The location
            # model only needs the place text, so never upload the actual photo.
            Image.new('RGB',(8,8)).save(output,format='PNG')
        else:
            from fotoarchive.media import open_rgb
            with open_rgb(path) as image:
                # All still-image models consume exactly the same bytes. Each
                # model scales to its own input size on the GPU host.
                image.thumbnail((2048,2048))
                image.info.clear()
                image.save(output,format='JPEG',quality=94)
        payload = output.getvalue()
    return pack(payload),point,more


def dispatch(cfg, user, box, job, client, stopping, slot=0):
    stage, aid, version, model, offset = job
    source,path,before = original(cfg,box,job)
    variant = 'segment-v1' if stage=='video' else 'still-2048-v1'
    key = (aid,version,variant,offset,before.st_size,before.st_mtime_ns)
    stored = None
    if stage!='location':
        with closing(box._open()) as db:
            stored = db.execute("""SELECT blob,more_ms FROM gpu_inputs
                WHERE asset=? AND version=? AND variant=? AND offset_ms=? AND size=? AND mtime_ns=?""",key).fetchone()
    data,location,cached = b'', '',False
    if stored:
        blob,more = stored
        cached = client.request('cache',blob=blob)['state']=='hit'
    if not stored or not cached:
        # A local digest survives reconnection, but only the GPU knows what it
        # evicted. Identical images with different asset ids also share a blob.
        try:
            data,location,more = material(cfg,source,path,job)
        except Exception:
            save(box,job,None,failed=True)
            return None
        after = path.stat()
        if (after.st_size,after.st_mtime_ns)!=key[-2:] or not os.path.samestat(before,after):
            raise FileNotFoundError
        if stage == 'location' and not location:
            # The worker returns this exact result when there is no text to embed.
            with closing(box._open()) as db:
                if stopping() or not enabled(db, stage):
                    return None
            save(box, job, dict(location=dict(geo_text=''), vector=None))
            return LOCAL_RESULT
        blob = digest(data)
        if stage!='location':
            with closing(box._open()) as db:
                db.execute('INSERT OR REPLACE INTO gpu_inputs VALUES(?,?,?,?,?,?,?,?)',(*key,blob,more))
        if not stored or stored[0]!=blob:
            if client.request('cache',blob=blob)['state']=='hit':
                data = b''
    with closing(box._open()) as db:
        if stopping() or not enabled(db,stage):
            return None
    reply = client.request('start',data,slot=slot,stage=stage,size=len(data),location=location,
                           scope=user.archive_id,version=model,blob=blob)
    if reply['state']!='submitted':
        # In particular, an eviction between HEAD and submit is retried
        # against a fresh cache lookup without acknowledging the job.
        raise ConnectionError
    return (more,len(data))


def save(box, job, value, more=None, failed=False):
    data = None if failed else zlib.compress(json.dumps(value,ensure_ascii=False,allow_nan=False).encode(),1)
    state = 'failed' if failed else 'done' if more is None else 'segment'
    with closing(box._open()) as db:
        db.execute('BEGIN IMMEDIATE')
        changed = db.execute('UPDATE analysis SET state=?,value=? WHERE '+KEY,(state,data,*job))
        if changed.rowcount:
            import_stacks.analyzed(db, job)
        if changed.rowcount and more is not None and not failed:
            db.execute('INSERT OR IGNORE INTO analysis(stage,asset,version,model,offset_ms) VALUES(?,?,?,?,?)',
                       (*job[:4],more))
        db.commit()


def describe(box, aid, version, details):
    if not box.database.is_file():
        return details
    with closing(box._open()) as db:
        for stage,model,data in db.execute("""SELECT stage,model,value FROM analysis
                WHERE stage IN ('caption','location') AND state='done' AND asset=? AND version=?""",(aid,version)):
            if model!=MODELS[stage]:
                continue
            value = json.loads(zlib.decompress(data))
            if stage=='caption' and isinstance(value,dict) and isinstance(value.get('description'),str):
                details['description'] = value['description']
            if stage=='location' and (place:=value['location'].get('geo_text')):
                details['geo_text'] = place
    return details


class Controller:
    def __init__(self,cfg):
        self.cfg = cfg
        self.library = Library(cfg)
        self.socket = cfg.data_dir/'web-accounts'/'gpu.sock'
        self.baseline = None
        self.active = None
        self.last = {}
        self.gpu = dict(state='checking')
        self.checked = -1e9
        self.connection = None
        self.order = 0
        self.stopping = False
        self.seeded = {}
        self.catalog_jobs = []

    def health(self):
        if time.monotonic()-self.checked>=4:
            try:
                with closing(Gateway(self.socket)) as client:
                    # A dashboard probe owns this socket. Leave the persistent
                    # model worker's longer timeouts unchanged.
                    if hasattr(client, 'socket'):
                        client.socket.settimeout(4)
                    info = client.request('status')
                    current = {k:info[k] for k in ('state','used','total','rate','cache_bytes','cache_limit') if k in info}
                    for key in ('util','cpu_util'):
                        value = info.get(key)
                        if type(value) is int and 0 <= value <= 100:
                            current[key] = value
                    self.gpu = current
            except Exception:
                self.gpu = dict(state='offline')
            self.checked = time.monotonic()
        return dict(self.gpu)

    def catalogue(self):
        # The portable snapshot is immutable for the lifetime of the service.
        # Old 'running' rows are unfinished work, never evidence of a live worker.
        if self.baseline is not None:
            return self.baseline
        cat = self.library.open()
        db = cat.db
        counts = Counter()
        counts['preview','done'] = db.execute(f"""SELECT count(*) FROM {grid.source(cat,'a')}
            WHERE present=1 AND metadata_ready=1 AND coalesce(thumbnail,'')<>''
            AND NOT EXISTS(SELECT 1 FROM trash WHERE asset_id=a.id)""").fetchone()[0]
        for stage,status,count in db.execute("""SELECT stage,status,count(*) FROM jobs INDEXED BY jobs_ready
                WHERE status IN ('done','error') GROUP BY status,stage"""):
            counts[stage,status] = count
        # Look up only version and kind for unfinished jobs. Reading full
        # metadata rows here can tie up the admin executor after each restart.
        assets = grid.source(cat,'a') if grid.indexed(cat) else 'assets a'
        rows = db.execute(f"""SELECT j.stage,a.id,a.version FROM jobs j INDEXED BY jobs_ready
            CROSS JOIN {assets} ON a.id=j.asset_id WHERE j.status IN ('pending','running')
            AND j.file_version=a.version AND a.present=1 AND a.metadata_ready=1
            AND NOT EXISTS(SELECT 1 FROM trash WHERE asset_id=a.id)
            AND (j.stage='location' OR (a.media_kind='video')=(j.stage='video'))""")
        self.catalog_jobs = [(s,a,v,MODELS[s]) for s,a,v in rows if s in MODELS]
        self.baseline = counts
        return counts

    def sync(self, box, owner):
        base = self.catalogue() if owner else Counter()
        with closing(box._open()) as db:
            previous = self.seeded.get(box)
            now = tuple(db.execute('SELECT count(*),max(id) FROM imports INDEXED BY available WHERE item IS NOT NULL').fetchone())
            if previous==now:
                return base
            db.execute('BEGIN IMMEDIATE')
            if owner and previous is None:
                db.executemany('INSERT OR IGNORE INTO analysis(stage,asset,version,model) VALUES(?,?,?,?)',
                               self.catalog_jobs)
                db.execute('''DELETE FROM analysis WHERE (asset,version) IN
                            (SELECT asset,version FROM recycled WHERE purged=1)''')
            for stage,model in MODELS.items():
                db.execute("""INSERT OR IGNORE INTO analysis(stage,asset,version,model)
                    SELECT ?,?+2*id,1,? FROM imports WHERE item IS NOT NULL
                    AND (?='location' OR (json_extract(item,'$.media_kind')='video')=(?='video'))""",
                           (stage,phone.BASE,model,stage,stage))
            db.commit()
            self.seeded[box] = now
        return base

    def report(self, accounts, *, probe=True):
        users = []
        for user,box in accounts:
            try:
                if box is None:
                    raise FileNotFoundError
                base = self.sync(box,user.owner)
                info = imports.status(box,self.library if user.owner else None,archive=True)
                with closing(box._open()) as db:
                    options = flags(db)
                    total = db.execute('SELECT count(*) FROM imports WHERE item IS NOT NULL').fetchone()[0]
                    waiting,errors = db.execute('SELECT count(*),count(*) FILTER(WHERE failures>0) FROM preview_jobs').fetchone()
                    counts = Counter(base)
                    counts['preview','done'] += max(0,total-waiting)
                    counts['preview','pending'] = waiting
                    counts['preview','retry'] = errors
                    if box.media:
                        added,failed = db.execute("""SELECT count(*) FILTER(WHERE error=0),
                            count(*) FILTER(WHERE error=1) FROM disk_files""").fetchone()
                        counts['disk','done'] = base['metadata','done']+added
                        counts['disk','pending'] = box.scan_pending
                        counts['disk','failed'] = failed
                    for stage,model,state,n in db.execute("""SELECT stage,model,state,count(*) FROM analysis
                            WHERE state<>'segment' GROUP BY stage,state,model"""):
                        if MODELS.get(stage)==model:
                            counts[stage,state] += n
                stages = []
                for key in STAGES:
                    if key=='disk' and not box.media:
                        continue
                    active = box.rendering if key=='preview' else self.active==(box,key)
                    if key=='disk':
                        active = box.scanning
                    pending = max(0,counts[key,'pending']-int(active))
                    times = box.recent_previews if key=='preview' else self.last.get((box,key),())
                    if key=='disk':
                        times = box.scan_recent
                    stages.append(dict(id=key,enabled=options.get(key,False),done=counts[key,'done'],
                        pending=pending,active=active,errors=counts[key,'failed']+counts[key,'error']+counts[key,'retry'],
                        recent=sum(t>time.monotonic()-60 for t in times)))
                users.append(dict(name=user.name,enabled=options['all'],stages=stages,
                    photos=info['photos'],videos=info['videos'],original_bytes=info['original_bytes'],
                    unreadable=base['metadata','error']))
            except (OSError,ValueError,sqlite3.Error):
                users.append(dict(name=user.name,unavailable=True))
        gpu = self.health() if probe else dict(self.gpu)
        if not probe and time.monotonic()-self.checked > 15:
            gpu = dict(state='checking')
        return dict(archives=users,gpu=gpu)

    def next_job(self, accounts, *, grouped=False):
        candidates = []
        for user,box in accounts:
            if box is None or not box.database.is_file():
                continue
            try:
                with closing(box._open()) as db:
                    options = flags(db)
                    stages = [k for k in MODELS if options.get(k)]
                    if not options['all'] or not stages:
                        continue
                    self.sync(box,user.owner)
                    for stage in stages:
                        rows = db.execute("""SELECT stage,asset,version,model,offset_ms FROM analysis
                            WHERE stage=? AND state='pending' AND model=? ORDER BY asset DESC LIMIT ?""",
                            (stage, MODELS[stage], TURN[stage] if grouped else 1)).fetchall()
                        if rows:
                            jobs = [tuple(row) for row in rows]
                            candidates.append((user, box, jobs if grouped else jobs[0]))
            except (OSError,ValueError,sqlite3.Error):
                continue
        if candidates:
            self.order = (self.order+1)%len(candidates)
            return candidates[self.order]

    def disconnect(self):
        if self.connection:
            self.connection.close()
            self.connection = None

    def run(self, user, box, jobs):
        """One archive and model per turn. Only durable results are acknowledged."""
        waiting = deque(jobs if isinstance(jobs, list) else [jobs])
        stage = waiting[0][0]
        try:
            with closing(box._open()) as db:
                if not enabled(db,stage):
                    return
            self.active = box,stage
            if not self.connection:
                self.connection = Gateway(self.socket)
            client = self.connection
            # Decode and transfer the following input while CUDA runs. At most
            # one video segment can wait behind the running one. No in-memory
            # backlog of decoded footage, and only one lease and SSH stream.
            window = min(2 if stage == 'video' else 4, getattr(client, 'window', 1))
            free = deque(range(window))
            pending = deque()
            delay = 0.04
            while not self.stopping and (waiting or pending):
                while waiting and free and not self.stopping:
                    with closing(box._open()) as db:
                        if not enabled(db, stage):
                            waiting.clear()
                            break
                    job = waiting.popleft()
                    try:
                        submitted = dispatch(self.cfg, user, box, job, client, lambda:self.stopping, slot=free[0])
                    except FileNotFoundError:
                        save(box, job, None, failed=True)
                        continue
                    if submitted is LOCAL_RESULT:
                        self.completed(box, stage)
                    elif submitted is not None:
                        more, _ = submitted
                        pending.append((free.popleft(), job, more, time.monotonic()+1800))
                if self.stopping or not pending:
                    return
                slot, job, more, deadline = pending[0]
                if time.monotonic() >= deadline:
                    raise TimeoutError
                result = client.request('poll', slot=slot)
                state = result['state']
                if state in ('done','failed'):
                    ok = state=='done'
                    save(box,job,result.get('value'),more,failed=not ok)
                    if ok:
                        self.completed(box,stage)
                    if client.request('ack', saved=ok, slot=slot)['state'] != 'ok':
                        raise ConnectionError
                    pending.popleft()
                    free.append(slot)
                    delay = 0.04
                    continue
                if state in ('gpu_unavailable','waiting_training','retrying'):
                    raise ConnectionError
                time.sleep(delay)
                delay = min(delay*1.6, 0.4 if stage == 'video' else 0.15)
        except Exception:
            self.disconnect()
            self.checked = -1e9
            raise
        finally:
            self.active = None

    def completed(self,box,stage):
        key = box,stage
        now = time.monotonic()
        self.last[key] = [t for t in self.last.get(key,()) if t>now-60]+[now]
