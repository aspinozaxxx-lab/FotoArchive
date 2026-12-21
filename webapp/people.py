"""Use the desktop's face identifiers and templates. Never send vectors or file paths."""
from contextlib import closing
import json
import sqlite3
from uuid import uuid4

from fotoarchive.catalog import Catalog
from fotoarchive.config import FACE_VERSION
from fotoarchive.library import Library
from .library import string, strings, project


class PersonChanged(Exception):
    pass


def person(cat,pid):
    row = cat.db.execute('SELECT * FROM people WHERE id=?',(pid,)).fetchone()
    if not row:
        raise FileNotFoundError
    return dict(id=pid,name=row['name'],examples=json.loads(row['examples']),
                rejected=json.loads(row['rejected']),cover=row['cover'])


def suggestions(index,flt,data):
    from fotoarchive.face_search import boundary_suggestions
    import numpy as np
    pid = string(data,'person',64)
    cat = index.catalog
    examples = list(dict.fromkeys(strings(data,'examples',128)))
    excluded = set(examples) | set(strings(data,'excluded',1536))
    vectors = []
    for key in examples:
        saved = cat.db.execute('''SELECT vector FROM person_templates
                WHERE person_id=? AND face_id=? AND model_version=?''',(pid,key,FACE_VERSION)).fetchone() if pid else None
        vector = np.frombuffer(saved[0],dtype=np.float32) if saved else cat.face_vector(key)
        if vector is not None:
            vectors.append(vector)
    if not vectors:
        raise ValueError('examples')
    stream = boundary_suggestions(index,vectors,flt,excluded)
    try:
        while True:
            next(stream)
    except StopIteration as result:
        return dict(items=[project(f,('id','asset_id','file_version','inside_filter','box','timestamp_ms'))
                           for f in result.value])


def save_person(cfg,data):
    """Explicit saves only. Refuse to overwrite a newer desktop or web edit."""
    pid = string(data,'id',64)
    name = string(data,'name',120)
    examples = list(dict.fromkeys(strings(data,'examples',128)))
    rejected = sorted(set(strings(data,'rejected',1024))-set(examples))
    if not examples or not name:
        raise ValueError('person')
    with closing(Catalog.open_reader(cfg)) as cat:
        cat.db.close()
        uri = (cfg.data_dir/'catalog.sqlite3').resolve().as_uri()+'?mode=rw'
        cat.db = sqlite3.connect(uri,uri=True,timeout=3)
        db = cat.db
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        with db:
            db.execute('BEGIN IMMEDIATE')
            old = person(cat,pid) if pid else {}
            if old and data.get('previous')!=old:
                raise PersonChanged
            known = set(old.get('examples',[]))|set(old.get('rejected',[]))
            for key in (set(examples)|set(rejected))-known:
                if not cat.face_info(key):
                    raise ValueError('unknown face')
            saved = Library(cat).save_person(dict(person_id=pid,name=name,examples=examples,
                       rejected=rejected,cover=old.get('cover')),commit=False)
            db.execute('INSERT OR REPLACE INTO app_state VALUES(?,?)',
                       ('video_people_revision',json.dumps(uuid4().hex)))
            return person(cat,saved)
