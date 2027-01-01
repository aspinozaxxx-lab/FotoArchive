"""Saved selections. Membership follows the asset through edits and a trip to the bin."""
import json
from time import time
from uuid import uuid4


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS collections(
            id TEXT PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE,
            modified REAL NOT NULL, revision INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS collection_items(
            collection_id TEXT NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
            asset_id INTEGER NOT NULL REFERENCES assets(id), PRIMARY KEY(collection_id,asset_id));
        CREATE INDEX IF NOT EXISTS collection_asset ON collection_items(asset_id);
        CREATE TABLE IF NOT EXISTS trash(
            asset_id INTEGER PRIMARY KEY REFERENCES assets(id), token TEXT UNIQUE NOT NULL,
            original TEXT NOT NULL, moved REAL NOT NULL, file_id TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('moving','stored','restoring','purging')));
    ''')


def summary(db, *, excluded=()):
    has_live = db.execute("SELECT 1 FROM sqlite_master WHERE name='live_items'").fetchone()
    live = 'live_items' if has_live else '(SELECT NULL motion_id,NULL photo_id WHERE 0)'
    visible = 'AND a.folder NOT IN (SELECT value FROM json_each(?))' if excluded else ''
    rows = db.execute(f'''SELECT c.id,c.name, count(distinct coalesce(l.photo_id,a.id)) AS total,
            coalesce(sum(a.media_kind='video' AND l.motion_id IS NULL),0) AS videos
        FROM collections c LEFT JOIN collection_items i ON i.collection_id=c.id
        LEFT JOIN assets a ON a.id=i.asset_id AND a.present=1 AND a.metadata_ready=1 {visible}
        LEFT JOIN {live} l ON l.motion_id=a.id
        GROUP BY c.id ORDER BY c.modified DESC,c.name_key''', (json.dumps(excluded),) if excluded else ())
    return dict(collections=[dict(row) for row in rows],
                trash_count=db.execute('SELECT count(*) FROM trash').fetchone()[0])


def edit(db, operation, collection_id='', name='', items=()):
    if operation not in ('create', 'rename', 'delete', 'add', 'remove'):
        raise ValueError('Неизвестная операция с подборкой')
    creating = operation == 'create'
    cid = uuid4().hex if creating else collection_id
    changed = 0
    with db:
        db.execute('BEGIN IMMEDIATE')
        if not creating and not db.execute('SELECT 1 FROM collections WHERE id=?', (cid,)).fetchone():
            raise ValueError('Подборка уже удалена')
        if creating or operation == 'rename':
            name = name.strip()
            if not name or len(name) > 120:
                raise ValueError('Введите название от 1 до 120 символов')
            key = name.casefold()
            if db.execute('SELECT 1 FROM collections WHERE name_key=? AND id<>?', (key,cid)).fetchone():
                raise ValueError('Подборка с таким названием уже есть')
            if creating:
                db.execute('INSERT INTO collections(id,name,name_key,modified) VALUES(?,?,?,?)',
                           (cid,name,key,time()))
            else:
                db.execute('UPDATE collections SET name=?,name_key=? WHERE id=?', (name,key,cid))
        if operation == 'delete':
            db.execute('DELETE FROM collections WHERE id=?', (cid,))
        elif operation in ('create','add','remove') and items:
            unique = set(map(tuple,items))
            db.execute('CREATE TEMP TABLE IF NOT EXISTS selection_ids(asset_id INTEGER PRIMARY KEY,version INTEGER)')
            db.execute('DELETE FROM selection_ids')
            db.executemany('INSERT INTO selection_ids VALUES(?,?)', unique)
            valid = db.execute('''SELECT count(*) FROM selection_ids s CROSS JOIN assets a ON a.id=s.asset_id
                    WHERE a.present=1 AND a.metadata_ready=1 AND s.version=a.version''').fetchone()[0]
            if valid != len(unique):
                raise ValueError('Состав каталога изменился. Выберите файлы заново.')
            if operation == 'remove':
                changed = db.execute('''DELETE FROM collection_items WHERE collection_id=?
                    AND asset_id IN (SELECT asset_id FROM selection_ids)''', (cid,)).rowcount
            else:
                changed = db.execute('''INSERT OR IGNORE INTO collection_items
                    SELECT ?,asset_id FROM selection_ids''', (cid,)).rowcount
            db.execute('DELETE FROM selection_ids')
        if operation != 'delete':
            db.execute('UPDATE collections SET modified=?,revision=revision+? WHERE id=?',
                       (time(),int(bool(changed)),cid))
    return dict(operation=operation, collection_id=cid, changed=changed)


def library_command(catalog, action, command):
    db = catalog.db
    if action == 'trash_list':
        rows = db.execute('''SELECT a.id,a.filename,a.folder,a.size,a.thumbnail,a.version,
            t.original,t.moved,t.token,t.state FROM trash t JOIN assets a ON a.id=t.asset_id
            ORDER BY t.moved DESC''')
        return dict(items=[dict(row) for row in rows])
    result = {}
    if action == 'collection_edit':
        result = edit(db, command['operation'], command.get('collection_id',''),
                      command.get('name',''), command.get('items',()))
    return result | summary(db)
