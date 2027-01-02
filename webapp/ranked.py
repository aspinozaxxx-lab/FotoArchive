"""Compact web search. Keep the relevance stream separate from the full sort.

The portable index is immutable. A result retains IDs and the best video moment,
never image data, EXIF or a SQLite row per frame. One search executor owns it.
"""
from collections import OrderedDict
from time import perf_counter

from fotoarchive.live_photos import decorate, searchable_pairs


def elapsed(start):
    return round((perf_counter() - start) * 1000, 1)


def order_book(cat):
    revision = cat.state('browse_revision')
    saved = getattr(cat, '_search_orders', None)
    if saved and saved[0] == revision:
        return saved[1:]
    versions, dates, names = {}, {}, {}
    for aid, version, date, name in cat.db.execute("""
            SELECT id,version,captured_at,filename FROM assets INDEXED BY web_grid
            WHERE present=1 AND metadata_ready=1 ORDER BY id"""):
        versions[aid] = version
        dates[aid] = date
        names[aid] = name.encode().lower()
    # Stable ties by ID, including NULL dates and SQLite NOCASE (ASCII only).
    oldest = sorted(dates, key=lambda i: (dates[i] is not None, dates[i]))
    orders = dict(oldest=oldest, newest=oldest[::-1], added=list(reversed(versions)),
                  name=sorted(names, key=names.get))
    cat._search_orders = revision, versions, orders
    return versions, orders


def cards(cat, ids, matches, card):
    if not ids:
        return []
    marks = ','.join('?' * len(ids))
    db = cat.db
    rows = {r['id']: dict(r) for r in db.execute(f"""
        SELECT id,version,captured_at,filename,folder,extension,media_kind,width,height,duration_ms
        FROM assets INDEXED BY web_grid WHERE present=1 AND metadata_ready=1 AND id IN ({marks})""", ids)}
    items = [rows[i] for i in ids if i in rows]
    for item in items:
        if item['media_kind'] != 'video':
            continue
        aid = item['id']
        moment = matches[aid]
        sql = ' AND u.id=?' if moment else ''
        args = [aid, item['version']] + ([moment] if moment else [])
        row = db.execute("""SELECT u.timestamp_ms FROM units u JOIN unit_details d ON d.unit_id=u.id
            WHERE u.asset_id=? AND d.file_version=?""" + sql + " ORDER BY u.timestamp_ms LIMIT 1", args).fetchone()
        if row:
            item['timestamp_ms'] = row[0]
    decorate(cat, items)
    return [card(item) for item in items]


class RankedGrid:
    def __init__(self, cat, index, flt, query, vector, exclude):
        self.cat, self.index, self.flt = cat, index, flt
        self.query, self.vector, self.exclude = query, vector, exclude
        self.pairs = searchable_pairs(cat, flt)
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
        marks = ','.join('?' * len(batch))
        current = dict(self.cat.db.execute(f"""SELECT id,version FROM assets INDEXED BY web_grid
            WHERE present=1 AND metadata_ready=1 AND id IN ({marks})""", tuple(batch)))
        for aid, (version, unit) in batch.items():
            if current.get(aid) == version:
                self.stream.append(aid)
                self.best[aid] = unit

    def ordered(self, sort):
        if sort in self.sorted:
            return self.sorted[sort]
        versions, orders = order_book(self.cat)
        if self.complete is None:
            matches = {}
            for aid, version, unit in self.index.chronological(self.vector, self.query, self.flt):
                if aid in self.pairs:
                    aid, version = self.pairs[aid]
                    unit = None
                if aid != self.exclude and versions.get(aid) == version and not matches.get(aid):
                    matches[aid] = unit
            self.complete = matches
        self.sorted[sort] = [i for i in orders[sort] if i in self.complete]
        return self.sorted[sort]

    def page(self, sort, offset, limit, card, timing):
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
            order = self.ordered(sort)
            matches = self.complete
        timing['order_ms'] = elapsed(start)
        start = perf_counter()
        items = cards(self.cat, order[offset:offset+limit], matches, card)
        timing['cards_ms'] = elapsed(start)
        return dict(total=len(order), files=len(order), items=items, offset=offset,
                    more=sort == 'relevance' and not self.done)


def page(lib, flt, query, similar, sort, offset, limit, card, timing):
    cat = lib.open()
    revision = cat.db.execute('SELECT revision FROM collections WHERE id=?',
                              (flt.collection_id,)).fetchone() if flt.collection_id else None
    key = cat.state('browse_revision'), repr(flt), query, similar, revision[0] if revision else None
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
            if lib.encoder is None:
                lib.warm_search()
            vector = lib.encoder.text(query)
        timing['encode_ms'] = elapsed(start)
        start = perf_counter()
        cache[key] = RankedGrid(cat, index, flt, query, vector, similar)
        timing['prepare_ms'] = elapsed(start)
    cache.move_to_end(key)
    current = cache[key]
    if not timing['cached']:
        start = perf_counter()
        current.index._rank(current.vector, query, flt)
        timing['rank_ms'] = elapsed(start)
    return current.page(sort, offset, limit, card, timing)
