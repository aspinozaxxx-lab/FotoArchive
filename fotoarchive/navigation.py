"""Shared file counts for the desktop tree and the web gallery.

The compact daily buckets are per reader. Moving a date handle or selecting a
folder reuses them. Counts always refer to files, regardless of stack covers.
"""
from collections import Counter, OrderedDict
from dataclasses import replace


def navigation_counts(catalog, filters):
    db = catalog.db
    base = replace(filters, folder='', include_subfolders=True, media_kind='',
                   date_from='', date_to='', unknown_date=False)
    from .live_photos import display_sql, kind_sql
    where, params = display_sql(catalog,base)
    collection = None
    if base.collection_id:
        row = db.execute('SELECT revision FROM collections WHERE id=?', (base.collection_id,)).fetchone()
        collection = row[0] if row else -1
    key = (catalog.state('browse_revision'), collection, where, tuple(params),
           catalog.state('library_revision') if base.place or base.has_gps or base.geo_bounds else None)
    if not hasattr(catalog, '_folder_days'):
        catalog._folder_days = OrderedDict()
    cache = catalog._folder_days
    if key not in cache:
        # Keep the common case on the covering assets_stack_input index.
        buckets = db.execute(f'''SELECT {kind_sql(catalog)},folder,substr(captured_at,1,10) day,count(*)
            FROM {base.asset_source(db)} WHERE {where} GROUP BY 1,folder,day''', params)
        cache[key] = [tuple(row) for row in buckets]
        while len(cache)>3:
            cache.popitem(last=False)
    cache.move_to_end(key)
    folders, months, media = Counter(), Counter(), Counter()
    path = filters.folder.replace('\\','/').strip('/')
    prefix = path+'/'
    first, last = filters.date_from, filters.date_to
    for kind,folder,day,count in cache[key]:
        in_folder = (not path or folder==path or
                     (filters.include_subfolders and folder.startswith(prefix)))
        in_media = not filters.media_kind or filters.media_kind==kind
        if in_media and in_folder:
            months[day[:7] if day else None] += count
        if filters.unknown_date:
            if day is not None:
                continue
        elif (first and (not day or day<first)) or (last and (not day or day>last)):
            continue
        if in_folder:
            media[kind] += count
        if in_media:
            folders[folder] += count
    return dict(folders=[dict(folder=k,count=v) for k,v in sorted(folders.items())],
                dates=[dict(month=k,count=months[k]) for k in sorted(months,key=lambda k:k or '')],
                media=dict(media))


def tree_counts(folders, current=''):
    """Sum direct matches once per ancestor, including virtual year folders."""
    totals = Counter()
    direct = {}
    for row in folders:
        path, count = row['folder'], row['count']
        totals[''] += count
        direct[path] = count
        while path:
            totals[path] += count
            path = path.rpartition('/')[0]
    while current:
        totals.setdefault(current,0)
        current = current.rpartition('/')[0]
    totals.setdefault('',0)
    return totals,direct
