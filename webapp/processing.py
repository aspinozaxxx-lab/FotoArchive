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

from fotoarchive.config import VIDEO_PIXEL_BUDGET, VIDEO_SAMPLE_MS, VIDEO_SEGMENT_MS, VIDEO_VERSION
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
RETRY_DELAYS = (60, 300, 1800)
ISSUES = {
    'model_output': 'Некорректный ответ модели',
    'timeout': 'Истекло время ожидания',
    'gpu': 'Сбой GPU',
    'read': 'Ошибка чтения',
    'missing': 'Оригинал недоступен или изменился',
    'decode': 'Не удалось прочитать медиафайл',
    'duration': 'Нет видео на нужной отметке',
    'unknown': 'Обработка не завершена',
}
RETRYABLE = {'model_output', 'timeout', 'gpu', 'read', 'missing'}


def local_failure(exc):
    if isinstance(exc, FileNotFoundError):
        return 'missing'
    if isinstance(exc, TimeoutError):
        return 'timeout'
    if isinstance(exc, OSError) and exc.errno is not None and 0 < exc.errno < 4096:
        return 'read'
    if isinstance(exc, ValueError) and str(exc)=='duration':
        return 'duration'
    return 'decode'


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


def segment_end(offset,duration,width,height):
    # Match the snapshot's boundary for 4K footage, and the receiving
    # worker's cumulative decoded pixel limit for new uploads.
    frames = max(1,VIDEO_PIXEL_BUDGET//max(1,(width or 0)*(height or 0)))
    return min(duration,offset+min(VIDEO_SEGMENT_MS,frames*VIDEO_SAMPLE_MS))


def snapshot_segment(db,job):
    _,aid,version,model,offset = job
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='video_segments'").fetchone():
        return None
    row = db.execute("""SELECT u.id,s.end_ms,a.duration_ms,a.width,a.height,s.base_json
          FROM units u JOIN assets a ON a.id=u.asset_id
          JOIN unit_jobs j ON j.unit_id=u.id AND j.stage='video'
          JOIN video_segments s ON s.unit_id=u.id
          JOIN video_caption_vectors c ON c.unit_id=u.id AND c.file_version=j.file_version
          WHERE u.asset_id=? AND u.kind='segment' AND u.timestamp_ms=? AND j.status='done'
          AND a.version=? AND j.file_version=a.version AND j.model_version=? AND c.model_version=?
          AND length(c.vector)>0 AND json_valid(s.base_json)""",
          (aid,offset,version,model,MODELS['embedding'])).fetchone()
    if row:
        uid,end,duration,width,height,base = row
        caption = json.loads(base)
        if (duration and duration>offset and end==segment_end(offset,duration,width,height)
                and isinstance(caption,dict) and isinstance(caption.get('description'),str)
                and caption['description'].strip()):
            return dict(snapshot_unit=uid,caption=caption),end if end<duration else None


def material(cfg, source, path, job):
    """No paths, names, credentials or EXIF in the outbound media."""
    stage, aid, version, _, offset = job
    point, more = '', None
    if stage=='video':
        from fotoarchive.video_content import decode_segment
        info = source.get('details',aid,version)
        duration = info.get('duration_ms') or 0
        if not duration:
            import av
            with av.open(str(path)) as clip:
                duration = (clip.duration or 0)//1000
        if duration<=offset:
            raise ValueError('duration')
        end = segment_end(offset,duration,info.get('width'),info.get('height'))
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
    try:
        source,path,before = original(cfg,box,job)
    except OSError as exc:
        save(box,job,None,failed=True,reason=local_failure(exc))
        return None
    variant = 'segment-v1' if stage=='video' else 'still-2048-v1'
    key = (aid,version,variant,offset,before.st_size,before.st_mtime_ns)
    stored = None
    with closing(box._open()) as db:
        row = db.execute('SELECT attempts,state FROM analysis WHERE '+KEY,job).fetchone()
        if row and row[1] not in ('pending','retry'):
            return None
        attempt = row[0] if row else 0
        if stage=='video' and aid<phone.BASE and box.unified and user.owner:
            restored = snapshot_segment(db,job)
            if restored:
                if stopping() or not enabled(db,stage):
                    return None
                save(box,job,*restored)
                return LOCAL_RESULT
        if stage!='location':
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
            after = path.stat()
            if (after.st_size,after.st_mtime_ns)!=key[-2:] or not os.path.samestat(before,after):
                raise FileNotFoundError
        except Exception as exc:
            save(box,job,None,failed=True,reason=local_failure(exc))
            return None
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
                           scope=user.archive_id,version=model,blob=blob,attempt=attempt)
    if reply['state']!='submitted':
        # In particular, an eviction between HEAD and submit is retried
        # against a fresh cache lookup without acknowledging the job.
        raise ConnectionError
    return (more,len(data))


