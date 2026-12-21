"""Link neighbouring photo bursts with versioned image vectors, never captions."""
from contextlib import contextmanager
from functools import lru_cache
from itertools import groupby
import sqlite3

from .config import EMBED_VERSION

MAX_GAP = 15
MIN_SIMILARITY = 0.92


@contextmanager
def pair_cache(catalog):
    """Optional bounded cache shared by browse and semantic readers.

    Only pair IDs, file versions and scalar scores are stored. Concurrent readers
    may miss a batch of writes, but must never wait for the other worker.
    """
    cache = None
    pending = []
    try:
        try:
            identity = catalog.state('catalog_identity') or str(
                (catalog.cfg.data_dir / 'catalog.sqlite3').stat().st_ctime_ns)
            if identity:
                folder = catalog.cfg.data_dir / 'ui-cache'
                folder.mkdir(exist_ok=True)
                cache = sqlite3.connect(folder / 'visual-pairs.sqlite3', timeout=0)
                cache.execute('PRAGMA max_page_count=4096')
                cache.execute('CREATE TABLE IF NOT EXISTS origin(id TEXT, model TEXT)')
                with cache:
                    if cache.execute('SELECT * FROM origin').fetchone() != (identity, EMBED_VERSION):
                        cache.execute('DELETE FROM origin')
                        cache.execute('INSERT INTO origin VALUES(?,?)', (identity, EMBED_VERSION))
                        cache.execute('DROP TABLE IF EXISTS pairs')
                    cache.execute('''CREATE TABLE IF NOT EXISTS pairs(
                        a INTEGER, b INTEGER, va INTEGER, vb INTEGER, score REAL,
                        PRIMARY KEY(a,b)) WITHOUT ROWID''')
        except (OSError, sqlite3.Error):
            if cache:
                cache.close()
            cache = None

        def flush():
            if pending:
                try:
                    with cache:
                        cache.executemany('INSERT OR REPLACE INTO pairs VALUES(?,?,?,?,?)',pending)
                except sqlite3.Error:
                    pass
                pending.clear()

        @lru_cache(maxsize=64)
        def vector(asset_id, version):
            row = catalog.db.execute('''SELECT dimensions, vector FROM embeddings
                WHERE unit_id=? AND file_version=? AND model_version=?''',
                (f'{asset_id}:photo',version,EMBED_VERSION)).fetchone()
            if not row or not row[0] or len(row[1]) != 4*row[0]:
                return None
            import numpy as np
            data = np.frombuffer(row[1],dtype=np.float32)
            norm = np.linalg.norm(data)
            if np.isfinite(norm) and norm > 0:
                return data/norm
            return None

        def matches(left, right):
            key = left[0],right[0],left[1],right[1]
            if cache is not None:
                try:
                    result = cache.execute('SELECT score FROM pairs WHERE a=? AND b=? AND va=? AND vb=?',key).fetchone()
                    if result:
                        return result[0] >= MIN_SIMILARITY
                except sqlite3.Error:
                    pass
            a,b = vector(*left),vector(*right)
            if a is None or b is None or a.size != b.size:
                return False
            score = float(a @ b)
            if cache is not None:
                pending.append((*key,score))
                if len(pending) >= 512:
                    flush()
            return score >= MIN_SIMILARITY

        yield matches
        flush()
    finally:
        if cache is not None:
            cache.close()


def visual_groups(catalog, seconds, versions):
    """Stream ordered exposure groups. RAW + JPEG contribute one time step."""
    folder = 'version_folder(folder)' if versions else 'folder'
    rows = catalog.db.execute(f'''SELECT id,version,{folder} dir,camera,unixepoch(captured_at) stamp,
        embed_version=?,extension FROM assets
        WHERE present=1 AND metadata_ready=1 AND media_kind='photo' AND captured_at IS NOT NULL
        AND id NOT IN (SELECT asset_id FROM stack_exclusions)
        ORDER BY dir,camera,stamp,id''',(EMBED_VERSION,))
    previous = None
    with pair_cache(catalog) as similar:
        # Files at exactly the same instant are already part of a timed burst.
        # Use a single representative with a current vector, preferring JPEG.
        for moment, files in groupby(rows,lambda row: (row[2],row[3],row[4])):
            if moment[2] is None:
                continue
            members = []
            reference = None
            for asset_id,version,_,_,_,ready,ext in files:
                members.append(asset_id)
                if ready and (reference is None or ext in ('.jpg','.jpeg')):
                    reference = (asset_id,version)
            join = False
            if previous and previous[:2] == moment[:2]:
                gap = moment[2] - previous[2]
                join = gap <= seconds or (gap <= MAX_GAP and last and reference and similar(last,reference))
            if not join:
                key = f'b:{members[0]}'
            for member in members:
                yield member,key
            previous,last = moment,reference
