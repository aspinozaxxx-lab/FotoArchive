"""Per-vault burst membership. Originals, receipts and the legacy index stay intact."""
from array import array
from itertools import groupby
import json
import math
import zlib

from fotoarchive.config import EMBED_VERSION
from fotoarchive.presentation import version_folder
from fotoarchive.visual_stacks import MAX_GAP, MIN_SIMILARITY

BASE = 10**12
CAPTURE = "coalesce(nullif(json_extract(item,'$.captured_at'),''),json_extract(spec,'$.captured_at'),'')"
SECONDS = 5
RULE = f'1:{SECONDS}:{MAX_GAP}:{MIN_SIMILARITY}:{EMBED_VERSION}'
# A private in-process sort hint, stripped before serializing a mixed page.
ORDER_HINT = object()


def _vector(db, moment):
    # Use one current embedding per instant, preferring JPEG, as in visual_groups.
    for index, _, _, _, _, _ in sorted(moment, key=lambda r: not r[4]):
        row = db.execute("""SELECT value FROM analysis WHERE stage='embedding' AND asset=?
            AND version=1 AND model=? AND offset_ms=0 AND state='done'""",
                         (BASE+2*index, EMBED_VERSION)).fetchone()
        if not row or not row[0]:
            continue
        try:
            values = json.loads(zlib.decompress(row[0]))
            if not isinstance(values, list) or not values:
                continue
            norm = math.hypot(*values)
            if norm and math.isfinite(norm):
                return [v/norm for v in values]
        except (ValueError, TypeError, OverflowError, zlib.error):
            continue
    return None


def _assign(db, rows):
    """Rows are ordered by directory, camera, capture second and receipt id."""
    changes = []
    for _, stream in groupby(rows, lambda r: (r[1], r[2])):
        previous = None
        previous_vector = None
        members = []

        def flush():
            if members:
                leader = min(index for index, old in members)
                changes.extend((leader, index) for index, old in members if leader != old)
                members.clear()

        for stamp, items in groupby(stream, lambda r: r[3]):
            moment = list(items)
            vector = None
            if previous is not None and stamp-last > SECONDS:
                join = False
                if stamp-last <= MAX_GAP:
                    left = previous_vector or _vector(db, previous)
                    if left:
                        vector = _vector(db, moment)
                        join = bool(vector and len(left) == len(vector)
                                    and math.fsum(a*b for a,b in zip(left,vector)) >= MIN_SIMILARITY)
                if not join:
                    flush()
            members.extend((r[0],r[5]) for r in moment)
            last, previous, previous_vector = stamp, moment, vector
        flush()
    if changes:
        db.executemany('UPDATE burst_photos SET leader=? WHERE receipt=?', changes)
    return bool(changes)


def _insert(db, index=None):
    db.create_function('burst_folder', 1, version_folder, deterministic=True)
    condition = ' AND id=?' if index is not None else ''
    db.execute(f"""INSERT INTO burst_photos
        SELECT id,burst_folder(coalesce(json_extract(item,'$.folder'),'')),coalesce(json_extract(item,'$.camera'),''),
               cast(strftime('%s',{CAPTURE}) AS INTEGER),
               coalesce(lower(json_extract(item,'$.extension')) IN ('.jpg','.jpeg'),0),id
        FROM imports WHERE item IS NOT NULL AND json_extract(item,'$.media_kind')='photo'
        AND strftime('%s',{CAPTURE}) IS NOT NULL {condition}""", () if index is None else (index,))


def initialize(db):
    """One transactional backfill on first use, including pre-existing GPU results."""
    db.execute('BEGIN IMMEDIATE')
    with db:
        db.execute('CREATE TABLE IF NOT EXISTS burst_state(rule TEXT NOT NULL, revision INTEGER NOT NULL)')
        # Older recovery tools can replace receipt metadata directly. Keep a
        # transactional work list for those edits, without watching chunk writes.
        db.execute('CREATE TABLE IF NOT EXISTS burst_changes(receipt INTEGER PRIMARY KEY)')
        for event, ref, condition in (
                ('INSERT','new','new.item IS NOT NULL'),
                ('DELETE','old','old.item IS NOT NULL'),
                ('UPDATE OF item,spec','new','old.item IS NOT NULL OR new.item IS NOT NULL')):
            db.execute(f'''CREATE TRIGGER IF NOT EXISTS burst_{event.split()[0]} AFTER {event} ON imports
                WHEN {condition} BEGIN
                INSERT OR IGNORE INTO burst_changes VALUES({ref}.id);
                END''')
        state = db.execute('SELECT rule FROM burst_state').fetchone()
        if state and state[0] == RULE:
            return
        db.execute('''CREATE TABLE IF NOT EXISTS burst_photos(
            receipt INTEGER PRIMARY KEY, directory TEXT NOT NULL, camera TEXT NOT NULL,
            stamp INTEGER NOT NULL, jpeg INTEGER NOT NULL, leader INTEGER NOT NULL)''')
        db.execute('CREATE INDEX IF NOT EXISTS burst_order ON burst_photos(directory,camera,stamp,receipt)')
        db.execute('DELETE FROM burst_photos')
        _insert(db)
        _assign(db, db.execute('SELECT * FROM burst_photos ORDER BY directory,camera,stamp,receipt'))
        db.execute('DELETE FROM burst_changes')
        db.execute('DELETE FROM burst_state')
        db.execute('INSERT INTO burst_state VALUES(?,1)', (RULE,))


