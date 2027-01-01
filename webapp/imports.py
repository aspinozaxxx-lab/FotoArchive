"""Navigation for a user's incoming originals, optionally combined with the owner's catalogue."""
from collections import Counter
from contextlib import closing

from .library import filters
from .phone import CAPTURE


def status(inbox, library):
    result = library.status() if library else {}
    if inbox.database.is_file():
        with closing(inbox._open()) as db:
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
    if library:
        result = library.navigation() if full else library.counts(data)
    else:
        result = dict(folders=[], dates=[], media={})
        if full:
            result.update(people=[], collections=[], formats=[], bounds=[None, None], cameras=[], status={})
    if (not inbox.database.is_file() or flt.collection_id or flt.geo_bounds or flt.place or flt.has_gps):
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
        sql = f"""SELECT json_extract(item,'$.folder'),json_extract(item,'$.media_kind'),
                  substr({CAPTURE},1,10),count(*) FROM imports WHERE {' AND '.join(where)}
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
                rows = db.execute(f"SELECT DISTINCT json_extract(item,'$.{field}') FROM imports WHERE item IS NOT NULL")
                result[key] = sorted(set(result[key]) | {r[0] for r in rows if r[0]})
            bounds = db.execute(f"""SELECT min(nullif(substr({CAPTURE},1,10),'')),
                max(nullif(substr({CAPTURE},1,10),'')) FROM imports WHERE item IS NOT NULL""").fetchone()
            days = [d for d in [*result['bounds'], *bounds] if d]
            if days:
                result['bounds'] = [min(days), max(days)]
            result['status'] = status(inbox, library)
    return result | dict(folders=sorted(folders.items()), media=dict(media),
                         dates=[dict(month=d, count=dates[d]) for d in sorted(dates, key=lambda x:x or '')])
