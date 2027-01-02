"""Exact search for a static, versioned web snapshot on pre-AVX2 machines."""
from collections import OrderedDict
import json
import os
from pathlib import Path
import sqlite3

import numpy as np
import pyarrow as pa
import Stemmer

from fotoarchive.config import EMBED_VERSION, FACE_VERSION
from fotoarchive.live_photos import display_sql, searchable_pairs
from .snapshot import TABLES, signature, terms
from . import grid


def vector_budget():
    """Keep enough space for the model, active requests and the rest of the host."""
    mib = 1024**2
    try:
        info = Path('/proc/meminfo').read_text().split('MemAvailable:')[1].split()
        budget = min(1024*mib, int(info[0])*1024 - 640*mib)
        group = Path('/sys/fs/cgroup')
        limit = (group/'memory.max').read_text().strip()
        if limit != 'max':
            stats = dict(line.split() for line in (group/'memory.stat').read_text().splitlines())
            budget = min(budget, int(limit) - int(stats['anon']) - 768*mib)
        return max(0, budget)
    except (OSError, ValueError, IndexError, KeyError):
        return 0


class Matrix:
    def __init__(self, path, name, size):
        self.vectors = np.load(path/(name+'.npy'), mmap_mode='r', allow_pickle=False)
        self.rows = pa.ipc.open_file(pa.memory_map(str(path/(name+'.arrow')), 'r')).read_all().combine_chunks()
        self.ids = self.rows['asset_id'].to_numpy()
        if len(self.rows)!=size or self.vectors.shape!=(size, 128 if name=='faces' else 768):
            raise ValueError('Incomplete search snapshot')

    def rank(self, vector, eligible):
        # Bound scratch space, including in the case of sparse metadata filters.
        distances = np.full(len(self.ids), np.inf, np.float32)
        for start in range(0,len(self.ids),4096):
            block = self.vectors[start:start+4096]
            if eligible is None or eligible[start:start+len(block)].all():
                distances[start:start+len(block)] = -(block @ vector)
            else:
                selected = np.flatnonzero(eligible[start:start+len(block)])
                if len(selected):
                    distances[start+selected] = -(block[selected] @ vector)
        return distances.argsort(kind='stable')[:len(self.ids) if eligible is None else int(eligible.sum())]


