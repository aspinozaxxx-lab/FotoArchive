"""Compact web search. Keep the relevance stream separate from the full sort.

The portable index is immutable. One search executor shares the narrow grid
projection across queries, never image data, EXIF or a SQLite row per frame.
"""
from collections import OrderedDict
from time import perf_counter

from fotoarchive.live_photos import links, searchable_pairs


def elapsed(start):
    return round((perf_counter() - start) * 1000, 1)


def order_book(cat):
    revision = cat.state('browse_revision')
    saved = getattr(cat, '_search_orders', None)
    if saved and saved[0] == revision:
        return saved[1:]
    rows, versions, dates, names = {}, {}, {}, {}
    for row in cat.db.execute("""
            SELECT id,version,captured_at,filename,folder,extension,media_kind,width,height,duration_ms
            FROM assets INDEXED BY web_grid
            WHERE present=1 AND metadata_ready=1 ORDER BY id"""):
        aid, version, date, name = row[:4]
        rows[aid] = row
        versions[aid] = version
        dates[aid] = date
        names[aid] = name.encode().lower()
    # Stable ties by ID, including NULL dates and SQLite NOCASE (ASCII only).
    oldest = sorted(dates, key=lambda i: (dates[i] is not None, dates[i]))
    orders = dict(oldest=oldest, newest=oldest[::-1], added=list(reversed(versions)),
                  name=sorted(names, key=names.get))
    motions = [(m, p) for m, p in sorted(links(cat).items())
               if m in rows and rows[m]['media_kind'] == 'video']
    cat._search_orders = revision, versions, orders, rows, motions
    return cat._search_orders[1:]


def cards(cat, ids, matches, card, moments):
    if not ids:
        return []
    db = cat.db
    versions, _, rows, motions = order_book(cat)
    items = [dict(rows[i]) for i in ids if i in rows]
    for item in items:
        if not moments or item['media_kind'] != 'video':
            continue
        aid = item['id']
        moment = matches[aid]
        sql = ' AND u.id=?' if moment else ''
        args = [aid, item['version']] + ([moment] if moment else [])
        row = db.execute("""SELECT u.timestamp_ms FROM units u JOIN unit_details d ON d.unit_id=u.id
            WHERE u.asset_id=? AND d.file_version=?""" + sql + " ORDER BY u.timestamp_ms LIMIT 1", args).fetchone()
        if row:
            item['timestamp_ms'] = row[0]
    by_id = {item['id']: item for item in items}
    for motion, photo in motions:
        asset = by_id.get(photo) or by_id.get(motion)
        if asset and not asset.get('live_id'):
            asset.update(live_id=motion, live_version=versions[motion], media_kind='photo')
    return [card(item) for item in items]


