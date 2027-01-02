"""Read the hashes computed by preparation. No original file I/O during discovery."""
from itertools import groupby
import sqlite3
from threading import Event, Thread

from .catalog import Catalog


def find_groups(db):
    """One read snapshot. Keep only the matching records, in descending redundant size."""
    db.execute('BEGIN')
    try:
        # Only digest/size/id triples go into the temporary sort. Fetch details
        # by row ID to avoid scanning large EXIF and caption columns twice.
        rows = db.execute('''WITH copies AS MATERIALIZED (
            SELECT content_hash,size,group_concat(id) ids,count(*) n
            FROM assets WHERE present=1 AND metadata_ready=1 AND length(content_hash)=64
            GROUP BY content_hash,size HAVING count(*)>1)
          SELECT a.id,a.version,a.path,a.filename,a.thumbnail,a.size,a.media_kind,a.content_hash
          FROM copies c CROSS JOIN json_each('['||c.ids||']') i
          CROSS JOIN assets a ON a.id=i.value
          ORDER BY (c.n-1)*c.size DESC,c.content_hash,c.size,a.id''')
        return [list(map(dict,group)) for _,group in groupby(rows,lambda r:(r['content_hash'],r['size']))]
    finally:
        db.rollback()


class DuplicateReader:
    """Coalesce updates. Idle polling checks only the catalogue revision."""
    def __init__(self,cfg,emit):
        self.cfg, self.emit = cfg, emit
        self.stopped, self.wake = Event(), Event()
        self.thread = None

    def request(self):
        if self.stopped.is_set():
            return
        if not self.thread:
            self.thread = Thread(target=self.run,name='duplicate-reader',daemon=True)
            self.thread.start()
        self.wake.set()

    def close(self):
        self.stopped.set()
        self.wake.set()
        if self.thread:
            self.thread.join(1)

    def run(self):
        catalog, revision = None, None
        try:
            while not self.stopped.is_set():
                self.wake.wait(45)
                self.wake.clear()
                if self.stopped.is_set():
                    break
                try:
                    if catalog is None:
                        catalog = Catalog.open_reader(self.cfg)
                        catalog.db.set_progress_handler(lambda:int(self.stopped.is_set()),3000)
                    current = catalog.state('browse_revision',0)
                    if current==revision:
                        continue
                    groups = find_groups(catalog.db)
                    if not self.stopped.is_set():
                        self.emit(dict(type='duplicate_groups',groups=groups))
                    revision = current
                except sqlite3.Error as exc:
                    revision = None
                    if not self.stopped.is_set():
                        self.emit(dict(type='duplicate_error',message=str(exc)))
        finally:
            if catalog:
                catalog.close()


def validate_copy(catalog, item, shutdown):
    """Before a confirmed move verify the file to keep AND every proposed copy."""
    from pathlib import Path
    import hashlib
    import time
    from .trash import file_identity
    key, version, digest = item
    asset = catalog.get(key)
    if (not asset or not asset['present'] or not asset['metadata_ready'] or asset['version']!=version
            or asset['content_hash']!=digest or len(digest)!=64):
        raise ValueError('Группа изменилась. Выполните проверку обновлений.')
    path = Path(asset['path'])
    identity = file_identity(path,asset)
    check = hashlib.sha256()
    last = time.monotonic()
    with path.open('rb') as src:
        while block := src.read(2*1024*1024):
            if shutdown.is_set():
                raise InterruptedError('Проверка прервана')
            check.update(block)
            if time.monotonic()-last > .12:
                yield
                last = time.monotonic()
    if check.hexdigest()!=digest or file_identity(path,asset)!=identity:
        raise ValueError(f"Файл изменился с момента индексации — {path}")
    return asset,identity
