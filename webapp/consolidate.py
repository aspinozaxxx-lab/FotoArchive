"""Offline upgrade of *staged copies*, never called by an HTTP handler.

The destination is a SQLite backup of the catalogue (an empty database for
an imports-only account). Source databases are attached read-only. Keep the
originals until the staged library and the post-switch checks have passed.
"""
from contextlib import closing
import sqlite3


INCOMING = {'imports','preview_jobs','processing_flags','analysis','gpu_inputs','disk_files','disk_retries',
            'hidden_folders','burst_state','burst_changes','burst_photos','archive_identity',
            'albums','album_members','recycled','receipt_counter','folder_batches'}


def attach(db, name, path):
    uri = path.resolve(strict=True).as_uri()+'?mode=ro'
    db.execute(f'ATTACH DATABASE ? AS {name}',(uri,))


def table_names(db, source):
    return {r[0] for r in db.execute(f"""SELECT name FROM {source}.sqlite_master
             WHERE type='table' AND name NOT LIKE 'sqlite_%'""")}


def copy_imports(db, refresh):
    names = table_names(db,'incoming')
    if not {'imports','disk_files','analysis'}<=names or names-INCOMING:
        raise ValueError('unknown incoming schema')
    existing = table_names(db,'main')
    if ('assets' in existing)==('archive_identity' in names):
        raise ValueError('wrong archive role')
    if refresh:
        if 'archive_schema' not in existing:
            raise ValueError('not staged')
        if 'archive_identity' in names:
            if db.execute('SELECT * FROM main.archive_identity EXCEPT SELECT * FROM incoming.archive_identity').fetchall():
                raise ValueError('different archive')
        for name in sorted(existing & INCOMING):
            db.execute(f'DROP TABLE main."{name}"')
    elif existing & names:
        raise ValueError('already contains imports')
    schema = db.execute("""SELECT type,tbl_name,sql FROM incoming.sqlite_master
        WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY CASE type
        WHEN 'table' THEN 0 WHEN 'index' THEN 1 ELSE 2 END""").fetchall()
    for kind,name,sql in schema:
        if name not in names or kind not in ('table','index','trigger'):
            raise ValueError('unexpected schema')
        db.execute(sql)
        if kind=='table':
            db.execute(f'INSERT INTO main."{name}" SELECT * FROM incoming."{name}"')
    check = {}
    for name in sorted(names):
        counts = [db.execute(f'SELECT count(*) FROM {source}."{name}"').fetchone()[0]
                  for source in ('main','incoming')]
        if counts[0]!=counts[1]:
            raise ValueError('count mismatch')
        check[name] = counts[0]
    return check


def copy_indexes(db):
    if db.execute('SELECT count(*) FROM assets').fetchone()!=db.execute('SELECT count(*) FROM browse.assets').fetchone():
        raise ValueError('different source catalogue')
    if db.execute('''SELECT 1 FROM browse.assets b LEFT JOIN main.assets a ON a.id=b.id
                      WHERE a.id IS NULL OR a.version<>b.version OR a.relative_path<>b.relative_path
                      OR a.size<>b.size OR a.content_hash IS NOT b.content_hash LIMIT 1''').fetchone():
        raise ValueError('source content differs')
    db.execute('CREATE TABLE main.snapshot_info AS SELECT * FROM browse.snapshot_info')
    db.execute('CREATE TABLE main.live_cache(motion_id INTEGER PRIMARY KEY,photo_id INTEGER)')
    db.execute('INSERT INTO main.live_cache SELECT * FROM browse.live_items')
    db.execute('CREATE TABLE main.stack_map(asset_id INTEGER PRIMARY KEY,stack_key TEXT NOT NULL)')
    db.execute('INSERT INTO main.stack_map SELECT * FROM stacks.stack_map')
    db.execute('CREATE INDEX main.stack_map_key ON stack_map(stack_key)')
    # docs is a contentless FTS5 index. Its rows cannot be recreated with
    # SELECT body, so preserve its shadow tables and verify with FTS5 itself.
    db.execute("CREATE VIRTUAL TABLE main.docs USING fts5(body,content='')")
    tables = {'docs_data','docs_idx','docs_docsize','docs_config'}
    if table_names(db,'search')!=tables|{'docs'}:
        raise ValueError('unexpected search schema')
    for table in sorted(tables):
        db.execute(f'DELETE FROM main.{table}')
        db.execute(f'INSERT INTO main.{table} SELECT * FROM search.{table}')


def assemble(destination, incoming, indexes=None, *, refresh=False):
    if destination.is_symlink() or destination.resolve()==incoming.resolve():
        raise ValueError('staging path')
    if not destination.is_file() and (indexes is not None or refresh):
        raise ValueError('staged catalogue backup required')
    with closing(sqlite3.connect(destination.resolve().as_uri()+'?mode=rwc',uri=True,timeout=15)) as db:
        db.execute('PRAGMA cache_size=-81920')
        db.execute('PRAGMA temp_store=MEMORY')
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA synchronous=NORMAL')
        attach(db,'incoming',incoming)
        if indexes is not None and not refresh:
            for name,filename in [('browse','browse'),('stacks','stacks'),('search','text')]:
                attach(db,name,indexes/(filename+'.sqlite3'))
        with db:
            db.execute('BEGIN')
            if indexes is not None and not refresh:
                copy_indexes(db)
            counts = copy_imports(db, refresh)
            if not refresh:
                db.execute('CREATE TABLE archive_schema(version INTEGER PRIMARY KEY)')
                db.execute('INSERT INTO archive_schema VALUES (2)')
        if db.execute('PRAGMA main.wal_checkpoint(TRUNCATE)').fetchone()[0]:
            raise RuntimeError('busy staged database')
    with closing(sqlite3.connect(destination)) as db, db:
        if not refresh and 'docs' in table_names(db,'main'):
            db.execute("INSERT INTO docs(docs) VALUES('integrity-check')")
        if not refresh and db.execute('PRAGMA quick_check').fetchall()!=[('ok',)]:
            raise ValueError('failed database verification')
        if db.execute('SELECT version FROM archive_schema').fetchall()!=[(2,)]:
            raise ValueError('missing archive schema')
    return counts
