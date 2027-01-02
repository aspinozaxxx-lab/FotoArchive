"""Small, ordered ID lists for the web reader of a unified portable catalogue.

The imported desktop snapshot does not change while serving. Keep its narrow
projection in the same catalogue, never another copy of assets or user data.
Search and geographic views still use the full search session.
"""
from collections import OrderedDict
from dataclasses import replace

from fotoarchive.live_photos import decorate, display_sql, links
from .import_stacks import ORDER_HINT


def install(db):
    # The original asset rows also contain potentially huge metadata JSON.
    # This index covers the membership scan AND card reads by primary key.
    db.execute('''CREATE INDEX IF NOT EXISTS web_grid ON assets(
        present,metadata_ready,id,version,captured_at,filename,folder,extension,
        media_kind,width,height,duration_ms,camera,size,thumbnail)''')


def indexed(cat):
    return getattr(cat, 'unified', False) and cat.db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name='web_grid'").fetchone() is not None


def source(cat, alias=''):
    name = 'assets' + (' '+alias if alias else '')
    return name + (' INDEXED BY web_grid' if indexed(cat) else ' NOT INDEXED')


class Grid:
    """One filtered membership. Sorts, media tabs and expansion reuse the IDs."""

    @classmethod
    def select(cls, cat, filters, stacks):
        scope = replace(filters, media_kind='') if stacks else filters
        where, params = display_sql(cat, scope)
        revision = None
        if scope.collection_id:
            row = cat.db.execute('SELECT revision FROM collections WHERE id=?',
                                 (scope.collection_id,)).fetchone()
            revision = row[0] if row else -1
        key = (cat.state('browse_revision'), cat.state('visual_revision', 0),
               revision, where, tuple(params))
        if not hasattr(cat, '_grids'):
            cat._grids = OrderedDict()
        views = cat._grids
        if key not in views:
            # One large unfiltered view plus the most recent other selection.
            if len(views) >= 2:
                views.popitem(last=False)
            views[key] = cls(cat, where, params)
        views.move_to_end(key)
        return views[key]

    def __init__(self, cat, where, params):
        self.cat = cat
        self.videos = set()
        self.keys = {}
        motions = links(cat)
        times, names = {}, {}
        # SQLite NOCASE folds ASCII bytes only. Stable sorts break ties by ID.
        for aid, stamp, filename, kind, key in cat.db.execute(f"""
                SELECT id,captured_at,filename,media_kind,m.stack_key
                FROM assets INDEXED BY web_grid
                LEFT JOIN stack_map m ON m.asset_id=assets.id
                WHERE {where} ORDER BY id""", params):
            times[aid] = stamp
            names[aid] = filename.encode().lower()
            if key is not None:
                self.keys[aid] = key
            if kind == 'video' and aid not in motions:
                self.videos.add(aid)
        dates = sorted(times, key=lambda i: (times[i] is not None, times[i]))
        self.orders = dict(oldest=dates, newest=dates[::-1],
                           added=list(reversed(times)), name=sorted(names, key=names.get))
        self.covers = dict(cat.db.execute('SELECT stack_key,asset_id FROM stack_covers'))
        self.preferred = set(self.covers.values())
        self.layout = None
        self.selection = None

    def arrange(self, sort, stacks, media, expanded):
        order = self.orders[sort]
        layout = sort, stacks
        if self.layout != layout:
            self.groups = {}
            self.base = []
            if stacks:
                for aid in order:
                    key = self.keys.get(aid)
                    if key is None:
                        self.base.append(aid)
                        continue
                    if key not in self.groups:
                        self.groups[key] = []
                        self.base.append(aid)
                    self.groups[key].append(aid)
                # The cover is displayed first, but the stack retains the
                # position of the earliest matching member in this order.
                if self.preferred:
                    for pos, aid in enumerate(self.base):
                        key = self.keys.get(aid)
                        if key is not None:
                            group = self.groups[key]
                            preferred = self.covers.get(key)
                            self.base[pos] = preferred if preferred in group else next(
                                (i for i in group if i in self.preferred), aid)
            else:
                self.base = order
            self.layout = layout
            self.selection = None
        selected = media, frozenset(expanded) if stacks else frozenset()
        if selected == self.selection:
            return
        self.opened = selected[1]
        visible = self.base
        if self.opened:
            visible = []
            for aid in self.base:
                visible.append(aid)
                key = self.keys.get(aid)
                if key in self.opened:
                    visible.extend(i for i in self.groups[key] if i != aid)
        self.files = len(order)
        if media:
            video = media == 'video'
            visible = [i for i in visible if (i in self.videos) == video]
            self.files = len(self.videos) if video else len(order)-len(self.videos)
        self.visible = visible
        self.selection = selected

    def page(self, data, opts, media, offset, limit, card):
        stacks = opts['stacks']
        self.arrange(opts['sort'], stacks, media, opts['expanded'])
        ids = self.visible[offset:offset+limit]
        total = len(self.visible)
        result = dict(total=total, files=self.files, more=False, offset=offset, items=[])
        if not ids:
            return result
        anchors = data.get(ORDER_HINT)
        wanted = set(ids)
        if stacks and anchors is not None:
            wanted.update(self.groups[self.keys[i]][0] for i in ids if i in self.keys)
        marks = ','.join('?'*len(wanted))
        db = self.cat.db
        rows = {row['id']:dict(row) for row in db.execute(f"""
            SELECT id,version,captured_at,filename,folder,extension,media_kind,width,height,duration_ms
            FROM assets INDEXED BY web_grid
            WHERE present=1 AND metadata_ready=1 AND id IN ({marks})""", tuple(wanted))}
        items = [rows[i] for i in ids]
        for item in items:
            aid = item['id']
            if item['media_kind'] == 'video' and data.get('video_moments') is not False:
                unit = db.execute("""SELECT u.timestamp_ms FROM units u JOIN unit_details d ON d.unit_id=u.id
                    WHERE u.asset_id=? AND d.file_version=? ORDER BY u.timestamp_ms LIMIT 1""",
                    (aid, item['version'])).fetchone()
                if unit:
                    item['timestamp_ms'] = unit[0]
            if stacks:
                key = self.keys.get(aid, f'a:{aid}')
                group = self.groups.get(key)
                item.update(stack_key=key, stack_count=len(group) if group else 1,
                            stack_expanded=int(key in self.opened))
                if anchors is not None and group and len(group)>1:
                    anchors[aid] = rows[group[0]]
        decorate(self.cat, items)
        result['items'] = [card(item) for item in items]
        return result