def _around(db, location):
    # A gap over MAX_GAP breaks any possible chain. Stop both indexed walks
    # there, including after deletion or insertion between two former neighbours.
    directory, camera, stamp = location

    def side(test, order):
        prev = stamp
        for row in db.execute(f'''SELECT * FROM burst_photos WHERE directory=? AND camera=? AND stamp{test}?
                ORDER BY stamp {order},receipt {order}''', (directory,camera,stamp)):
            if abs(prev-row[3]) > MAX_GAP:
                break
            prev = row[3]
            yield row

    rows = list(side('<', 'DESC'))
    rows.reverse()
    rows.extend(side('>=', 'ASC'))
    return _assign(db, rows)


def _location(db, index):
    return db.execute('SELECT directory,camera,stamp FROM burst_photos WHERE receipt=?',(index,)).fetchone()


def publish(db, index):
    """Called inside the same transaction that publishes/replaces an import."""
    old = _location(db, index)
    if old:
        db.execute('DELETE FROM burst_photos WHERE receipt=?', (index,))
    _insert(db, index)
    location = _location(db, index)
    if old and old != location:
        _around(db, old)
    if location:
        _around(db, location)
    db.execute('UPDATE burst_state SET revision=revision+1')
    db.execute('DELETE FROM burst_changes WHERE receipt=?',(index,))


def repair(db):
    if db.execute('SELECT 1 FROM burst_changes LIMIT 1').fetchone():
        db.execute('BEGIN IMMEDIATE')
        with db:
            for index, in db.execute('SELECT receipt FROM burst_changes').fetchall():
                publish(db,index)


def analyzed(db, job):
    stage, aid, version, model, offset = job
    if stage != 'embedding' or aid < BASE or version != 1 or model != EMBED_VERSION or offset:
        return
    location = _location(db, (aid-BASE)//2)
    if location and _around(db, location):
        db.execute('UPDATE burst_state SET revision=revision+1')


class View:
    """One compact index of ordered ids per vault. Fetch JSON only for a requested page."""
    def __init__(self, db, key, where, params, order, grouping=True):
        self.key = key
        self.ids = array('q')
        self.groups = {}
        self.files = 0
        # A mixed page uses binary partitioning. Reuse an ordered list for
        # flat pages too, rather than re-sorting JSON for every comparison.
        join = 'LEFT JOIN burst_photos b ON b.receipt=id' if grouping else ''
        leader_sql = 'b.leader' if grouping else 'NULL'
        # The first matching member is the cover in the requested sort order.
        # Apply visibility and filters before counting or picking covers.
        for index, leader in db.execute(f"""SELECT id,{leader_sql} FROM imports
                {join} WHERE {where} ORDER BY {order}""", params):
            self.files += 1
            if leader is not None:
                group = self.groups.setdefault(leader, [])
                group.append(index)
                if len(group) > 1:
                    continue
            self.ids.append(index)
        self.groups = {k:v for k,v in self.groups.items() if len(v)>1}
        self.members = {i:k for k,ids in self.groups.items() for i in ids}
        self.expanded = frozenset()
        self.visible = self.ids

    def expand(self, keys):
        expanded = frozenset(k for k in keys if k.startswith('i:'))
        if self.expanded == expanded:
            return self.visible, expanded
        visible = self.ids
        if expanded:
            visible = array('q')
            for index in self.ids:
                leader = self.members.get(index)
                if leader is not None and f'i:{leader}' in expanded:
                    visible.extend(self.groups[leader])
                else:
                    visible.append(index)
        self.visible, self.expanded = visible, expanded
        return visible, expanded

    def page(self, db, card, start, amount, visible, expanded, anchors):
        ids = visible[start:start+amount]
        if not ids:
            return []
        wanted = set(ids)
        wanted.update(self.groups[self.members[i]][0] for i in ids if i in self.members)
        marks = ','.join('?' for _ in wanted)
        source = {r[2]:card(r) for r in db.execute(
            f'SELECT item,{CAPTURE},id FROM imports WHERE id IN ({marks})',tuple(wanted))}
        result = []
        for index in ids:
            item = source[index]
            leader = self.members.get(index)
            if leader is not None:
                group = self.groups[leader]
                key = f'i:{leader}'
                item.update(stack_key=key,stack_count=len(group),stack_expanded=key in expanded)
                if index != group[0]:
                    anchors[item['id']] = source[group[0]]
            result.append(item)
        return result
