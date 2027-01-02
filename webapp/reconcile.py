"""Read-only, byte-exact reconciliation. This worker never touches the upload queue."""
from contextlib import closing
import hashlib
import json
import os

from fotoarchive.catalog import Catalog
from fotoarchive.config import SUPPORTED
from . import phone
from .library import mounted_path, number, safe_file, string


def parts(entry):
    if not isinstance(entry, dict):
        raise ValueError('entry')
    files = entry.get('files')
    if not isinstance(files, list) or not 1 <= len(files) <= 2:
        raise ValueError('files')
    result = {}
    for part in files:
        if not isinstance(part, dict):
            raise ValueError('part')
        role = string(part, 'role', 10)
        if role not in ('main', 'motion') or role in result:
            raise ValueError('role')
        result[role] = (number(part.get('size'), 1, 128 * 1024**3),
                        phone.digest(string(part, 'sha256', 64).lower()))
    if 'main' not in result:
        raise ValueError('main')
    return result


def verified(path, root, wanted, mtime=None):
    """No matches on filenames, metadata, thumbnails or stale checksums alone."""
    path = safe_file(path, root, SUPPORTED)
    size, digest = wanted
    with path.open('rb') as stream:
        before = os.fstat(stream.fileno())
        if before.st_size != size or (mtime is not None and before.st_mtime_ns != mtime):
            return False
        actual = hashlib.file_digest(stream, 'sha256').hexdigest()
        after = os.fstat(stream.fileno())
        return (actual == digest and os.path.samestat(before, path.stat())
                and (size, before.st_mtime_ns, before.st_ctime_ns) ==
                    (after.st_size, after.st_mtime_ns, after.st_ctime_ns))


class Reconciler:
    """One dedicated executor. Cache only the candidate index, never a successful check."""
    def __init__(self, cfg, inbox):
        self.cfg, self.inbox = cfg, inbox
        self.catalog = self.revision = None

    def close(self):
        if self.catalog:
            self.catalog.close()
            self.catalog = self.revision = None

    def _index(self):
        if self.catalog is None:
            self.catalog = Catalog.open_reader(self.cfg)
        db = self.catalog.db
        revision = (self.catalog.state('browse_revision'), None if getattr(self.catalog,'unified',False)
                    else db.execute('PRAGMA data_version').fetchone()[0])
        if self.revision != revision:
            # One scan of the compact catalogue on the home server. Never rescan originals.
            with db:
                db.execute('DROP TABLE IF EXISTS temp.audit_index')
                db.execute('''CREATE TEMP TABLE audit_index AS
                    SELECT content_hash digest,size,id FROM assets
                    WHERE present=1 AND metadata_ready=1 AND length(content_hash)=64''')
                db.execute('CREATE INDEX audit_lookup ON audit_index(digest,size)')
            self.revision = revision
        return db

    def _library(self, db, wanted, inbox):
        size, digest = wanted['main']
        sql = '''SELECT a.id,a.path,a.mtime_ns FROM audit_index i
                 CROSS JOIN assets a ON a.id=i.id
                 WHERE i.digest=? AND i.size=? AND a.present=1 AND a.metadata_ready=1
                 AND a.size=i.size AND a.content_hash=i.digest
                 AND NOT EXISTS(SELECT 1 FROM trash WHERE asset_id=a.id)'''
        def check(row, spec):
            path = mounted_path(row['path'], os.getenv('FOTOARCHIVE_SOURCE_ROOT'), self.cfg.root)
            return verified(path, self.cfg.root, spec, row['mtime_ns'])
        state = 'missing'
        for candidate in db.execute(sql, (digest, size)):
            if inbox.execute('SELECT 1 FROM recycled WHERE asset=? AND purged=1',(candidate['id'],)).fetchone():
                continue
            try:
                if not check(candidate, wanted['main']):
                    state = 'unavailable'
                    continue
                if 'motion' not in wanted:
                    return 'archive'
                length, sha = wanted['motion']
                pair = sql + ' AND a.id IN (SELECT motion_id FROM live_items WHERE photo_id=?)'
                for motion in db.execute(pair, (sha, length, candidate['id'])):
                    if check(motion, wanted['motion']):
                        return 'archive'
                    state = 'unavailable'
            except (OSError, RuntimeError):
                state = 'unavailable'
        return state

    def _inbox(self, db, wanted):
        # A standalone photo/video may already be a resource inside a published pair.
        # A Live Photo must match both parts of a single published item.
        state = 'missing'
        for key in (('main',) if 'motion' in wanted else ('main','motion')):
            size, digest = wanted['main']
            rows = db.execute(f"""SELECT uid,spec FROM imports WHERE item IS NOT NULL AND
                json_extract(spec,'$.parts.{key}.sha256')=?""", (digest,))
            for uid, raw in rows:
                spec = json.loads(raw)['parts']
                candidates = {role:spec.get(key if role=='main' else role) for role in wanted}
                if not all(p and (p['size'],p['sha256'])==wanted[role] for role,p in candidates.items()):
                    continue
                folder = self.inbox._folder(phone.digest(uid), True)
                try:
                    if all(verified(self.inbox.resource(folder,key if role=='main' else role,p),
                                    self.inbox.media or self.inbox.originals, wanted[role])
                           for role,p in candidates.items()):
                        return 'inbox'
                except (OSError, RuntimeError):
                    pass
                state = 'unavailable'
        return state

    def check(self, data, cancelled=lambda:False):
        entries = data.get('items') if isinstance(data, dict) else None
        if not isinstance(entries, list) or not 1 <= len(entries) <= 64:
            raise ValueError('items')
        batch = [parts(entry) for entry in entries]
        # A newly provisioned archive only contains its own checked imports.
        archive = self._index() if self.cfg is not None else None
        results = []
        with closing(self.inbox._open()) as inbox:
            for wanted in batch:
                if cancelled():
                    break
                incoming = self._inbox(inbox, wanted)
                result = incoming if incoming=='inbox' or archive is None else self._library(archive, wanted, inbox)
                if result=='missing' and (incoming=='unavailable' or (self.cfg and not self.cfg.root.is_dir())):
                    result = 'unavailable'
                results.append(result)
        return {'results': results}
