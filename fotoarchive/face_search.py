"""Merge exact face-neighbour streams, retaining the best match to any example."""
from collections import deque
import heapq

import numpy as np


FACE_THRESHOLD = .363


def matches_people(catalog, asset_id, unit_id, groups, require_all=True):
    """All selected identities must match distinct faces in the same frame."""
    from .config import FACE_VERSION
    faces = [(row['id'],np.frombuffer(row['vector'],dtype=np.float32)) for row in catalog.db.execute('''
      SELECT f.id,f.vector FROM faces f JOIN assets a ON a.id=f.asset_id WHERE a.id=? AND a.present=1
      AND f.file_version=a.version AND f.model_version=? AND (? IS NULL OR f.id IN
        (SELECT face_id FROM face_units WHERE unit_id=?))''',(asset_id,FACE_VERSION,unit_id,unit_id))]
    choices = []
    for group in groups:
        rejected = set(group.get('rejected', []))
        matching = []
        for key,vector in faces:
            if key in rejected:
                continue
            if vector is not None and max(float(vector @ example) for example in group['vectors']) >= FACE_THRESHOLD:
                matching.append(key)
        if matching and not require_all:
            return True
        if not matching and require_all:
            return False
        choices.append(matching)
    def assign(index, used):
        return index == len(choices) or any(assign(index+1, used | {key}) for key in choices[index] if key not in used)
    return assign(0, set()) if require_all else False


class FaceSearchStream:
    BATCH_SIZE = 64

    def __init__(self, index, vectors, filters, excluded=()):
        self.index, self.filters = index, filters
        self.excluded = excluded
        self.vectors = vectors
        self.offsets = [0] * len(vectors)
        self.buffers = [deque() for _ in vectors]
        self.more = [True] * len(vectors)
        self.heap = []
        for i in range(len(vectors)):
            self.advance(i)

    def advance(self, i):
        while not self.buffers[i] and self.more[i]:
            rows, self.more[i] = self.index.face_hits(self.vectors[i], self.filters,
                                                    offset=self.offsets[i], limit=self.BATCH_SIZE,
                                                    excluded=self.excluded)
            self.offsets[i] += self.BATCH_SIZE
            self.buffers[i].extend(rows)
        if self.buffers[i]:
            row = self.buffers[i].popleft()
            heapq.heappush(self.heap, (-row["face_score"], row["asset_id"], row["unit_id"], i, row))

    def next_batch(self, limit=200):
        hits = []
        while self.heap and len(hits) < limit:
            *_, i, row = heapq.heappop(self.heap)
            hits.append(row)
            self.advance(i)
        return hits, bool(self.heap)


def face_batches(index, filters, excluded=()):
    if hasattr(index, 'face_batches'):
        return index.face_batches(filters, excluded)
    query = (index.faces.search().where(index.face_where(filters,excluded)).limit(None)
             .select(['unit_id','asset_id','version','vector']))
    return query.to_batches(batch_size=2048)


def distinct_people(masks, count):
    """Each face can satisfy at most one identity, even with ambiguous poses."""
    full = (1 << count) - 1
    reachable = {0}
    for mask in masks:
        for used in tuple(reachable):
            bits = mask & ~used
            while bits:
                bit = bits & -bits
                reachable.add(used | bit)
                bits ^= bit
        if full in reachable:
            return True
    return False


class CombinedFaceStream:
    """Scan a filtered face vector batch once for all poses of a person.

    The maximum cosine per face gives the same order as merging individual
    searches and removing repeated hits. Only matching IDs spill to SQLite.
    """
    def __init__(self,catalog,index,vectors,filters,excluded=(),groups=(),require_all=False):
        if hasattr(index, 'collect_flush'):
            index.collect_flush(wait=True)
        db = catalog.db
        templates = []
        for group in groups or [dict(vectors=vectors)]:
            refs = np.asarray(group['vectors'],dtype=np.float32)
            refs = refs / np.maximum(np.linalg.norm(refs,axis=1,keepdims=True),1e-12)
            templates.append((refs,set(group.get('rejected',()))))
        together = require_all and len(templates)>1
        memberships = {}
        db.executescript('''DROP TABLE IF EXISTS temp.face_ranking;
            CREATE TEMP TABLE face_ranking(unit_id TEXT,asset_id INTEGER,version INTEGER,face_score REAL);''')
        batches = face_batches(index,filters,excluded)
        try:
            with db:
                for batch in batches:
                    matrix = batch.column('vector').flatten().to_numpy(zero_copy_only=False).reshape(-1,128)
                    best = np.full(len(matrix),-1.,dtype=np.float32)
                    lengths = np.maximum(np.linalg.norm(matrix,axis=1),1e-12)
                    masks = [0]*len(matrix) if together else None
                    for group,(refs,rejected) in enumerate(templates):
                        local = np.full(len(matrix),-1.,dtype=np.float32)
                        for start in range(0,len(refs),32):
                            scores = np.einsum('ij,kj->ik',matrix,refs[start:start+32])
                            np.maximum(local,scores.max(axis=1),out=local)
                        local /= lengths
                        if rejected:
                            keys = batch.column('unit_id')
                            for i in np.flatnonzero(local>=FACE_THRESHOLD):
                                if keys[int(i)].as_py() in rejected:
                                    local[i] = -1.
                        np.maximum(best,local,out=best)
                        if together:
                            for i in np.flatnonzero(local>=FACE_THRESHOLD):
                                masks[i] |= 1 << group
                    keep = np.flatnonzero(best>=FACE_THRESHOLD)
                    if len(keep):
                        rows = batch.select(['unit_id','asset_id','version']).take(keep).to_pylist()
                        if together:
                            for i,r in zip(keep,rows):
                                memberships.setdefault(r['asset_id'], []).append(masks[i])
                        db.executemany('INSERT INTO face_ranking VALUES(?,?,?,?)',
                            ((r['unit_id'],r['asset_id'],r['version'],min(1.,float(best[i])))
                             for i,r in zip(keep,rows)))
        finally:
            batches.close()
        if together:
            with db:
                db.execute('CREATE TEMP TABLE together(asset_id INTEGER PRIMARY KEY)')
                db.executemany('INSERT INTO together VALUES(?)',
                               ((aid,) for aid,m in memberships.items() if distinct_people(m,len(templates))))
                db.execute('DELETE FROM face_ranking WHERE asset_id NOT IN together')
                db.execute('DROP TABLE together')
        db.execute('CREATE INDEX face_order ON face_ranking(face_score DESC,asset_id,unit_id)')
        self.db,self.offset = db,0

    def next_batch(self,limit=200):
        # Close the cursor between requests, so the stack renderer can rebuild
        # its temporary tables on this connection.
        rows = self.db.execute('''SELECT * FROM face_ranking ORDER BY face_score DESC,asset_id,unit_id
                                 LIMIT ? OFFSET ?''',(limit+1,self.offset)).fetchall()
        self.offset += min(limit,len(rows))
        return [dict(row) for row in rows[:limit]],len(rows)>limit