def save(box, job, value, more=None, failed=False, reason='unknown'):
    data = None if failed else zlib.compress(json.dumps(value,ensure_ascii=False,allow_nan=False).encode(),1)
    with closing(box._open()) as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT attempts,isolated FROM analysis WHERE '+KEY,job).fetchone()
        if not row:
            return
        attempts,isolated = row[:2]
        due,code = 0,''
        if failed:
            code = reason if isinstance(reason,str) and reason in ISSUES else 'unknown'
            state = 'failed'
            if code in RETRYABLE and attempts<len(RETRY_DELAYS):
                state = 'retry'
                due = int(time.time())+RETRY_DELAYS[attempts]
            attempts += 1
        elif isolated and job[0]=='video':
            # The snapshot already has the other segments. Never walk its
            # successful tail again. Only the last repair completes the file.
            more = None
            remaining = db.execute("""SELECT 1 FROM analysis WHERE stage=? AND asset=? AND version=?
                AND model=? AND offset_ms<>? AND isolated=1 AND state IN ('failed','retry') LIMIT 1""",job)
            state = 'segment' if remaining.fetchone() else 'done'
        else:
            state = 'done' if more is None else 'segment'
        db.execute('UPDATE analysis SET state=?,value=?,attempts=?,retry_at=?,error_code=? WHERE '+KEY,
                   (state,data,attempts,due,code,*job))
        if state!='retry':
            import_stacks.analyzed(db, job)
        if more is not None and not failed:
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
        self.repairs = []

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
        # Drive the join from the small error indexes, never from all frames.
        # A failed legacy video may include many already processed segments.
        offsets = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='unit_jobs'").fetchone():
            for aid,version,stamp in db.execute("""SELECT u.asset_id,j.file_version,u.timestamp_ms
                    FROM unit_jobs j CROSS JOIN units u ON u.id=j.unit_id
                    WHERE j.stage='video' AND j.status='error' AND u.kind='segment'"""):
                offsets.setdefault((aid,version),set()).add(stamp)
        repairs = []
        for stage,aid,version in db.execute(f"""SELECT j.stage,a.id,a.version FROM jobs j INDEXED BY jobs_ready
                CROSS JOIN {assets} ON a.id=j.asset_id WHERE j.status='error'
                AND j.file_version=a.version AND a.present=1 AND a.metadata_ready=1
                AND NOT EXISTS(SELECT 1 FROM trash WHERE asset_id=a.id)"""):
            if stage not in MODELS:
                continue
            stamps = offsets.get((aid,version),()) if stage=='video' else (0,)
            if stamps:
                counts[stage,'error'] -= 1
                repairs.extend((stage,aid,version,MODELS[stage],t) for t in stamps)
        self.repairs = repairs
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
                db.executemany("""INSERT OR IGNORE INTO analysis(stage,asset,version,model,offset_ms,
                    state,attempts,error_code,isolated) VALUES(?,?,?,?,?,'retry',1,'previous',1)""",self.repairs)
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
                    waiting,retrying,failed = db.execute("""SELECT count(*),count(*) FILTER(WHERE failures BETWEEN 1 AND 3),
                            count(*) FILTER(WHERE failures>3) FROM preview_jobs""").fetchone()
                    counts = Counter(base)
                    counts['preview','done'] += max(0,total-waiting)
                    counts['preview','pending'] = waiting-retrying-failed
                    counts['preview','retry'] = retrying
                    counts['preview','failed'] = failed
                    reasons = {k:Counter() for k in STAGES}
                    reasons['preview']['unknown'] = failed
                    if box.media:
                        added,failed = db.execute("""SELECT count(*) FILTER(WHERE error=0),
                            count(*) FILTER(WHERE error=1) FROM disk_files""").fetchone()
                        counts['disk','done'] = base['metadata','done']+added
                        counts['disk','pending'] = box.scan_pending
                        retrying,exhausted = db.execute("""SELECT count(*) FILTER(WHERE due>0),
                            count(*) FILTER(WHERE due=0) FROM disk_retries JOIN disk_files USING(path,size,mtime)
                            WHERE error=1""").fetchone()
                        counts['disk','failed'] = failed-retrying
                        counts['disk','retry'] = retrying
                        reasons['disk']['decode'] = failed-retrying-exhausted
                        reasons['disk']['read'] = exhausted
                    for stage,model,state,n in db.execute("""SELECT stage,model,state,count(*) FROM analysis
                            WHERE state<>'segment' GROUP BY stage,state,model"""):
                        if MODELS.get(stage)==model and state not in ('retry','failed'):
                            counts[stage,state] += n
                    # Several bad segments still represent one video. Keep the
                    # file on retry until all actionable segments have settled.
                    for stage,model in MODELS.items():
                        if counts[stage,'error']:
                            reasons[stage]['decode' if stage=='video' else 'unknown'] += counts[stage,'error']
                        for retry,code in db.execute("""SELECT max(state='retry'),min(error_code)
                                FROM analysis INDEXED BY analysis_status WHERE stage=? AND state IN ('failed','retry')
                                AND model=? GROUP BY asset,version""",(stage,model)):
                            counts[stage,'retry' if retry else 'failed'] += 1
                            if not retry:
                                reasons[stage][code if code in ISSUES else 'unknown'] += 1
                stages = []
                for key in STAGES:
                    if key=='disk' and not box.media:
                        continue
                    active = box.rendering if key=='preview' else self.active==(box,key)
                    if key=='disk':
                        active = box.scanning
                    pending = max(0,counts[key,'pending']+counts[key,'retry']-int(active))
                    times = box.recent_previews if key=='preview' else self.last.get((box,key),())
                    if key=='disk':
                        times = box.scan_recent
                    stages.append(dict(id=key,enabled=options.get(key,False),done=counts[key,'done'],
                        pending=pending,active=active,errors=counts[key,'failed']+counts[key,'error'],
                        retrying=counts[key,'retry'],
                        issues=[f'{ISSUES[code]} · {n}' for code,n in reasons[key].most_common() if n],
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
                        limit = TURN[stage] if grouped else 1
                        # Reserve at least half the normal turn for new work.
                        rows = db.execute("""SELECT stage,asset,version,model,offset_ms FROM analysis
                            WHERE stage=? AND state='retry' AND model=? AND retry_at<=?
                            ORDER BY retry_at,asset DESC,offset_ms LIMIT ?""",
                            (stage,MODELS[stage],int(time.time()),limit)).fetchall()
                        fresh = db.execute("""SELECT stage,asset,version,model,offset_ms FROM analysis
                            WHERE stage=? AND state='pending' AND model=? ORDER BY asset DESC LIMIT ?""",
                            (stage, MODELS[stage], limit)).fetchall()
                        rows = rows[:max((limit+1)//2,limit-len(fresh))]
                        rows += fresh[:limit-len(rows)]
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
                    submitted = dispatch(self.cfg, user, box, job, client, lambda:self.stopping, slot=free[0])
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
                    save(box,job,result.get('value'),more,failed=not ok,reason=result.get('reason','gpu'))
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
