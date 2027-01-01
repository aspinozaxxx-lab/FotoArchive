"""Per-archive catalogue preferences. Never change originals or job state."""
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
import json

from fotoarchive.catalog import Filters
from fotoarchive.navigation import navigation_counts


def ancestors(path):
    while path:
        yield path
        path = path.rpartition('/')[0]


def rules(db):
    return frozenset(row[0] for row in db.execute('SELECT path FROM hidden_folders'))


def snapshot(inbox):
    if not inbox or not inbox.database.is_file():
        return frozenset()
    with closing(inbox._open()) as db:
        return rules(db)


def folders(inbox, library, change=None):
    """Include virtual parents and dormant rules so every change is reversible."""
    counts = Counter()
    if library:
        for row in navigation_counts(library.open(), Filters())['folders']:
            counts[row['folder']] += row['count']
    with closing(inbox._open()) as db:
        for path, n in db.execute("""SELECT json_extract(item,'$.folder'),count(*)
                                    FROM imports WHERE item IS NOT NULL GROUP BY 1"""):
            counts[path] += n
        totals = Counter()
        for path, n in counts.items():
            for parent in ancestors(path):
                totals[parent] += n
        if change is not None:
            if set(change) != {'folder', 'hidden'} or type(change['hidden']) is not bool:
                raise ValueError('folder preference')
            path = change['folder']
            if not isinstance(path, str) or not path or len(path) > 4096:
                raise ValueError('folder')
            db.execute('BEGIN IMMEDIATE')
            if change['hidden']:
                if path not in totals:
                    raise ValueError('unknown folder')
                db.execute('INSERT OR IGNORE INTO hidden_folders(path) VALUES(?)', (path,))
            else:
                db.execute('DELETE FROM hidden_folders WHERE path=?', (path,))
            result = sorted(rules(db))
            db.commit()
            return dict(hidden=result)
        hidden = rules(db)
        for path in hidden:
            for parent in ancestors(path):
                totals.setdefault(parent, 0)
        return dict(folders=sorted(totals.items()), hidden=sorted(hidden))


def import_clause(db, hidden):
    if not hidden:
        return ''
    # Compute membership once per distinct folder, including imports that arrived
    # after the preference was saved. No wildcard interpretation of folder names.
    @lru_cache(maxsize=16384)
    def visible(path):
        return hidden.isdisjoint(ancestors(path))
    db.create_function('folder_visible', 1, visible, deterministic=True)
    return " AND folder_visible(json_extract(item,'$.folder'))"


@dataclass
class VisibleFilters(Filters):
    # Immutable and part of the keys for stacks, facets and ranked search.
    excluded: tuple = ()

    def expression(self, literal=False):
        sql, params = super().expression(literal)
        if self.excluded:
            if literal:
                values = ','.join("'" + path.replace("'", "''") + "'" for path in self.excluded)
            else:
                values = 'SELECT value FROM json_each(?)'
                params.append(json.dumps(self.excluded, ensure_ascii=False))
            sql += f' AND folder NOT IN ({values})'
        return sql, params


def exclusions(db, hidden):
    if not hidden:
        return ()
    rows = db.execute('SELECT DISTINCT folder FROM assets ORDER BY folder')
    return tuple(path for path, in rows if not hidden.isdisjoint(ancestors(path)))


def filtered(catalog, flt, hidden):
    if not hidden:
        return flt
    key = catalog.state('browse_revision'), hidden
    if getattr(catalog, '_visibility_key', None) != key:
        catalog._excluded = exclusions(catalog.db, hidden)
        catalog._visibility_key = key
    return VisibleFilters(**vars(flt), excluded=catalog._excluded) if catalog._excluded else flt
