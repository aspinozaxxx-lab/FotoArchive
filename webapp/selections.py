"""Archive-local selections and reversible library removal."""
from contextlib import closing, nullcontext
import json
import time
import uuid

from fotoarchive.catalog import Catalog
from .import_stacks import BASE, CAPTURE
from . import visibility


def initialize(db):
    db.executescript(f"""
        CREATE TABLE IF NOT EXISTS albums(
          id TEXT PRIMARY KEY, name TEXT NOT NULL, modified REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS album_members(
          album TEXT NOT NULL, asset INTEGER NOT NULL, PRIMARY KEY(album,asset));
        CREATE INDEX IF NOT EXISTS album_assets ON album_members(asset);
        CREATE TABLE IF NOT EXISTS recycled(
          asset INTEGER PRIMARY KEY, version INTEGER NOT NULL, removed REAL NOT NULL,
          ticket TEXT NOT NULL, plan TEXT, purged INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS receipt_counter(singleton INTEGER PRIMARY KEY, high INTEGER NOT NULL);
        INSERT OR IGNORE INTO receipt_counter SELECT 1,coalesce(max(id),0) FROM imports;
        CREATE TRIGGER IF NOT EXISTS advance_receipts AFTER INSERT ON imports BEGIN
          UPDATE receipt_counter SET high=max(high,new.id) WHERE singleton=1;
        END;
        CREATE TRIGGER IF NOT EXISTS forget_import_selection AFTER DELETE ON imports BEGIN
          DELETE FROM album_members WHERE asset={BASE}+2*old.id;
          DELETE FROM recycled WHERE asset={BASE}+2*old.id;
        END;
    """)


def catalogue(cfg, inbox):
    # Private archives may have the exact same receipt IDs as the owner.
    # Never open the owner's snapshot on their behalf.
    return closing(Catalog.open_reader(cfg)) if inbox.archive_id is None else nullcontext(None)


def pairs(data):
    from .library import number
    items = data.get('items')
    if not isinstance(items, list) or not 1 <= len(items) <= 500:
        raise ValueError('selection')
    result = {}
    for pair in items:
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError('selection')
        asset, version = map(number, pair)
        if result.setdefault(asset, version) != version:
            raise ValueError('version')
    return result