class InvalidFaceExamples(ValueError):
    def __init__(self, face_ids):
        self.invalid_face_ids = face_ids
        super().__init__("Некоторые примеры лица изменились или недоступны. Удалите отмеченные примеры в панели поиска и выберите их заново.")


def resolve_examples(catalog, face_ids):
    if not isinstance(face_ids, list) or not face_ids or any(not isinstance(i, str) for i in face_ids):
        raise ValueError("Выберите хотя бы один пример лица.")
    face_ids = list(dict.fromkeys(face_ids))
    examples, vectors, missing = [], [], []
    for face_id in face_ids:
        info = catalog.face_info(face_id)
        vector = catalog.face_vector(face_id)
        if info is None or vector is None:
            missing.append(face_id)
        else:
            examples.append(info)
            vectors.append(vector)
    if missing:
        raise InvalidFaceExamples(missing)
    return examples, vectors


def boundary_suggestions(index, vectors, filters, excluded=(), limit=6):
    """Yield between bounded scan batches, then return diverse threshold neighbours.

    Scores are the maximum over the confirmed examples, as in the main filter.
    Separate pools retain both sides of the boundary without materialising the
    archive. The worker can service searches or cancel this iterator between batches.
    """
    excluded = set(excluded)
    pools = [[], []]
    pool_size = 128
    reader = face_batches(index,filters)
    try:
        for batch in reader:
            matrix = batch.column("vector").flatten().to_numpy(zero_copy_only=False).reshape(-1, 128)
            scores = np.full(len(matrix), -1., dtype=np.float32)
            for vector in vectors:
                np.maximum(scores, matrix @ vector, out=scores)
            rows = batch.select(["unit_id", "asset_id", "version"]).to_pylist()
            for i in np.flatnonzero((scores >= .28) & (scores <= .48)):
                row = rows[i]
                if row["unit_id"] in excluded:
                    continue
                score = float(scores[i])
                side = int(score >= FACE_THRESHOLD)
                entry = (-abs(score - FACE_THRESHOLD), row["unit_id"], row, score, matrix[i].copy())
                if len(pools[side]) < pool_size:
                    heapq.heappush(pools[side], entry)
                elif entry[:2] > pools[side][0][:2]:
                    heapq.heapreplace(pools[side], entry)
            yield
    finally:
        reader.close()
    ordered = [sorted(pool, key=lambda entry: (-entry[0], entry[1])) for pool in pools]
    chosen, used_photos, chosen_vectors = [], set(), []

    def choose(entry):
        _, face_id, row, score, vector = entry
        if row["asset_id"] in used_photos or any(vector @ previous > .95 for previous in chosen_vectors):
            return False
        face = index.catalog.face_info(face_id)
        if face is None or face["file_version"] != row["version"]:
            return False
        asset = index.catalog.get(row["asset_id"])
        asset = index.catalog.media_units.asset_at(asset, face.get('unit_id'))
        chosen.append(face | {"face_score": score, "inside_filter": score >= FACE_THRESHOLD, "asset": asset})
        used_photos.add(row["asset_id"])
        chosen_vectors.append(vector)
        return True

    # Half from each side when available, then fill any unused places.
    for pool in ordered:
        count = 0
        for entry in pool:
            if count >= limit // 2:
                break
            count += int(choose(entry))
    for entry in sorted(ordered[0] + ordered[1], key=lambda entry: (-entry[0], entry[1])):
        if len(chosen) >= limit:
            break
        choose(entry)
    return sorted(chosen, key=lambda face: (not face["inside_filter"], abs(face["face_score"] - FACE_THRESHOLD)))
