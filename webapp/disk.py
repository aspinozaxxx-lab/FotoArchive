"""Read files copied into a vault in place. Never move or clean a user's files."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import stat
import time
import unicodedata

from fotoarchive.catalog import Catalog
from fotoarchive.config import SUPPORTED, VIDEO_FORMATS
from . import import_stacks
from .phone import BASE
from .processing import enabled, local_failure, RETRY_DELAYS


def key(path):
    return unicodedata.normalize('NFC',str(path).replace('\\','/')).casefold()


def local_file(box, relative):
    root = box.media
    rel = Path(relative)
    if (not root or not rel.parts or rel.is_absolute() or '..' in rel.parts
            or rel.parts[0]==box.originals.name or any(p.startswith('.') for p in rel.parts)
            or rel.suffix.lower() not in SUPPORTED):
        raise FileNotFoundError
    path = root/rel
    if path.resolve(strict=True)!=path:
        raise FileNotFoundError
    st = path.stat()
    if not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or st.st_dev!=root.stat().st_dev:
        raise FileNotFoundError
    return path,st


def inspect(box, rel, st):
    from fotoarchive.media import extract_metadata
    path, before = local_file(box,rel)
    if not os.path.samestat(st,before):
        raise FileNotFoundError
    info = extract_metadata(path)
    with path.open('rb') as source:
        digest = hashlib.file_digest(source,'sha256').hexdigest()
    _, after = local_file(box,rel)
    if not os.path.samestat(st,after) or (st.st_size,st.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):
        raise FileNotFoundError
    part = dict(filename=path.name,local=rel,mtime=st.st_mtime_ns,ext=path.suffix.lower(),
                size=st.st_size,sha256=digest)
    return part,info


def publish(box, main, info, motion=None):
    """Allocate a fresh id for a replaced file. Its old preview can never match."""
    parts = dict(main=main)
    if motion:
        parts['motion'] = motion
    folder = Path(main['local']).parent.as_posix()
    name = 'С диска' + ('' if folder=='.' else '/'+folder)
    spec = dict(directory=folder,parts=parts)
    uid = hashlib.sha256(b'disk-v1\0'+json.dumps(parts,sort_keys=True).encode()).hexdigest()
    with closing(box._open()) as db:
        db.execute('BEGIN IMMEDIATE')
        if not enabled(db,'disk'):
            return
        if db.execute('SELECT 1 FROM imports WHERE uid=?',(uid,)).fetchone():
            return
        index = db.execute('INSERT INTO imports(id,uid,spec,updated) SELECT high+1,?,?,? FROM receipt_counter WHERE singleton=1',
                           (uid,json.dumps(spec),int(time.time()))).lastrowid
        aid = BASE+2*index
        item = dict(id=aid,version=1,filename=main['filename'],extension=main['ext'],folder=name,
                    media_kind='video' if main['ext'] in VIDEO_FORMATS else 'photo',size=main['size'],
                    captured_at=info.get('captured_at'),camera=info.get('camera') or '',
                    width=info['width'],height=info['height'],duration_ms=info.get('duration_ms') or 0,
                    timestamp_ms=0,stack_count=1,stack_expanded=False)
        if motion:
            item.update(live_id=aid+1,live_version=1,live_filename=motion['filename'])
        for part in parts.values():
            old = db.execute('SELECT uid FROM disk_files WHERE path=?',(part['local'],)).fetchone()
            if old and old[0] and old[0]!=uid:
                row = db.execute('SELECT id FROM imports WHERE uid=?',(old[0],)).fetchone()
                if row:
                    db.execute('DELETE FROM preview_jobs WHERE id=?',(row[0],))
                    db.execute('DELETE FROM analysis WHERE asset=?',(BASE+2*row[0],))
                    db.execute('DELETE FROM imports WHERE id=?',(row[0],))
                    import_stacks.publish(db, row[0])
                db.execute('DELETE FROM disk_files WHERE uid=?',(old[0],))
            db.execute('INSERT OR REPLACE INTO disk_files VALUES(?,?,?,?,0)',
                       (part['local'],part['size'],part['mtime'],uid))
            db.execute('DELETE FROM disk_retries WHERE path=?',(part['local'],))
        db.execute('UPDATE imports SET item=? WHERE id=?',(json.dumps(item),index))
        import_stacks.publish(db, index)
        db.execute('INSERT INTO preview_jobs(id) VALUES(?)',(index,))
        db.commit()
    now = time.monotonic()
    box.scan_recent = [t for t in box.scan_recent if t>now-60]+[now]


class Scanner:
    def __init__(self,cfg):
        self.cfg = cfg
        self.snapshot = None
        self.stopping = False
        self.failed = set()

    def scan(self, box, owner, stable_seconds=45):
        if not box.media:
            return
        with closing(box._open()) as db:
            if not enabled(db,'disk'):
                return
            # Retry a previous decoder failure once after a service update.
            # Ready originals and completed analysis are never resubmitted.
            now = int(time.time())
            delays = {(path,size,stamp):(attempts,due) for path,size,stamp,attempts,due in
                      db.execute('SELECT * FROM disk_retries')}
            known = {path:(size,mtime) for path,size,mtime,error in
                     db.execute('SELECT path,size,mtime,error FROM disk_files')
                     if not error or (box.root,path,size,mtime) in self.failed}
            for (path,size,mtime),(_,due) in delays.items():
                if not due or due>now:
                    known[path] = size,mtime
        if owner and self.snapshot is None:
            with closing(Catalog.open_reader(self.cfg)) as catalog:
                # Also exclude tombstones. An earlier desktop removal must
                # never be silently reversed by a periodic scan.
                self.snapshot = {key(r[0]) for r in catalog.db.execute('SELECT relative_path FROM assets NOT INDEXED')}
        root = box.media
        if root.resolve(strict=True)!=root or not root.is_dir():
            raise FileNotFoundError
        box.scanning = True
        try:
            pending = []
            cutoff = time.time()-stable_seconds
            for index,(directory,sub,names) in enumerate(os.walk(root,followlinks=False)):
                if self.stopping:
                    return
                if index%128==0:
                    with closing(box._open()) as db:
                        if not enabled(db,'disk'):
                            return
                parent = Path(directory)
                sub[:] = [name for name in sub if not name.startswith('.') and parent/name!=box.originals
                          and not (parent/name).is_symlink()]
                group = {}
                for name in names:
                    if name.startswith('.') or Path(name).suffix.lower() not in SUPPORTED:
                        continue
                    rel = (parent/name).relative_to(root).as_posix()
                    if owner and key(rel) in self.snapshot:
                        continue
                    try:
                        _, st = local_file(box,rel)
                        if (not st.st_size or max(st.st_mtime,st.st_ctime)>cutoff or
                                known.get(rel)==(st.st_size,st.st_mtime_ns)):
                            continue
                        group.setdefault(Path(name).stem.casefold(),[]).append((rel,st))
                    except (OSError,ValueError,RuntimeError):
                        continue
                pending.extend(group.values())
            box.scan_pending = sum(map(len,pending))
            for group in pending:
                with closing(box._open()) as db:
                    if self.stopping or not enabled(db,'disk'):
                        return
                files = []
                for rel,st in group:
                    if self.stopping:
                        return
                    try:
                        files.append(inspect(box,rel,st))
                    except FileNotFoundError:
                        continue
                    except Exception as exc:
                        key_data = (rel,st.st_size,st.st_mtime_ns)
                        attempts = delays.get(key_data,(0,0))[0]
                        transient = local_failure(exc) in ('read','timeout')
                        if not transient:
                            self.failed.add((box.root,*key_data))
                        with closing(box._open()) as db:
                            db.execute('BEGIN IMMEDIATE')
                            db.execute('''INSERT INTO disk_files VALUES(?,?,?,NULL,1)
                                          ON CONFLICT(path) DO UPDATE SET size=excluded.size,mtime=excluded.mtime
                                          WHERE disk_files.error=1''',
                                       key_data)
                            if transient:
                                due = int(time.time())+RETRY_DELAYS[attempts] if attempts<len(RETRY_DELAYS) else 0
                                db.execute('INSERT OR REPLACE INTO disk_retries VALUES(?,?,?,?,?)',
                                           (*key_data,attempts+1,due))
                            else:
                                db.execute('DELETE FROM disk_retries WHERE path=?',(rel,))
                            db.commit()
                # A matching name is insufficient to identify a Live pair.
                motions = {m['live_content_id']:p for p,m in files
                           if p['ext']=='.mov' and m.get('live_content_id')}
                paired = set()
                for part,info in files:
                    if part['ext'] not in VIDEO_FORMATS:
                        motion = motions.pop(info.get('live_content_id'),None)
                        publish(box,part,info,motion)
                        if motion:
                            paired.add(motion['local'])
                for part,info in files:
                    if part['ext'] in VIDEO_FORMATS and part['local'] not in paired:
                        publish(box,part,info)
                box.scan_pending -= len(group)
        finally:
            box.scanning = False
