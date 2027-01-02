"""Navigation for a user's incoming originals, optionally combined with the owner's catalogue."""
from collections import Counter
from contextlib import closing
import json

from .library import filters
from .phone import CAPTURE
from . import grid, visibility, selections


def original_totals(cat, gone):
    # One cache per read connection, never shared between archives. Moving to
    # the bin keeps the originals. A completed purge changes the cache key.
    key = cat.state('browse_revision'), tuple(gone)
    if getattr(cat, '_totals_key', None) != key:
        row = cat.db.execute(f"""
            WITH removed AS MATERIALIZED (
                SELECT json_extract(value,'$[0]') asset,json_extract(value,'$[1]') version
                FROM json_each(?))
            SELECT count(*), coalesce(sum(a.size),0),
                count(*) FILTER (WHERE a.media_kind='video'
                    AND a.id NOT IN (SELECT motion_id FROM live_items)),
                count(*) FILTER (WHERE a.id IN (SELECT motion_id FROM live_items
                    WHERE photo_id IS NOT NULL))
            FROM {grid.source(cat,'a')} LEFT JOIN removed r ON r.asset=a.id AND r.version=a.version
            WHERE a.present=1 AND r.asset IS NULL
            AND NOT EXISTS (SELECT 1 FROM trash WHERE asset_id=a.id)
        """,(json.dumps(gone),)).fetchone()
        cat._original_totals = tuple(row)
        cat._totals_key = key
    return cat._original_totals


def status(inbox, library, *, archive=False):
    result = library.status() if library else {}
    gone = []
    if library and inbox.database.is_file():
        with closing(inbox._open()) as changes:
            gone = [tuple(row) for row in changes.execute('SELECT asset,version FROM recycled WHERE purged=1 ORDER BY asset')]
        for field in ('total','metadata'):
            if field in result:
                result[field] = max(0,result[field]-len(gone))
    if archive:
        # Count before grouping into stacks. A Live Photo occupies two files.
        result.update(photos=0, videos=0, original_files=0, original_bytes=0)
        if library:
            files, size, videos, paired = original_totals(library.open(), gone)
            result.update(photos=files-videos-paired, videos=videos,
                          original_files=files, original_bytes=size)
    if inbox.database.is_file():
        with closing(inbox._open()) as db:
            if archive:
                total, videos, paired, size = db.execute("""
                    SELECT count(*), count(*) FILTER (WHERE json_extract(item,'$.media_kind')='video'),
                        count(json_extract(spec,'$.parts.motion.size')),
                        coalesce(sum(json_extract(spec,'$.parts.main.size')
                            + coalesce(json_extract(spec,'$.parts.motion.size'),0)),0)
                    FROM imports INDEXED BY receipt_sizes WHERE item IS NOT NULL
                """).fetchone()
                result['photos'] += total-videos
                result['videos'] += videos
                result['original_files'] += total+paired
                result['original_bytes'] += size
            else:
                total = db.execute('SELECT count(*) FROM imports WHERE item IS NOT NULL').fetchone()[0]
        for field in ('total', 'metadata'):
            result[field] = result.get(field, 0) + total
    return result


def navigation(inbox, library, data=None):
    full = data is None
    data = data or {}
    flt = filters(data)
    if flt.date_from and flt.date_to and flt.date_from > flt.date_to:
        raise ValueError('date range')
    hidden = visibility.snapshot(inbox)
    if library:
        result = library.navigation(hidden) if full else library.counts(data,hidden)
    else:
        result = dict(folders=[], dates=[], media={})
        if full:
            result.update(people=[], collections=selections.summary(inbox,None), formats=[], bounds=[None, None], cameras=[], status={})
    if (not inbox.database.is_file() or flt.geo_bounds or flt.place or flt.has_gps):
        return result
    folders = Counter(dict(result['folders']))
    dates = Counter({m['month']: m['count'] for m in result['dates']})
    media = Counter(result['media'])
    parent = flt.folder.strip('/')
    where, args = ['item IS NOT NULL'], []
    for field in ('camera', 'extension'):
        if value := getattr(flt, field):
            where.append(f"json_extract(item,'$.{field}')=?")
            args.append(value)
    with closing(inbox._open()) as db:
        db.execute('BEGIN')
        visible = selections.imported_where('', visibility.import_clause(db,hidden), [])
        condition = selections.imported_where(flt.collection_id,' AND '.join(where),args)
        sql = f"""SELECT json_extract(item,'$.folder'),json_extract(item,'$.media_kind'),
                  substr({CAPTURE},1,10),count(*) FROM imports WHERE {condition}{visibility.import_clause(db,hidden)}
                  GROUP BY 1,2,3"""
        for folder, kind, day, count in db.execute(sql, args):
            in_folder = not parent or folder == parent or folder.startswith(parent+'/')
            in_type = not flt.media_kind or kind == flt.media_kind
            if in_folder and in_type:
                dates[day[:7] or None] += count
            if flt.unknown_date:
                if day:
                    continue
            elif (flt.date_from and day < flt.date_from) or (flt.date_to and (not day or day > flt.date_to)):
                continue
            if in_folder:
                media[kind] += count
            if in_type:
                folders[folder] += count
        if full:
            for field, key in [('camera','cameras'), ('extension','formats')]:
                rows = db.execute(f"SELECT DISTINCT json_extract(item,'$.{field}') FROM imports WHERE item IS NOT NULL"+visible)
                result[key] = sorted(set(result[key]) | {r[0] for r in rows if r[0]})
            bounds = db.execute(f"""SELECT min(nullif(substr({CAPTURE},1,10),'')),
                max(nullif(substr({CAPTURE},1,10),'')) FROM imports WHERE item IS NOT NULL"""+visible).fetchone()
            days = [d for d in [*result['bounds'], *bounds] if d]
            if days:
                result['bounds'] = [min(days), max(days)]
            result['status'] = status(inbox, library)
    return result | dict(folders=sorted(folders.items()), media=dict(media),
                         dates=[dict(month=d, count=dates[d]) for d in sorted(dates, key=lambda x:x or '')])
