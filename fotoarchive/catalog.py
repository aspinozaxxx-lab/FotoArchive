from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from pathlib import Path

from .config import Settings, EMBED_VERSION, CAPTION_VERSION, FACE_VERSION, GEO_VERSION, SUPPORTED, VIDEO_FORMATS, MEDIA_VERSION
from .media_types import format_key


@dataclass
class Filters:
    media_kind: str = ""
    folder: str = ""
    include_subfolders: bool = True
    place: str = ""
    geo_bounds: str = ""
    has_gps: bool = False
    date_from: str = ""
    date_to: str = ""
    unknown_date: bool = False
    extension: str = ""
    camera: str = ""
    orientation: str = ""
    min_width: int = 0
    min_height: int = 0
    min_megapixels: float = 0
    min_bytes: int = 0
    max_bytes: int = 0
    collection_id: str = ""

    def asset_source(self,db):
        # Older read-only sessions may open before the worker creates this index.
        if self.geo_bounds and not self.folder and db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='assets_geo_view'").fetchone():
            return 'assets INDEXED BY assets_geo_view'
        return 'assets'

    def expression(self, literal=False):
        clauses = ["present = 1", "metadata_ready = 1"]
        params = []

        def add(column, operator, value):
            if literal:
                rendered = str(value) if isinstance(value, (int, float)) else "'" + str(value).replace("'", "''") + "'"
                clauses.append(f"{column} {operator} {rendered}")
            else:
                clauses.append(f"{column} {operator} ?")
                params.append(value)

        if self.collection_id:
            if literal:
                raise ValueError('Resolve the collection against the catalogue first')
            clauses.append("id IN (SELECT asset_id FROM collection_items WHERE collection_id=?)")
            params.append(self.collection_id)
        if self.folder:
            folder = self.folder.replace("\\", "/").strip("/")
            if not self.include_subfolders:
                add("folder", "=", folder)
            elif literal:
                escaped = folder.replace("'", "''")
                clauses.append(f"(folder = '{escaped}' OR starts_with(folder, '{escaped}/'))")
            else:
                # With SQLite BINARY order the successor of '/' is '0'. This
                # range includes children without matching 20070 or 2007-copy.
                clauses.append("(folder = ? OR (folder >= ? AND folder < ?))")
                params += [folder, folder + "/", folder + "0"]
        if self.unknown_date:
            clauses.append("captured_at IS NULL")
        else:
            if self.date_from:
                add("captured_at", ">=", date.fromisoformat(self.date_from).isoformat())
            if self.date_to:
                add("captured_at", "<", (date.fromisoformat(self.date_to) + timedelta(days=1)).isoformat())
        if self.media_kind in ('photo', 'video'):
            extensions = ','.join("'" + extension + "'" for extension in sorted(VIDEO_FORMATS))
            clauses.append(f"extension {'IN' if self.media_kind == 'video' else 'NOT IN'} ({extensions})")
        for field in ("extension", "camera", "orientation"):
            if getattr(self, field):
                add(field, "=", getattr(self, field))
        for field, column in (("min_width", "width"), ("min_height", "height"), ("min_bytes", "size")):
            if getattr(self, field):
                add(column, ">=", getattr(self, field))
        if self.min_megapixels:
            add("pixels", ">=", round(self.min_megapixels * 1_000_000))
        if self.max_bytes:
            add("size", "<=", self.max_bytes)
        if self.place:
            text = self.place.casefold()
            if literal:
                raise ValueError('Geographic filters must be resolved against the catalogue before vector search')
            clauses.append("(instr(lower(geo_text),lower(?))>0 OR instr(lower(user_place),lower(?))>0)")
            params += [text, text]
        if self.has_gps or self.geo_bounds:
            clauses.append('coalesce(user_latitude,latitude) IS NOT NULL AND coalesce(user_longitude,longitude) IS NOT NULL')
        if self.geo_bounds:
            west, south, east, north = map(float, self.geo_bounds.split(','))
            if not (-180 <= west <= 180 and -180 <= east <= 180 and -90 <= south <= north <= 90):
                raise ValueError('Некорректная область карты')
            add('coalesce(user_latitude,latitude)', '>=', south)
            add('coalesce(user_latitude,latitude)', '<=', north)
            if west <= east:
                add('coalesce(user_longitude,longitude)', '>=', west)
                add('coalesce(user_longitude,longitude)', '<=', east)
            else:
                clauses.append('(coalesce(user_longitude,longitude)>=? OR coalesce(user_longitude,longitude)<=?)')
                params += [west, east]
        return " AND ".join(clauses), params