def cards(db, cat, ids):
    """Resolve the current version and display metadata in two bounded queries."""
    known = {}
    old = [i for i in ids if i < BASE]
    if cat and old:
        for row in cat.db.execute("""SELECT id,version,filename,folder,media_kind,captured_at
                FROM assets WHERE present=1 AND metadata_ready=1
                AND id IN (SELECT value FROM json_each(?))
                AND id NOT IN (SELECT asset_id FROM trash)""", (json.dumps(old),)):
            known[row['id']] = dict(row)
        for i,v in db.execute('SELECT asset,version FROM recycled WHERE purged=1 AND asset IN (SELECT value FROM json_each(?))',
                              (json.dumps(old),)):
            if i in known and known[i]['version']==v:
                del known[i]
    receipts = [(i-BASE)//2 for i in ids if i > BASE and not i%2]
    if receipts:
        for row, stamp in db.execute(f"""SELECT item,{CAPTURE} FROM imports WHERE item IS NOT NULL
                    AND id IN (SELECT value FROM json_each(?))""", (json.dumps(receipts),)):
            item = json.loads(row)
            item.update(captured_at=stamp or None)
            known[item['id']] = item
    return known


def names(db, cat):
    result = {}
    if cat:
        for cid, name, changed in cat.db.execute('SELECT id,name,modified FROM collections'):
            result[cid] = name, changed
    for cid, name, changed in db.execute('SELECT id,name,modified FROM albums'):
        result[cid] = name, changed
    return result


def member_ids(db, cat, cid):
    ids = {}
    if cat:
        ids.update((i, None) for i, in cat.db.execute(
            'SELECT asset_id FROM collection_items WHERE collection_id=? ORDER BY rowid', (cid,)))
    ids.update((i, None) for i, in db.execute(
        'SELECT asset FROM album_members WHERE album=? ORDER BY rowid', (cid,)))
    return ids


def visible_members(db, cat, cid, hidden, removed):
    members = member_ids(db, cat, cid)
    items = cards(db, cat, members)
    return [items[i] for i in members if i in items and removed.get(i) != items[i]['version']
            and hidden.isdisjoint(visibility.ancestors(items[i]['folder']))]


def summary(inbox, cat):
    with closing(inbox._open()) as db:
        db.execute('BEGIN')
        hidden = visibility.rules(db)
        removed = dict(db.execute('SELECT asset,version FROM recycled'))
        albums = names(db, cat)
        result = []
        for cid in sorted(albums, key=lambda k: -albums[k][1]):
            items = visible_members(db, cat, cid, hidden, removed)
            result.append(dict(id=cid, name=albums[cid][0], total=len(items),
                               videos=sum(a['media_kind']=='video' for a in items)))
        return result


def collect(cfg, inbox, data):
    from .library import string
    cid, name = string(data, 'id', 64), string(data, 'name', 120)
    wanted = pairs(data)
    creating = not cid
    with catalogue(cfg, inbox) as cat:
        with closing(inbox._open()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            albums = names(db, cat)
            if creating:
                if not name or any(label.casefold()==name.casefold() for label,_ in albums.values()):
                    raise ValueError('album name')
                cid = uuid.uuid4().hex
            elif cid in albums:
                name = albums[cid][0]
            else:
                raise FileNotFoundError
            items = cards(db, cat, wanted)
            hidden = visibility.rules(db)
            removed = dict(db.execute('SELECT asset,version FROM recycled'))
            for i, v in wanted.items():
                if (i not in items or items[i]['version']!=v or removed.get(i)==v
                        or not hidden.isdisjoint(visibility.ancestors(items[i]['folder']))):
                    raise ValueError('stale selection')
            existing = member_ids(db, cat, cid)
            db.execute('INSERT OR REPLACE INTO albums VALUES(?,?,?)', (cid, name, time.time()))
            changed = db.executemany('INSERT INTO album_members VALUES(?,?)',
                                     ((cid, i) for i in wanted if i not in existing)).rowcount
            db.execute('UPDATE burst_state SET revision=revision+1')
        return dict(operation='create' if creating else 'add', collection_id=cid,
                    changed=changed, collections=summary(inbox, cat))


def trash(cfg, inbox, data):
    from .library import number
    op = data.get('op')
    if op=='purge':
        from .erasure import purge
        return purge(cfg,inbox,data)
    with catalogue(cfg, inbox) as cat, closing(inbox._open()) as db, db:
        if op == 'list':
            start = number(data.get('offset',0), 0, 10000000)
            limit = number(data.get('limit',100), 1, 500)
            db.execute('BEGIN')
            total = db.execute('SELECT count(*) FROM recycled WHERE purged=0').fetchone()[0]
            rows = db.execute('''SELECT asset,version,ticket,plan IS NOT NULL FROM recycled
                               WHERE purged=0 ORDER BY removed DESC,asset DESC LIMIT ? OFFSET ?''',
                              (limit,start)).fetchall()
            known = cards(db, cat, [r[0] for r in rows])
            if cat:
                from fotoarchive.live_photos import decorate
                decorate(cat, [a for a in known.values() if a['id'] < BASE])
            items = [known[i] | dict(trash_ticket=ticket,purge_pending=bool(pending))
                     for i,v,ticket,pending in rows if i in known and known[i]['version']==v]
            for item in items:
                item.pop('live_path',None)
            return dict(items=items, total=total, files=total, offset=start, more=start+limit<total)
        if op not in ('remove','restore'):
            raise ValueError('trash operation')
        wanted = pairs(data)
        db.execute('BEGIN IMMEDIATE')
        items = cards(db, cat, wanted)
        if any(i not in items or items[i]['version']!=v for i,v in wanted.items()):
            raise ValueError('stale selection')
        if db.execute('SELECT 1 FROM recycled WHERE plan IS NOT NULL AND asset IN (SELECT value FROM json_each(?))',
                      (json.dumps(list(wanted)),)).fetchone():
            raise ValueError('purge in progress')
        if op == 'remove':
            stamp = time.time()
            changed = db.executemany('''INSERT INTO recycled(asset,version,removed,ticket) VALUES(?,?,?,?)
                ON CONFLICT(asset) DO UPDATE SET version=excluded.version,removed=excluded.removed,
                ticket=excluded.ticket,purged=0 WHERE version<>excluded.version''',
                ((i,v,stamp,uuid.uuid4().hex) for i,v in wanted.items())).rowcount
        else:
            changed = db.executemany('DELETE FROM recycled WHERE asset=? AND version=? AND purged=0', wanted.items()).rowcount
        if changed:
            db.execute('UPDATE burst_state SET revision=revision+1')
        return dict(changed=changed)


def imported_where(cid, where, args):
    where += f' AND NOT EXISTS(SELECT 1 FROM recycled WHERE asset={BASE}+2*imports.id AND version=1)'
    if cid:
        where += f' AND {BASE}+2*imports.id IN (SELECT asset FROM album_members WHERE album=?)'
        args.append(cid)
    return where