class PortableIndex:
    """One reader per search executor, with small caches of IDs, never pixels."""
    exact_only = True

    def __init__(self,catalog):
        self.catalog = catalog
        path = catalog.cfg.data_dir/'portable'
        manifest = json.loads((path/'manifest.json').read_text(encoding='utf-8'))
        if (manifest['format']!=1 or signature(catalog)!=manifest['revision']
                or manifest['embedding']!=EMBED_VERSION or manifest['face']!=FACE_VERSION):
            raise ValueError('Search snapshot belongs to a different catalogue or model')
        self.tables = {k:Matrix(path,k,manifest['counts'][k]) for k in TABLES}
        # Overlap read-ahead on spinning disks with the first CPU text-model load.
        # The OS can drop these pages immediately under memory pressure.
        if hasattr(os,'posix_fadvise') and hasattr(os,'POSIX_FADV_WILLNEED'):
            for name in ('photos','places','video_descriptions'):
                try:
                    with (path/(name+'.npy')).open('rb') as src:
                        os.posix_fadvise(src.fileno(),0,0,os.POSIX_FADV_WILLNEED)
                except OSError:
                    pass
        uri = ((catalog.cfg.data_dir/'catalog.sqlite3').resolve().as_uri()+'?mode=ro'
               if getattr(catalog,'unified',False) else
               (path/'text.sqlite3').resolve().as_uri()+'?mode=ro&immutable=1')
        self.db = sqlite3.connect(uri,uri=True)
        self.stem = Stemmer.Stemmer('russian')
        self.results = OrderedDict()

    def close(self):
        self.db.close()
        self.results.clear()
        self.tables.clear()

    def warm_vectors(self):
        # A cold exact scan otherwise faults nearly a GiB back from the HDD.
        # Preserve float32 precision. On smaller hosts keep the read-only mmap.
        remaining = vector_budget()
        for name in ('photos', 'places', 'video_descriptions'):
            table = self.tables[name]
            array = table.vectors
            if isinstance(array, np.memmap) and 0 < array.nbytes <= remaining:
                try:
                    table.vectors = np.array(array, copy=True)
                except MemoryError:
                    break
                remaining -= array.nbytes

    def _allowed(self, filters):
        db = self.catalog.db
        if not any(value for k,value in vars(filters).items() if k!='include_subfolders'):
            return None
        where,params = display_sql(self.catalog,filters)
        source = 'assets INDEXED BY assets_folder' if filters.folder else filters.asset_source(db)
        if self._compact(filters):
            source = 'assets INDEXED BY web_grid'
        ids = np.fromiter((r[0] for r in db.execute('SELECT id FROM '+source+' WHERE '+where,params)),np.int64)
        paired = searchable_pairs(self.catalog,filters)
        return np.union1d(ids,np.fromiter(paired,np.int64))

    def _compact(self, filters):
        return not (filters.place or filters.has_gps or filters.geo_bounds) and grid.indexed(self.catalog)

    def _names(self, query, filters, limit=-1, offset=0):
        if len(query.strip()) < 3:
            return ()
        if not self._compact(filters):
            if limit < 0:
                return self.catalog.named_ids(query, filters)
            return self.catalog.name_matches(query, filters, limit, offset)
        where, params = display_sql(self.catalog, filters)
        literal = '"' + query.strip().replace('"', '""') + '"'
        return self.catalog.db.execute(f"""SELECT a.id,a.version,NULL
            FROM asset_names CROSS JOIN assets a INDEXED BY web_grid ON a.id=asset_names.rowid
            WHERE asset_names MATCH ? AND {where} ORDER BY a.id LIMIT ? OFFSET ?""",
            [literal] + params + [limit, offset])

    def face_batches(self,filters,excluded):
        table = self.tables['faces']
        allowed = self._allowed(filters)
        rows = table.rows
        mask = None if allowed is None else np.isin(table.ids,allowed)
        if excluded:
            import pyarrow.compute as pc
            include = ~pc.is_in(rows['unit_id'],value_set=pa.array(list(excluded))).to_numpy(zero_copy_only=False)
            mask = include if mask is None else (mask & include)
        for start in range(0,len(rows),2048):
            part = rows.slice(start,2048)
            block = table.vectors[start:start+len(part)]
            if mask is not None:
                keep = np.flatnonzero(mask[start:start+len(part)])
                if not len(keep):
                    continue
                part = part.take(keep)
                block = block[keep]
            vectors = pa.FixedSizeListArray.from_arrays(pa.array(block.reshape(-1)),128)
            yield part.append_column('vector',vectors).combine_chunks().to_batches()[0]

    def _rank(self,vector,query,filters):
        version = None
        if filters.collection_id:
            version = self.catalog.db.execute('SELECT revision FROM collections WHERE id=?',(filters.collection_id,)).fetchone()
            version = version[0] if version else None
        vector = np.asarray(vector,dtype=np.float32).reshape(-1)
        key = (vector.tobytes(),query,repr(filters),version,self.catalog.state('browse_revision'))
        if key in self.results:
            self.results.move_to_end(key)
            return self.results[key]
        allowed = self._allowed(filters)
        ranks = {}
        for name in ('photos','places','video_descriptions') if query else ('photos',):
            table = self.tables[name]
            mask = None if allowed is None else np.isin(table.ids,allowed)
            ranks[name] = table.rank(vector,mask)
            if name=='photos' and query:
                words = terms(query,self.stem)[:32]
                if words:
                    literal = ' OR '.join('"'+w.replace('"','""')+'"' for w in words)
                    indices = np.fromiter((r[0]-1 for r in self.db.execute(
                        'SELECT rowid FROM docs WHERE docs MATCH ? ORDER BY rank,rowid',(literal,))),np.int64)
                    ranks['text'] = indices if mask is None else indices[mask[indices]]
        self.results[key] = ranks
        while len(self.results)>3:
            self.results.popitem(last=False)
        return ranks

    def chronological(self,vector,query,filters):
        # Stable best moment for a video, even when its frames span many pages.
        for name,order in self._rank(vector,query,filters).items():
            if name=='text':
                continue  # FTS rows are a subset of photos.
            table = self.tables[name]
            for start in range(0,len(order),4096):
                group = table.rows.take(order[start:start+4096])
                ids = group['asset_id'].to_numpy().tolist()
                versions = group['version'].to_numpy().tolist()
                units = group['unit_id'].to_pylist() if name!='places' else [None]*len(ids)
                yield from zip(ids,versions,units)
        if query:
            yield from self._names(query,filters)

    def candidates(self,vector,query,filters,limit=200,offset=0,merge_all=False,exact=True):
        # Use the same reciprocal-rank weights and per-source deduplication
        # as the desktop. Pass IDs to SearchSession, which fetches page details.
        scores,versions,matches,moments = {},{},{},{}
        for name,order in self._rank(vector,query,filters).items():
            table = self.tables['photos' if name=='text' else name]
            selected = order[offset:offset+limit]
            if not len(selected):
                continue
            # Read just three columns for a short page. Arrow's general take()
            # path otherwise initializes its compute machinery on the first hit.
            ids = table.ids[selected].tolist()
            revisions = table.rows['version'].to_numpy()[selected].tolist()
            units = table.rows['unit_id']
            seen=set()
            for rank,aid in enumerate(ids):
                if name!='places':
                    unit = units[int(selected[rank])].as_py()
                    moments.setdefault(aid,[]).append(unit)
                    matches.setdefault(aid,unit)
                if aid not in seen:
                    scores[aid] = scores.get(aid,0.)+1/(60+offset+rank)
                    versions[aid] = revisions[rank]
                    seen.add(aid)
        if query:
            for rank,row in enumerate(self._names(query,filters,limit=limit,offset=offset)):
                aid = row['id']
                scores[aid] = scores.get(aid,0.)+2/(60+offset+rank)
                versions[aid] = row['version']
        ordered = sorted(scores,key=lambda aid:(-scores[aid],aid))
        return [dict(id=aid,version=versions[aid],rank_score=scores[aid],unit_id=matches.get(aid),
                     matched_units=list(dict.fromkeys(moments.get(aid,()))))
                for aid in (ordered if merge_all else ordered[:limit])]