class Catalog:
    @classmethod
    def open_reader(cls, cfg: Settings):
        """A separate connection for browsing; never migrate or write the catalogue."""
        reader = cls.__new__(cls)
        reader.cfg = cfg
        uri = (cfg.data_dir / 'catalog.sqlite3').resolve().as_uri() + '?mode=ro'
        portable = os.environ.get('FOTOARCHIVE_SEARCH') == 'portable'
        if portable:
            reader.unified = (cfg.data_dir/'phone-inbox'/'.catalog-v2').is_file()
            compact = uri if reader.unified else (cfg.data_dir/'portable'/'browse.sqlite3').resolve().as_uri()+'?mode=ro&immutable=1'
            reader.db = sqlite3.connect(compact, uri=True, timeout=1)
            try:
                if reader.unified:
                    # The immutable overview, annotations and incoming receipts
                    # now share one WAL. Keep the precomputed Live Photo map.
                    reader.db.execute('CREATE TEMP VIEW live_items AS SELECT * FROM main.live_cache')
                else:
                    reader.db.execute('ATTACH DATABASE ? AS archive', (uri,))
                identity,revision = reader.db.execute('SELECT identity, revision FROM snapshot_info').fetchone()
                if any(reader.state(k)!=v for k,v in json.loads(revision).items()):
                    raise ValueError('Browse snapshot belongs to a different catalogue')
                reader.layout_identity = identity
                reader.stack_snapshot = (cfg.data_dir/'catalog.sqlite3' if reader.unified else
                                         cfg.data_dir/'portable'/'stacks.sqlite3')
                reader.db.execute('PRAGMA mmap_size=805306368')
            except Exception:
                reader.db.close()
                raise
        else:
            reader.db = sqlite3.connect(uri, uri=True, timeout=1)
        reader.db.row_factory = sqlite3.Row
        reader.db.create_function('lower',1,lambda s:s.casefold() if s else '',deterministic=True)
        reader.db.execute('PRAGMA cache_size=-16384')
        from .media_units import MediaUnits
        reader.media_units = MediaUnits(reader, initialize=False)
        return reader

    def __init__(self, cfg: Settings):
        self.cfg = cfg
        cfg.initialize()
        self.db = sqlite3.connect(cfg.data_dir / "catalog.sqlite3", timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.create_function('lower',1,lambda s:s.casefold() if s else '',deterministic=True)
        names_exist = self.db.execute("SELECT 1 FROM sqlite_master WHERE name='asset_names'").fetchone() is not None
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS sources(id INTEGER PRIMARY KEY, root TEXT UNIQUE NOT NULL);
        CREATE TABLE IF NOT EXISTS assets(
          id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL REFERENCES sources(id),
          relative_path TEXT NOT NULL, path_key TEXT NOT NULL UNIQUE, path TEXT NOT NULL,
          folder TEXT NOT NULL, filename TEXT NOT NULL, extension TEXT NOT NULL,
          size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, version INTEGER NOT NULL DEFAULT 1,
          present INTEGER NOT NULL DEFAULT 1, metadata_ready INTEGER NOT NULL DEFAULT 0,
          width INTEGER NOT NULL DEFAULT 0, height INTEGER NOT NULL DEFAULT 0, pixels INTEGER NOT NULL DEFAULT 0,
          captured_at TEXT, date_raw TEXT, date_offset TEXT, camera TEXT NOT NULL DEFAULT '',
          orientation TEXT NOT NULL DEFAULT '', metadata_json TEXT, content_hash TEXT,
          thumbnail TEXT, description TEXT NOT NULL DEFAULT '', observations_json TEXT,
          caption_version TEXT, embed_version TEXT, updated_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS assets_folder ON assets(folder);
        CREATE INDEX IF NOT EXISTS assets_date ON assets(captured_at);
        CREATE INDEX IF NOT EXISTS assets_extension ON assets(extension);
        CREATE INDEX IF NOT EXISTS assets_browse ON assets(present,metadata_ready,captured_at DESC,id DESC);
        CREATE INDEX IF NOT EXISTS assets_summary ON assets(present,metadata_ready,embed_version,caption_version,captured_at);
        CREATE INDEX IF NOT EXISTS assets_camera ON assets(camera);
        CREATE TABLE IF NOT EXISTS units(
          id TEXT PRIMARY KEY, asset_id INTEGER NOT NULL REFERENCES assets(id),
          kind TEXT NOT NULL, timestamp_ms INTEGER, UNIQUE(asset_id,kind,timestamp_ms)
        );
        CREATE TABLE IF NOT EXISTS embeddings(
          unit_id TEXT PRIMARY KEY REFERENCES units(id), file_version INTEGER NOT NULL,
          model_version TEXT NOT NULL, dimensions INTEGER NOT NULL, vector BLOB NOT NULL
        );
        CREATE TABLE IF NOT EXISTS jobs(
          asset_id INTEGER NOT NULL REFERENCES assets(id), stage TEXT NOT NULL,
          file_version INTEGER NOT NULL, model_version TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
          error TEXT, elapsed REAL, PRIMARY KEY(asset_id,stage)
        );
        CREATE INDEX IF NOT EXISTS jobs_ready ON jobs(status,stage,asset_id);
        CREATE INDEX IF NOT EXISTS jobs_asset_status ON jobs(asset_id,status);
        CREATE TABLE IF NOT EXISTS outbox(unit_id TEXT PRIMARY KEY, revision INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS verification_cache(
          cache_key TEXT PRIMARY KEY, asset_id INTEGER NOT NULL, file_version INTEGER NOT NULL,
          result_json TEXT NOT NULL, created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS app_state(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE VIRTUAL TABLE IF NOT EXISTS asset_names USING fts5(filename,relative_path,content='assets',content_rowid='id',tokenize='trigram');
        CREATE TRIGGER IF NOT EXISTS assets_names_insert AFTER INSERT ON assets BEGIN
          INSERT INTO asset_names(rowid,filename,relative_path) VALUES(new.id,new.filename,new.relative_path);
        END;
        CREATE TRIGGER IF NOT EXISTS assets_names_delete AFTER DELETE ON assets BEGIN
          INSERT INTO asset_names(asset_names,rowid,filename,relative_path) VALUES('delete',old.id,old.filename,old.relative_path);
        END;
        CREATE TRIGGER IF NOT EXISTS assets_names_update AFTER UPDATE OF filename,relative_path ON assets BEGIN
          INSERT INTO asset_names(asset_names,rowid,filename,relative_path) VALUES('delete',old.id,old.filename,old.relative_path);
          INSERT INTO asset_names(rowid,filename,relative_path) VALUES(new.id,new.filename,new.relative_path);
        END;
        PRAGMA user_version=1;
        """)
        columns = {r[1] for r in self.db.execute("PRAGMA table_info(assets)")}
        for name, declaration in {"face_version": "TEXT", "geo_version": "TEXT", "latitude": "REAL", "longitude": "REAL", "altitude": "REAL",
            "media_kind": "TEXT NOT NULL DEFAULT 'photo'", "duration_ms": "INTEGER NOT NULL DEFAULT 0",
            "geo_text": "TEXT NOT NULL DEFAULT ''", "geo_source": "TEXT NOT NULL DEFAULT ''", "geo_json": "TEXT NOT NULL DEFAULT '{}'"}.items():
            if name not in columns:
                self.db.execute(f"ALTER TABLE assets ADD COLUMN {name} {declaration}")
        if "location_json" not in {r[1] for r in self.db.execute("PRAGMA table_info(units)")}:
            self.db.execute("ALTER TABLE units ADD COLUMN location_json TEXT")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS faces(id TEXT PRIMARY KEY,asset_id INTEGER NOT NULL REFERENCES assets(id),file_version INTEGER NOT NULL,
              model_version TEXT NOT NULL,box_json TEXT NOT NULL,landmarks_json TEXT NOT NULL,confidence REAL NOT NULL,vector BLOB NOT NULL,thumbnail TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS faces_asset ON faces(asset_id,file_version,model_version);
            CREATE TABLE IF NOT EXISTS geo_embeddings(asset_id INTEGER PRIMARY KEY REFERENCES assets(id),file_version INTEGER NOT NULL,
              model_version TEXT NOT NULL,geo_version TEXT NOT NULL,vector BLOB NOT NULL);
            PRAGMA user_version=2;
        """)
        with self.db:
            if not names_exist:
                self.db.execute("INSERT INTO asset_names(asset_names) VALUES('rebuild')")
            self.db.execute("INSERT OR IGNORE INTO sources(root) VALUES(?)", (str(cfg.root.resolve()),))
        self.source_id = self.db.execute("SELECT id FROM sources WHERE root=?", (str(cfg.root.resolve()),)).fetchone()[0]
        from .media_units import MediaUnits
        self.media_units = MediaUnits(self)
        from .video_archive import initialize as initialize_video
        initialize_video(self)
        from .library import initialize_library
        initialize_library(self.db)
        from .live_photos import initialize as initialize_live
        initialize_live(self.db)
        self.db.executescript('''
            INSERT OR IGNORE INTO app_state(key,value) VALUES('browse_revision','0');
            INSERT OR IGNORE INTO app_state(key,value) VALUES('visual_revision','0');
            CREATE TRIGGER IF NOT EXISTS visual_update AFTER UPDATE OF embed_version ON assets
            WHEN NEW.media_kind='photo' AND NEW.embed_version IS NOT OLD.embed_version BEGIN
              UPDATE app_state SET value=CAST(value AS INTEGER)+1 WHERE key='visual_revision';
            END;
            CREATE TRIGGER IF NOT EXISTS browse_insert AFTER INSERT ON assets BEGIN
              UPDATE app_state SET value=CAST(value AS INTEGER)+1 WHERE key='browse_revision';
            END;
            CREATE TRIGGER IF NOT EXISTS browse_delete AFTER DELETE ON assets BEGIN
              UPDATE app_state SET value=CAST(value AS INTEGER)+1 WHERE key='browse_revision';
            END;
            CREATE TRIGGER IF NOT EXISTS browse_update AFTER UPDATE OF
              present,metadata_ready,version,captured_at,folder,extension,camera,orientation,
              width,height,pixels,size,media_kind ON assets BEGIN
              UPDATE app_state SET value=CAST(value AS INTEGER)+1 WHERE key='browse_revision';
            END;
        ''')
        if not names_exist and not self.state('catalog_identity'):
            from uuid import uuid4
            self.set_state('catalog_identity', uuid4().hex)

    def close(self):
        self.db.close()

    def state(self, key, default=None):
        row = self.db.execute("SELECT value FROM app_state WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_state(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO app_state VALUES(?,?)", (key, json.dumps(value, ensure_ascii=False)))

    def recover(self):
        with self.db:
            self.db.execute("UPDATE jobs SET status='pending' WHERE status='running'")
            self.db.execute("UPDATE unit_jobs SET status='pending' WHERE status='running'")
            self.recover_inference_errors()
            from .media_units import UNIT_STAGES
            for stage, version in UNIT_STAGES.items():
                self.db.execute("UPDATE unit_jobs SET status='pending',model_version=? WHERE stage=? AND model_version<>?", (version, stage, version))
            self.db.execute("UPDATE jobs SET status='pending',model_version=? WHERE stage='embedding' AND model_version<>?", (EMBED_VERSION, EMBED_VERSION))
            self.db.execute("UPDATE jobs SET status='pending',model_version=? WHERE stage='caption' AND model_version<>?", (CAPTION_VERSION, CAPTION_VERSION))
            for stage, column, version in (("faces", "face_version", FACE_VERSION), ("location", "geo_version", GEO_VERSION)):
                self.db.execute(f"""INSERT OR IGNORE INTO jobs(asset_id,stage,file_version,model_version)
                    SELECT id,?,version,? FROM assets WHERE present=1 AND ({column} IS NULL OR {column}<>?)""", (stage, version, version))
                self.db.execute("UPDATE jobs SET status='pending',model_version=? WHERE stage=? AND model_version<>?", (version, stage, version))
        from .video_archive import schedule
        schedule(self)

    def recover_inference_errors(self):
        # Windows errors use repr(path) with doubled backslashes. Narrow the
        # retry to our generated cache and to failed model calls, never sources.
        cache = str(self.cfg.data_dir / 'previews') + os.sep
        self.db.execute("""UPDATE jobs SET status='pending',error=NULL
            WHERE status='error' AND error LIKE '%Peak allocation%536,870,912 bytes%'
            AND asset_id IN (SELECT id FROM assets WHERE extension IN ('.psd','.psb'))""")
        for table in ('jobs', 'unit_jobs'):
            self.db.execute(f"""UPDATE {table} SET status='pending',error=NULL
                WHERE status='error' AND (
                    ((instr(error,?) OR instr(error,?)) AND
                     (instr(error,'[WinError 2]') OR instr(error,'[WinError 5]') OR instr(error,'[WinError 32]')))
                    OR (stage IN ('faces','location','embedding') AND error LIKE 'UnicodeDecodeError:%utf-8%')
                    OR (stage='video' AND error LIKE 'argument should be a bytes-like object%Image%')
                )""", (cache, cache.replace('\\', '\\\\')))
        # Reset only the parents of failed frames that actually have work.
        self.db.execute("""UPDATE jobs SET status='pending',error=NULL WHERE status='error'
            AND stage IN ('embedding','faces','video') AND EXISTS (
              SELECT 1 FROM units u JOIN unit_jobs j ON j.unit_id=u.id
              WHERE u.asset_id=jobs.asset_id AND j.stage=jobs.stage AND j.file_version=jobs.file_version
              AND j.status='pending')""")

    def register(self, path: Path):
        from .folders import in_trash
        path = path.resolve()
        if in_trash(self.cfg.root.resolve(), path):
            raise ValueError('Нельзя индексировать корзину FotoArchive')
        relative = path.relative_to(self.cfg.root.resolve()).as_posix()
        info = path.stat()
        key = os.path.normcase(str(path))
        old = self.db.execute("SELECT * FROM assets WHERE path_key=?", (key,)).fetchone()
        if old and old["size"] == info.st_size and old["mtime_ns"] == info.st_mtime_ns:
            if not old["present"]:
                with self.db:
                    self.db.execute("UPDATE assets SET present=1 WHERE id=?", (old["id"],))
                    self.db.execute("UPDATE jobs SET status='pending',error=NULL WHERE asset_id=? AND status='error'", (old['id'],))
                    self.db.execute("""UPDATE unit_jobs SET status='pending',error=NULL WHERE status='error'
                        AND unit_id IN (SELECT id FROM units WHERE asset_id=?)""", (old['id'],))
                    self._enqueue(old["id"], old["version"])
            return old["id"], False
        version = old["version"] + 1 if old else 1
        with self.db:
            if old:
                asset_id = old["id"]
                self.db.execute("""UPDATE assets SET size=?,mtime_ns=?,version=?,present=1,metadata_ready=0,
                  content_hash=NULL,description='',observations_json=NULL,embed_version=NULL,caption_version=NULL,face_version=NULL,geo_version=NULL,
                  latitude=NULL,longitude=NULL,altitude=NULL,geo_text='',geo_source='',geo_json='{}',
                  updated_at=? WHERE id=?""", (info.st_size, info.st_mtime_ns, version, time.time(), asset_id))
                self._enqueue(asset_id, version)
                self.db.execute("DELETE FROM embeddings WHERE unit_id IN (SELECT id FROM units WHERE asset_id=?)", (asset_id,))
                self.db.execute("DELETE FROM faces WHERE asset_id=?", (asset_id,))
                self.db.execute("DELETE FROM geo_embeddings WHERE asset_id=?", (asset_id,))
                if path.suffix.lower() in VIDEO_FORMATS:
                    self.db.execute('DELETE FROM units WHERE asset_id=?', (asset_id,))
            else:
                result = self.db.execute("""INSERT INTO assets(source_id,relative_path,path_key,path,folder,filename,extension,size,mtime_ns,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""", (self.source_id, relative, key, str(path), Path(relative).parent.as_posix(), path.name, path.suffix.lower(), info.st_size, info.st_mtime_ns, time.time()))
                asset_id = result.lastrowid
                if path.suffix.lower() not in VIDEO_FORMATS:
                    self.db.execute("INSERT INTO units(id,asset_id,kind) VALUES(?,?,'photo')", (f"{asset_id}:photo", asset_id))
            self.db.execute('UPDATE assets SET media_kind=? WHERE id=?', ('video' if path.suffix.lower() in VIDEO_FORMATS else 'photo', asset_id))
            for stage, model in (("metadata", MEDIA_VERSION), ("embedding", EMBED_VERSION), ("caption", CAPTION_VERSION), ("faces", FACE_VERSION), ("location", GEO_VERSION)):
                self.db.execute("INSERT OR REPLACE INTO jobs(asset_id,stage,file_version,model_version) VALUES(?,?,?,?)", (asset_id, stage, version, model))
            if path.suffix.lower() in VIDEO_FORMATS:
                from .video_archive import pipeline_version
                self.db.execute("INSERT OR REPLACE INTO jobs(asset_id,stage,file_version,model_version) VALUES(?,'video',?,?)",
                                (asset_id, version, pipeline_version(self.cfg)))
            if old:
                self._enqueue(asset_id, version)
        return asset_id, True

    def _enqueue(self, asset_id, version, unit_id=None):
        units = [(unit_id,)] if unit_id else self.db.execute('SELECT id FROM units WHERE asset_id=?', (asset_id,)).fetchall()
        self.db.executemany("INSERT INTO outbox VALUES(?,?) ON CONFLICT(unit_id) DO UPDATE SET revision=outbox.revision+1", [(row[0], version) for row in units])

    def get(self, asset_id):
        row = self.db.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone()
        return dict(row) if row else None

    def job_asset(self, job):
        return self.media_units.asset_at(self.get(job['asset_id']), job.get('unit_id'))

    def current_job(self, job):
        if job.get('stage') == 'video':
            from .video_archive import pipeline_version
            if job.get('model_version') != pipeline_version(self.cfg):
                return False
        return self.db.execute('SELECT 1 FROM assets WHERE id=? AND version=? AND present=1',
                               (job['asset_id'], job['file_version'])).fetchone() is not None

    def next_job(self, stages=None, asset_id=None, *, video_search=False):
        row = None
        asset_clause = ' AND a.id=?' if asset_id is not None else ''
        for stage in (stages or ("metadata", "embedding", "location", "faces", "caption")):
            if stage == 'embedding' and video_search:
                # Sample the existing frame plan independently of slow AV captions.
                # A clip with no pending frame must not block later jobs.
                media_clause = """ AND (a.media_kind<>'video' OR EXISTS (
                    SELECT 1 FROM units u JOIN unit_jobs f ON f.unit_id=u.id
                    WHERE u.asset_id=a.id AND u.kind='frame' AND f.stage='embedding'
                    AND f.status='pending' AND f.file_version=a.version))"""
            elif stage in ('embedding', 'caption', 'faces'):
                media_clause = " AND (a.media_kind<>'video' OR NOT EXISTS(SELECT 1 FROM jobs v WHERE v.asset_id=a.id AND v.stage='video'))"
            else:
                media_clause = ''
            row = self.db.execute("""SELECT j.asset_id,j.stage,j.file_version,j.model_version FROM jobs j
              JOIN assets a ON a.id=j.asset_id WHERE j.status='pending' AND j.stage=? AND a.present=1
              AND j.file_version=a.version AND (j.stage='metadata' OR a.metadata_ready=1)"""+asset_clause+media_clause+
              " ORDER BY j.asset_id LIMIT 1", [stage]+([asset_id] if asset_id is not None else [])).fetchone()
            if row:
                break
        if not row:
            return None
        job = dict(row)
        with self.db:
            if job['stage'] in ('embedding', 'caption', 'faces') and self.get(job['asset_id'])['media_kind'] == 'video':
                job = self.media_units.claim(job)
                if job is None:
                    raise RuntimeError('Очередь кадров видео не согласована с очередью файла')
            self.db.execute("UPDATE jobs SET status='running',attempts=attempts+1 WHERE asset_id=? AND stage=?", (row["asset_id"], row["stage"]))
        return job

    def complete_metadata(self, job, metadata, thumbnail, content_hash):
        if not self.current_job(job):
            return
        asset_id = job["asset_id"]
        allowed = ("width", "height", "captured_at", "date_raw", "date_offset", "camera", "orientation", "metadata_json")
        with self.db:
            self.db.execute("UPDATE assets SET " + ",".join(f"{k}=?" for k in allowed) + ",pixels=?,thumbnail=?,content_hash=?,metadata_ready=1 WHERE id=? AND version=?",
                [metadata[k] for k in allowed] + [metadata["width"] * metadata["height"], str(thumbnail), content_hash, asset_id, job["file_version"]])
            self.db.execute('UPDATE assets SET duration_ms=? WHERE id=? AND version=?', (metadata.get('duration_ms', 0), asset_id, job['file_version']))
            from .live_photos import remember
            remember(self.db,asset_id,job['file_version'],metadata.get('live_content_id'),metadata.get('media_kind')=='video')
            self.media_units.create(job, metadata)
            indexed = self.db.execute('SELECT embed_version,face_version,geo_version FROM assets WHERE id=?',(asset_id,)).fetchone()
            if indexed and any(indexed):
                self._enqueue(asset_id, job["file_version"])

    def complete_embedding(self, job, vector, commit=True):
        import numpy as np
        if not self.current_job(job):
            return
        vector = np.asarray(vector, dtype=np.float32)
        from contextlib import nullcontext
        with self.db if commit else nullcontext():
            self.db.execute("INSERT OR REPLACE INTO embeddings VALUES(?,?,?,?,?)", (job.get('unit_id', f"{job['asset_id']}:photo"), job["file_version"], EMBED_VERSION, len(vector), vector.tobytes()))
            if not job.get('unit_id'):
                self.db.execute("UPDATE assets SET embed_version=? WHERE id=? AND version=?", (EMBED_VERSION, job["asset_id"], job["file_version"]))
            self._enqueue(job["asset_id"], job["file_version"], job.get('unit_id'))

    def complete_caption(self, job, result):
        if not self.current_job(job):
            return
        if not isinstance(result.get("description"), str) or not result["description"].strip():
            raise ValueError("Пустое описание модели")
        with self.db:
            if job.get('unit_id'):
                self.db.execute('UPDATE unit_details SET description=?,observations_json=? WHERE unit_id=? AND file_version=?',
                                (result['description'], json.dumps(result, ensure_ascii=False), job['unit_id'], job['file_version']))
            else:
                self.db.execute("UPDATE assets SET description=?,observations_json=?,caption_version=? WHERE id=? AND version=?", (result["description"], json.dumps(result, ensure_ascii=False), CAPTION_VERSION, job["asset_id"], job["file_version"]))
            self._enqueue(job["asset_id"], job["file_version"], job.get('unit_id'))

    def complete_location(self, job, location, vector=None):
        import numpy as np
        if not self.current_job(job):
            return
        with self.db:
            fields = ("latitude", "longitude", "altitude", "geo_text", "geo_source", "geo_json")
            self.db.execute("UPDATE assets SET " + ",".join(k + "=?" for k in fields) + ",geo_version=? WHERE id=? AND version=?",
                            [location[k] for k in fields] + [GEO_VERSION, job["asset_id"], job["file_version"]])
            self.db.execute("DELETE FROM geo_embeddings WHERE asset_id=?", (job["asset_id"],))
            if vector is not None:
                self.db.execute("INSERT INTO geo_embeddings VALUES(?,?,?,?,?)", (job["asset_id"], job["file_version"], EMBED_VERSION, GEO_VERSION, np.asarray(vector, dtype=np.float32).tobytes()))
            self.db.execute("UPDATE units SET location_json=? WHERE asset_id=?", (json.dumps(location, ensure_ascii=False), job["asset_id"]))
            self._enqueue(job["asset_id"], job["file_version"])

    def complete_faces(self, job, records, commit=True):
        import numpy as np
        if not self.current_job(job):
            return
        import hashlib
        version_key = hashlib.sha256(FACE_VERSION.encode()).hexdigest()[:10]
        prepared = []
        for number, face in enumerate(records):
            face_id = f"{job['asset_id']}:{job['file_version']}:{version_key}:{number}"
            if job.get('unit_id'):
                face_id += f":frame{job['timestamp_ms']}"
            target = self.cfg.data_dir / "faces" / str(job["asset_id"] // 1000) / (face_id.replace(":", "_") + ".webp")
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_suffix(".tmp")
            face["portrait"].save(temporary, format="WEBP", quality=90)
            temporary.replace(target)
            prepared.append((face_id, job["asset_id"], job["file_version"], FACE_VERSION,
                             json.dumps(face["box"]), json.dumps(face["landmarks"]), face["confidence"], face["vector"].astype(np.float32).tobytes(), str(target)))
        from contextlib import nullcontext
        with self.db if commit else nullcontext():
            if job.get('unit_id'):
                self.db.execute('DELETE FROM faces WHERE id IN (SELECT face_id FROM face_units WHERE unit_id=?)', (job['unit_id'],))
            else:
                self.db.execute("DELETE FROM faces WHERE asset_id=?", (job["asset_id"],))
            self.db.executemany("INSERT INTO faces VALUES(?,?,?,?,?,?,?,?,?)", prepared)
            if job.get('unit_id'):
                self.db.executemany('INSERT INTO face_units VALUES(?,?)', [(row[0], job['unit_id']) for row in prepared])
            else:
                self.db.execute("UPDATE assets SET face_version=? WHERE id=? AND version=?", (FACE_VERSION, job["asset_id"], job["file_version"]))
            self._enqueue(job["asset_id"], job["file_version"], job.get('unit_id'))

    def faces_for(self, asset_id, unit_id=None):
        return [dict(r) | {"box": json.loads(r["box_json"])} for r in self.db.execute("""SELECT f.id,f.asset_id,f.file_version,f.box_json,f.confidence,f.thumbnail
            FROM faces f JOIN assets a ON a.id=f.asset_id WHERE f.asset_id=? AND f.file_version=a.version AND f.model_version=?
            AND a.present=1 AND (? IS NULL OR f.id IN (SELECT face_id FROM face_units WHERE unit_id=?)) ORDER BY f.id""", (asset_id, FACE_VERSION, unit_id, unit_id))]

    def face_vector(self, face_id):
        import numpy as np
        row = self.db.execute("""SELECT f.vector FROM faces f JOIN assets a ON a.id=f.asset_id
            WHERE f.id=? AND f.file_version=a.version AND f.model_version=? AND a.present=1""", (face_id, FACE_VERSION)).fetchone()
        return np.frombuffer(row[0], dtype=np.float32).copy() if row else None

    def face_info(self, face_id):
        row = self.db.execute("""SELECT f.id,f.asset_id,f.file_version,f.thumbnail,f.box_json,a.filename,a.relative_path
            FROM faces f JOIN assets a ON a.id=f.asset_id
            WHERE f.id=? AND f.file_version=a.version AND f.model_version=? AND a.present=1""", (face_id, FACE_VERSION)).fetchone()
        if not row:
            return None
        result = dict(row) | {"box": json.loads(row["box_json"])}
        unit = self.db.execute('SELECT u.id unit_id,u.timestamp_ms FROM face_units f JOIN units u ON u.id=f.unit_id WHERE f.face_id=?', (face_id,)).fetchone()
        return result | (dict(unit) if unit else {})

    def finish_job(self, job, elapsed, error=None, source='local'):
        if not self.current_job(job):
            return
        observer = getattr(self, 'on_job_finished', None)
        previous = None
        if observer:
            if job.get('unit_id'):
                previous = self.db.execute('SELECT status FROM unit_jobs WHERE unit_id=? AND stage=? AND file_version=?',
                    (job['unit_id'],job['stage'],job['file_version'])).fetchone()
            else:
                previous = self.db.execute('SELECT status FROM jobs WHERE asset_id=? AND stage=? AND file_version=?',
                    (job['asset_id'],job['stage'],job['file_version'])).fetchone()
        with self.db:
            if job.get('unit_id') and job['stage'] == 'video':
                from .video_archive import finish
                finish(self, job, elapsed, error)
            elif job.get('unit_id'):
                self.media_units.finish(job, elapsed, error)
            else:
                self.db.execute("UPDATE jobs SET status=?,error=?,elapsed=? WHERE asset_id=? AND stage=? AND file_version=?", ("error" if error else "done", error, elapsed, job["asset_id"], job["stage"], job["file_version"]))
                if job['stage']=='metadata' and error:
                    self.db.execute("UPDATE jobs SET status='error',error=? WHERE asset_id=? AND stage='video' AND file_version=?",
                        (error,job['asset_id'],job['file_version']))
        if observer and previous and previous[0] != ('error' if error else 'done'):
            observer(job, error, source)

    def requeue_jobs(self, jobs):
        with self.db:
            self.db.executemany("UPDATE unit_jobs SET status='pending' WHERE unit_id=? AND stage=? AND file_version=? AND status='running'",
                                [(job['unit_id'], job['stage'], job['file_version']) for job in jobs if job.get('unit_id')])
            self.db.executemany("UPDATE jobs SET status='pending' WHERE asset_id=? AND stage=? AND file_version=? AND status='running'",
                                [(job['asset_id'],job['stage'],job['file_version']) for job in jobs])

    def retry_errors(self):
        with self.db:
            self.db.execute("UPDATE jobs SET status='pending',error=NULL WHERE status='error'")
            self.db.execute("UPDATE unit_jobs SET status='pending',error=NULL WHERE status='error'")

    def vector(self, asset_id, unit_id=None):
        import numpy as np
        row = self.db.execute("SELECT e.vector FROM embeddings e JOIN units u ON u.id=e.unit_id JOIN assets a ON a.id=u.asset_id WHERE u.asset_id=? AND a.present=1 AND e.file_version=a.version AND e.model_version=? AND (? IS NULL OR u.id=?) ORDER BY u.timestamp_ms LIMIT 1", (asset_id, EMBED_VERSION, unit_id, unit_id)).fetchone()
        return np.frombuffer(row[0], dtype=np.float32).copy() if row else None

    def browse(self, filters: Filters, offset=0, limit=200, literal_query=""):
        from .live_photos import display_sql, decorate
        where, params = display_sql(self,filters)
        if literal_query:
            where += " AND (instr(lower(filename),lower(?))>0 OR instr(lower(relative_path),lower(?))>0)"
            params += [literal_query, literal_query]
        source = filters.asset_source(self.db)
        total = self.db.execute(f"SELECT count(*) FROM {source} WHERE {where}", params).fetchone()[0]
        rows = self.db.execute(f"SELECT * FROM {source} WHERE {where} ORDER BY captured_at DESC,id DESC LIMIT ? OFFSET ?", params + [limit, offset])
        items = [dict(r) for r in rows]
        decorate(self,items)
        return items, total

    def stats(self, inventory_counts=None):
        from .video_archive import pipeline_version
        if inventory_counts and inventory_counts['registered'] == self.db.execute(
                "SELECT count(*) FROM assets WHERE present=1").fetchone()[0]:
            result = {k:inventory_counts[k] for k in ('metadata','embeddings','captions','faces','locations','unknown_dates')}
            result['total'] = inventory_counts['registered']
        else:
            result = dict(self.db.execute("""SELECT count(*) total,sum(metadata_ready) metadata,
              sum(embed_version=?) embeddings,sum(caption_version=? OR (media_kind='video' AND caption_version=?)) captions,
              sum(face_version=?) faces,sum(geo_version=?) locations,
              sum(metadata_ready=1 AND captured_at IS NULL) unknown_dates FROM assets NOT INDEXED WHERE present=1""",
              (EMBED_VERSION, CAPTION_VERSION,pipeline_version(self.cfg), FACE_VERSION, GEO_VERSION)).fetchone())
        result = {k: v or 0 for k, v in result.items()}
        result['detected_faces'] = self.db.execute("""SELECT count(*) FROM faces f INDEXED BY faces_asset
            JOIN assets a ON a.id=f.asset_id WHERE a.present=1 AND a.version=f.file_version
            AND f.model_version=?""", (FACE_VERSION,)).fetchone()[0]
        result['stage_errors'] = dict(self.db.execute("""SELECT j.stage,count(*) FROM jobs j
            JOIN assets a ON a.id=j.asset_id WHERE j.status='error' AND a.present=1
            AND j.file_version=a.version GROUP BY j.stage"""))
        result["errors"] = sum(result['stage_errors'].values())
        result["pending"] = self.db.execute("SELECT count(*) FROM jobs j JOIN assets a ON a.id=j.asset_id WHERE j.status IN ('pending','running') AND a.present=1 AND j.file_version=a.version").fetchone()[0]
        result["outbox"] = self.db.execute("SELECT count(*) FROM outbox").fetchone()[0]
        result['video_frames'] = {row['stage']: row['n'] for row in self.db.execute("SELECT j.stage,count(*) n FROM unit_jobs j JOIN units u ON u.id=j.unit_id JOIN assets a ON a.id=u.asset_id WHERE j.status='done' AND a.present=1 AND j.file_version=a.version GROUP BY j.stage")}
        result['video_frames']['total'] = self.db.execute("SELECT count(*) FROM units u JOIN assets a ON a.id=u.asset_id WHERE u.kind='frame' AND a.present=1").fetchone()[0]
        result['video_segments'] = dict(self.db.execute('''SELECT count(*) total,
            coalesce(sum(j.status='done'),0) done,coalesce(sum(j.status='running'),0) running,
            coalesce(sum(j.status='error'),0) errors FROM unit_jobs j JOIN units u ON u.id=j.unit_id
            JOIN assets a ON a.id=u.asset_id WHERE j.stage='video' AND a.present=1 AND j.file_version=a.version''').fetchone())
        result['video_files'] = dict(self.db.execute('''SELECT count(*) total,coalesce(sum(j.status='done'),0) done
            FROM jobs j JOIN assets a ON a.id=j.asset_id WHERE j.stage='video' AND a.present=1 AND j.file_version=a.version''').fetchone())
        return result

    def named_ids(self, query, filters):
        from .live_photos import display_sql
        if len(query.strip()) < 3:
            return
        where, params = display_sql(self,filters)
        literal = '"' + query.strip().replace('"', '""') + '"'
        yield from self.db.execute(
            f"SELECT a.id,a.version,NULL FROM asset_names CROSS JOIN assets a ON a.id=asset_names.rowid WHERE asset_names MATCH ? AND {where}",
            [literal] + params)

    def name_matches(self, query: str, filters: Filters, limit=200, offset=0):
        if len(query.strip()) < 3:
            return []
        from .live_photos import display_sql
        where, params = display_sql(self,filters)
        literal = '"' + query.strip().replace('"', '""') + '"'
        return [dict(row) for row in self.db.execute(
            f"SELECT a.* FROM asset_names CROSS JOIN assets a ON a.id=asset_names.rowid WHERE asset_names MATCH ? AND {where} ORDER BY a.id LIMIT ? OFFSET ?",
            [literal] + params + [limit, offset])]

    def facets(self):
        result = {}
        for field in ("folder", "camera", "extension"):
            result[field] = [r[0] for r in self.db.execute(f"SELECT DISTINCT {field} FROM assets WHERE present=1 AND {field}<>'' ORDER BY {field}")]
        result["date_bounds"] = list(self.db.execute("SELECT min(substr(captured_at,1,10)),max(substr(captured_at,1,10)) FROM assets WHERE present=1 AND metadata_ready=1").fetchone())
        return result

    def errors(self):
        records = [dict(r) for r in self.db.execute("SELECT a.path,j.stage,j.error FROM jobs j JOIN assets a ON a.id=j.asset_id WHERE j.status='error' AND a.present=1 ORDER BY a.id LIMIT 500")]
        from .video import timestamp_text
        for row in self.db.execute('''SELECT a.path,j.stage,j.error,u.timestamp_ms FROM unit_jobs j
            JOIN units u ON u.id=j.unit_id JOIN assets a ON a.id=u.asset_id WHERE j.status='error' AND a.present=1 LIMIT 500'''):
            records.append({'path': row['path'] + ' · кадр ' + timestamp_text(row['timestamp_ms']), 'stage': row['stage'], 'error': row['error']})
        return records


def enumerate_source(cfg: Settings, skip_includes=()):
    """Yield bounded directory entries only in explicitly enabled subtrees."""
    from .folders import in_trash
    root = cfg.root.resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Источник недоступен: {root}. Каталог сохранён.")
    visited = set()
    skip = {(root / include).resolve() for include in skip_includes}
    for include in cfg.includes:
        selected = (root / include).resolve()
        if not selected.is_relative_to(root):
            raise ValueError("Папка находится вне источника")
        if not selected.is_dir():
            raise FileNotFoundError(f"Папка недоступна: {selected}")
        stack = [selected]
        while stack:
            folder = stack.pop()
            if folder in visited or folder in skip or in_trash(root, folder):
                continue
            visited.add(folder)
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.is_symlink() or getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0) & 0x400:
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        path = Path(entry.path)
                        yield path, format_key(path) in SUPPORTED