class RankedGrid:
    def __init__(self, cat, index, flt, query, vector, exclude, scope):
        self.cat, self.index, self.flt = cat, index, flt
        self.query, self.vector, self.exclude = query, vector, exclude
        self.scope = scope
        if getattr(cat, '_pair_scope', None) != scope:
            cat._pair_values = searchable_pairs(cat, flt)
            cat._pair_scope = scope
        self.pairs = cat._pair_values
        self.stream, self.best = [], {}
        self.cursor, self.done = 0, False
        self.complete, self.sorted = None, {}

    def batch(self):
        rows = self.index.candidates(self.vector, self.query, self.flt,
                                     limit=200, offset=self.cursor, merge_all=True)
        self.cursor += 200
        if not rows:
            self.done = True
            return
        batch = {}
        for row in rows:
            aid, version, unit = row['id'], row['version'], row.get('unit_id')
            if aid in self.pairs:
                aid, version = self.pairs[aid]
                unit = None
            if aid != self.exclude and aid not in self.best:
                batch.setdefault(aid, (version, unit))
        if not batch:
            return
        current = order_book(self.cat)[0]
        for aid, (version, unit) in batch.items():
            if current.get(aid) == version:
                self.stream.append(aid)
                self.best[aid] = unit

    def membership(self, versions):
        # A chronological view includes the same eligible vector IDs for every
        # query in this scope. Words only change extra filename matches.
        key = self.scope, bool(self.query)
        saved = getattr(self.cat, '_vector_members', None)
        if saved and saved[0] == key:
            return saved[1]
        ids = set()
        for name, order in self.index._rank(self.vector, self.query, self.flt).items():
            if name == 'text':
                continue
            table = self.index.tables[name]
            asset_ids = table.ids
            file_versions = table.rows['version'].to_numpy()
            if len(order) != len(asset_ids):
                asset_ids, file_versions = asset_ids[order], file_versions[order]
            for aid, version in zip(asset_ids.tolist(), file_versions.tolist()):
                aid, version = self.pairs.get(aid, (aid, version))
                if versions.get(aid) == version:
                    ids.add(aid)
        self.cat._vector_members = key, ids
        return ids

    def ordered(self, sort, moments):
        versions, orders, _, _ = order_book(self.cat)
        if not moments and self.complete is None:
            if sort not in self.sorted:
                matches = self.membership(versions)
                extras = set()
                if self.query:
                    for aid, version, _ in self.index._names(self.query, self.flt):
                        aid, version = self.pairs.get(aid, (aid, version))
                        if versions.get(aid) == version and aid not in matches:
                            extras.add(aid)
                self.sorted[sort] = [i for i in orders[sort] if i != self.exclude
                                     and (i in matches or i in extras)]
            return self.sorted[sort]
        if self.complete is None:
            matches = {}
            for aid, version, unit in self.index.chronological(self.vector, self.query, self.flt):
                if aid in self.pairs:
                    aid, version = self.pairs[aid]
                    unit = None
                if aid != self.exclude and versions.get(aid) == version and not matches.get(aid):
                    matches[aid] = unit
            self.complete = matches
        if sort not in self.sorted:
            self.sorted[sort] = [i for i in orders[sort] if i in self.complete]
        return self.sorted[sort]

    def page(self, sort, offset, limit, card, timing, moments):
        start = perf_counter()
        if sort == 'relevance':
            if not self.cursor:
                self.batch()
            for _ in range(4):
                if self.done or len(self.stream) >= offset + limit:
                    break
                self.batch()
            order, matches = self.stream, self.best
        else:
            order = self.ordered(sort, moments)
            matches = self.complete
        timing['order_ms'] = elapsed(start)
        start = perf_counter()
        items = cards(self.cat, order[offset:offset+limit], matches, card, moments)
        timing['cards_ms'] = elapsed(start)
        return dict(total=len(order), files=len(order), items=items, offset=offset,
                    more=sort == 'relevance' and not self.done)


def page(lib, flt, query, similar, sort, offset, limit, card, timing, *, moments=True):
    cat = lib.open()
    revision = cat.db.execute('SELECT revision FROM collections WHERE id=?',
                              (flt.collection_id,)).fetchone() if flt.collection_id else None
    scope = cat.state('browse_revision'), repr(flt), revision[0] if revision else None
    key = scope, query, similar
    if not hasattr(cat, '_ranked_grids'):
        cat._ranked_grids = OrderedDict()
    cache = cat._ranked_grids
    timing['cached'] = key in cache
    if key not in cache:
        if len(cache) >= 2:
            cache.popitem(last=False)
        start = perf_counter()
        index = lib.search_index()
        if similar:
            vector = cat.vector(similar)
            if vector is None:
                raise ValueError('embedding')
        else:
            vector = lib.text_vector(query)
        timing['encode_ms'] = elapsed(start)
        start = perf_counter()
        cache[key] = RankedGrid(cat, index, flt, query, vector, similar, scope)
        timing['prepare_ms'] = elapsed(start)
    cache.move_to_end(key)
    current = cache[key]
    if not timing['cached']:
        start = perf_counter()
        current.index._rank(current.vector, query, flt)
        timing['rank_ms'] = elapsed(start)
    return current.page(sort, offset, limit, card, timing, moments)
