"""Convert a quiescent desktop index into a web snapshot, never decode media."""
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3

import numpy as np
import pyarrow as pa

from fotoarchive.config import EMBED_VERSION, FACE_VERSION, Settings
from fotoarchive.catalog import Catalog


TABLES = ('photos', 'places', 'video_descriptions', 'faces')


def terms(text, stem):
    return stem.stemWords(re.findall(r'\w+', text.lower())[:32768])


def signature(cat):
    return {key: cat.state(key) for key in ('catalog_identity','browse_revision','visual_revision','library_revision')}


def export_browse(cat, directory):
    """Cluster hot metadata on disk. Keep annotations and collections in the live copy."""
    from fotoarchive.browse_reader import BrowseViews
    directory = Path(directory)
    initial = signature(cat)
    with closing(BrowseViews(cat.cfg)) as views:
        options = dict(stacks=True, visual=True, seconds=5, versions=True, sort='newest', expanded=[])
        _, session, cached = views.select(dict(id=1, presentation=options), lambda: False)
        if not cached:
            session.page(offset=0, limit=1)
            views.cache.save(session, views.cache_key, views.revision, lambda: False)
        with closing(sqlite3.connect(directory/'stacks.sqlite3')) as stacks:
            stacks.execute('CREATE TABLE stack_map(asset_id INTEGER PRIMARY KEY, stack_key TEXT NOT NULL)')
            stacks.executemany('INSERT INTO stack_map VALUES(?,?)',
                               session.catalog.db.execute('SELECT asset_id,stack_key FROM stack_map'))
            stacks.execute('CREATE INDEX stack_map_key ON stack_map(stack_key)')
            stacks.commit()
        identity = views.identity
    with closing(sqlite3.connect(directory/'browse.sqlite3')) as db:
        db.execute('PRAGMA journal_mode=OFF')
        db.execute('PRAGMA synchronous=OFF')
        db.execute('PRAGMA cache_size=-65536')
        db.execute('ATTACH DATABASE ? AS src', (str(cat.cfg.data_dir/'catalog.sqlite3'),))
        # Preserve primary keys and supporting indexes for the ordinary SQL paths.
        # Raw EXIF and machine observations are never rendered by the web client.
        for table in ('assets','units','unit_details','video_segments','faces','face_units'):
            schema = db.execute("SELECT sql FROM src.sqlite_master WHERE type='table' AND name=?",(table,)).fetchone()
            if not schema:
                continue
            db.execute(schema[0])
            fields = [r[1] for r in db.execute(f'PRAGMA main.table_info({table})')
                      if r[1] not in ('metadata_json','observations_json','geo_json','location_json')]
            columns = ','.join(fields)
            db.execute(f'INSERT INTO main.{table}({columns}) SELECT {columns} FROM src.{table}')
            for name,sql in db.execute("SELECT name,sql FROM src.sqlite_master WHERE type='index' "
                                       "AND tbl_name=? AND sql IS NOT NULL",(table,)).fetchall():
                if name!='assets_summary':
                    db.execute(sql)
        db.execute('CREATE TABLE live_items(motion_id INTEGER PRIMARY KEY, photo_id INTEGER)')
        db.executemany('INSERT INTO live_items VALUES(?,?)',
                       cat.db.execute('SELECT motion_id,photo_id FROM live_items'))
        db.execute('CREATE TABLE snapshot_info(identity TEXT,revision TEXT)')
        db.execute('INSERT INTO snapshot_info VALUES(?,?)',(identity,json.dumps(initial)))
        db.commit()
        if db.execute('PRAGMA quick_check').fetchall()!=[('ok',)] or initial!=signature(cat):
            raise ValueError('Invalid or changed browse snapshot')


def export_snapshot(cat, directory):
    """Run on a supported workstation, with the original LanceDB release."""
    import Stemmer
    from fotoarchive.search import SearchIndex
    if cat.db.execute('SELECT 1 FROM outbox').fetchone():
        raise ValueError('Finish pending index updates on the snapshot first')
    directory = Path(directory)
    directory.mkdir(mode=0o700,parents=True,exist_ok=False)
    initial = signature(cat)
    manifest = dict(format=1, revision=initial, embedding=EMBED_VERSION, face=FACE_VERSION, counts={})
    stem = Stemmer.Stemmer('russian')
    with closing(SearchIndex.open_reader(cat)) as search, closing(sqlite3.connect(directory/'text.sqlite3')) as db:
        db.execute('PRAGMA journal_mode=OFF')
        db.execute('PRAGMA synchronous=OFF')
        db.execute('PRAGMA cache_size=-65536')
        db.execute("CREATE VIRTUAL TABLE docs USING fts5(body,content='')")
        for name, table in zip(TABLES, (search.table,search.contexts,search.scenes,search.faces)):
            ver = FACE_VERSION if name == 'faces' else EMBED_VERSION
            where = "model_version='" + ver.replace("'", "''") + "' AND present=1 AND metadata_ready=1"
            version = table.version
            count = table.count_rows(where)
            width = 128 if name == 'faces' else 768
            ids = ['unit_id','asset_id','version']
            columns = ids + ['vector'] + (['search_text'] if name=='photos' else [])
            schema = pa.schema([table.schema.field(field) for field in ids])
            vectors = np.lib.format.open_memmap(directory/(name+'.npy'),mode='w+',dtype='<f4',shape=(count,width))
            batches = table.search().where(where).limit(None).select(columns).to_batches(batch_size=4096)
            offset = 0
            try:
                with pa.ipc.new_file(str(directory/(name+'.arrow')),schema) as out:
                    for batch in batches:
                        out.write_batch(batch.select(ids))
                        matrix = batch.column('vector').flatten().to_numpy(zero_copy_only=False).reshape(-1,width)
                        if not np.isfinite(matrix).all():
                            raise ValueError('Non-finite embedding')
                        vectors[offset:offset+len(batch)] = matrix / np.maximum(np.linalg.norm(matrix,axis=1,keepdims=True),1e-12)
                        if name=='photos':
                            texts = batch.column('search_text').to_pylist()
                            db.executemany('INSERT INTO docs(rowid,body) VALUES(?,?)',
                                ((offset+i+1,' '.join(terms(s or '',stem))) for i,s in enumerate(texts)))
                        offset += len(batch)
            finally:
                batches.close()
            vectors.flush()
            del vectors
            if offset != count or version != table.version:
                raise ValueError('The source index changed during export')
            manifest['counts'][name]=count
            print(name,count,flush=True)
        db.execute("INSERT INTO docs(docs) VALUES('optimize')")
        db.commit()
        if db.execute('PRAGMA quick_check').fetchall()!=[('ok',)] or initial!=signature(cat):
            raise ValueError('Invalid or changed snapshot')
    export_browse(cat,directory)
    (directory/'manifest.json').write_text(json.dumps(manifest),encoding='utf-8')
    return manifest


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('snapshot',type=Path)
    args = parser.parse_args()
    with closing(Catalog.open_reader(Settings(data_dir=args.snapshot))) as cat:
        export_snapshot(cat,args.snapshot/'portable')
