"""Resumable imports from Photos. A received Live Photo is one atomic item.

The desktop snapshot and its read-only originals are never modified. The
import worker publishes checked originals. A separate worker builds previews.
"""
from contextlib import closing
from datetime import datetime
import errno
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
from threading import Lock
import time
from fotoarchive.config import VIDEO_FORMATS
from . import grid, import_stacks, visibility, selections
from .import_stacks import BASE, CAPTURE, ORDER_HINT

from .library import CARD, SORTS, detail_coordinates, filters, number, project, safe_file, string, strings

CHUNK = 4 * 1024**2
RESERVE = 20 * 1024**3
MOVIES = {'.mov', '.mp4', '.m4v'}
PHOTOS = {'.heif', '.heic', '.jpeg', '.jpg', '.png', '.gif', '.webp', '.dng',
          '.avif', '.tif', '.tiff', '.bmp'}
JPEG_SUFFIXES = {'.jpg', '.jpeg'}
# Photos sometimes supplies a generic JPG name for another still image.
# Only a decoder we already allow can supply the replacement suffix.
STILL_SUFFIX = {'HEIF': '.heic', 'PNG': '.png', 'GIF': '.gif', 'WEBP': '.webp',
                'BMP': '.bmp', 'TIFF': '.tif', 'AVIF': '.avif'}
DIGEST = re.compile('[a-f0-9]{64}')
ASCII_FOLD = str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')


class TransferError(Exception):
    def __init__(self, status, reason, *, role=None, detail=None):
        self.status = status
        self.role = role
        self.detail = detail
        super().__init__(reason)

    def response(self):
        return {k: v for k, v in (('error', str(self)), ('role', self.role), ('detail', self.detail)) if v}


class MediaRejection(ValueError):
    """Fixed diagnostic codes only. No exception messages, filenames or paths."""


class InvalidResource(ValueError):
    def __init__(self, role, reason):
        self.problem = TransferError(400, reason, role=role)
        super().__init__(reason)


def digest(value):
    if not isinstance(value, str) or not DIGEST.fullmatch(value):
        raise ValueError('digest')
    return value


def manifest(data):
    files = data.get('files')
    if not isinstance(files, list) or not 1 <= len(files) <= 2:
        raise ValueError('resources')
    parts = {}
    for entry in files:
        if not isinstance(entry, dict):
            raise ValueError('resource')
        role = string(entry, 'role')
        if role not in ('main', 'motion') or role in parts:
            raise ValueError('role')
        try:
            filename = string(entry, 'filename', 250)
        except ValueError as exc:
            raise InvalidResource(role, 'invalid_filename') from exc
        ext = Path(filename).suffix.lower()
        if not filename or any(c in filename for c in '/\\:*?"<>|') or filename.startswith('.'):
            raise InvalidResource(role, 'invalid_filename')
        if ext not in (MOVIES | PHOTOS if role == 'main' else {'.mov'}):
            raise InvalidResource(role, 'unsupported_format')
        parts[role] = dict(filename=filename, ext=ext, size=number(entry.get('size'), 1, 128 * 1024**3),
                           sha256=digest(string(entry, 'sha256', 64).lower()))
    if 'main' not in parts or ('motion' in parts and parts['main']['ext'] in MOVIES):
        raise ValueError('Live Photo needs one still')
    # PhotoKit identifiers, export names and dates can change between devices.
    key = [(name, p['size'], p['sha256']) for name, p in sorted(parts.items())]
    uid = hashlib.sha256(json.dumps(key).encode()).hexdigest()
    captured = string(data, 'captured_at', 40) if data.get('captured_at') else ''
    if captured:
        captured = datetime.fromisoformat(captured).isoformat(timespec='seconds')
    spec = dict(parts=parts, captured_at=captured)
    if 'directory' in data:
        # A vault also requires its own reservation for the root folder.
        directory = string(data, 'directory', 990)
        if ('\\' in directory or any(not part.strip() or part in ('.', '..') or ':' in part
                                     for part in directory.split('/'))):
            raise ValueError('directory')
        spec['directory'] = directory
    return uid, spec


def check_space(folder, amount):
    if shutil.disk_usage(folder).free < RESERVE + amount:
        raise TransferError(507, 'disk_space')


def sync_dir(folder):
    if os.name == 'posix':
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def inspect_resource(path):
    """Validate the container and metadata before publishing either half of a pair."""
    from fotoarchive.media import metadata_from_image, read_media
    from PIL import Image
    if path.suffix in MOVIES:
        import av
        with path.open('rb') as stream:
            if stream.read(8)[4:] not in (b'ftyp', b'wide', b'mdat', b'moov', b'free'):
                raise MediaRejection('invalid_container')
            stream.seek(0)
            with av.open(stream, format='mov', options={'enable_drefs': '0'}) as container:
                video = next(iter(container.streams.video), None)
                if video is None:
                    raise MediaRejection('no_video')
                if not 0 < video.width * video.height <= 64_000_000:
                    raise MediaRejection('invalid_dimensions')
    elif path.suffix == '.dng':
        with path.open('rb') as stream:
            if stream.read(4) not in (b'II*\0', b'MM\0*'):
                raise MediaRejection('invalid_container')
    else:
        with Image.open(path, formats=('JPEG', 'PNG', 'GIF', 'WEBP', 'BMP', 'HEIF', 'TIFF', 'AVIF')) as image:
            if image.width * image.height > 100_000_000:
                raise MediaRejection('invalid_dimensions')
            # The JPEG plugin reports an MPF JPEG with auxiliary frames as
            # MPO. Keep its original name and all frames, including gain maps.
            detected = 'JPEG' if image.format == 'MPO' else image.format
            corrected = None
            if Image.registered_extensions().get(path.suffix) != detected:
                if path.suffix not in JPEG_SUFFIXES or detected not in STILL_SUFFIX:
                    raise MediaRejection('format_mismatch')
                # Require a decodable primary frame before correcting a name.
                # Do not let an image become a movie, a RAW or a Live clip.
                image.load()
                corrected = STILL_SUFFIX[detected]
            # Keep full decoding off the normal JPEG/HEIF upload path.
            if corrected or detected in ('JPEG', 'HEIF', 'AVIF'):
                try:
                    data = metadata_from_image(image, load_pixels=False)
                except (ValueError, KeyError, TypeError, OverflowError, SyntaxError):
                    # Camera tags are optional. A broken EXIF field alone must
                    # not prevent a readable, verified image from arriving.
                    image.load()
                    data = dict(width=image.width, height=image.height)
                else:
                    if not corrected:
                        image.verify()
                if corrected:
                    data['corrected_suffix'] = corrected
                return data
    # Keep the existing decoder validation for movies, RAW and other formats.
    # This also verifies the duration and decodability of Live Photo motion.
    data, poster = read_media(path)
    poster.close()
    return data


class PhoneInbox:
    def __init__(self, root, *, archive_id=None, check_root=None):
        self.root = Path(root)
        # A vault is explicitly provisioned. Old installations retain their
        # layout and are never scanned just because a directory is named Media.
        storage = self.root.resolve()
        self.media = storage/'Media' if (storage.parent/'.fotoarchive-vault').is_file() else None
        if self.media:
            self.root = storage
        self.unified = bool(self.media and (storage/'.catalog-v2').is_file())
        self.originals = self.media/('IPhoneUpload' if self.unified else 'FotoArchive-Uploads') if self.media else self.root/'originals'
        self.scanning = False
        self.scan_pending = 0
        self.scan_recent = []
        self.archive_id = archive_id
        self.check_root = check_root
        self.database = self.root / ('catalog.sqlite3' if self.unified else 'imports.sqlite3')
        self.writer = Lock()
        self.render_lock = Lock()
        self.rendering = False
        self.recent_previews = []
        self.init_lock = Lock()
        self.burst_lock = Lock()
        self.burst_view = None
        self.initialized = False
        self.video_locks = [Lock() for _ in range(8)]

    def create_private(self):
        """Only for a brand new directory, before committing its account."""
        if not self.archive_id:
            raise ValueError('missing archive identifier')
        if self.media:
            self.media.mkdir(mode=0o700)
            (self.root/'.catalog-v2').write_text('2\n',encoding='ascii')
            self.unified = True
            self.originals = self.media/'IPhoneUpload'
            self.database = self.root/'catalog.sqlite3'
        self.database.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute('CREATE TABLE archive_identity(archive_id TEXT PRIMARY KEY NOT NULL)')
            db.execute('INSERT INTO archive_identity VALUES (?)', (self.archive_id,))
        self._open().close()

    def _connect(self):
        if self.check_root and self.check_root() != self.root:
            raise FileNotFoundError
        private = self.archive_id is not None
        if self.database.is_symlink() or ((private or self.database.exists()) and
                                           self.database.stat().st_nlink != 1):
            raise FileNotFoundError
        # A missing personal DB must never be recreated or adopted on access.
        mode = 'rw' if private or self.unified else 'rwc'
        db = sqlite3.connect(self.database.absolute().as_uri() + '?mode=' + mode,
                             uri=True, isolation_level=None)
        try:
            # Check this connection before any writes, even for an already warm inbox.
            # The original owner's existing database has no private archive marker.
            tagged = db.execute("SELECT 1 FROM sqlite_master WHERE name='archive_identity'").fetchone()
            if bool(tagged) != private or (private and db.execute(
                    'SELECT archive_id FROM archive_identity LIMIT 2').fetchall() != [(self.archive_id,)]):
                raise FileNotFoundError
        except Exception:
            db.close()
            raise
        return db

    def _open(self):
        if not self.initialized:
            with self.init_lock:
                if not self.initialized:
                    if self.archive_id is None:
                        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
                    with closing(self._connect()) as db:
                        db.executescript('''
                            PRAGMA journal_mode=WAL;
                            CREATE TABLE IF NOT EXISTS hidden_folders(path TEXT NOT NULL PRIMARY KEY);
                            CREATE TABLE IF NOT EXISTS folder_batches(
                                source TEXT NOT NULL, signature TEXT NOT NULL, target TEXT NOT NULL,
                                inode INTEGER NOT NULL, token TEXT UNIQUE NOT NULL, PRIMARY KEY(source,signature));
                            CREATE TABLE IF NOT EXISTS imports(
                                id INTEGER PRIMARY KEY, uid TEXT NOT NULL UNIQUE,
                                spec TEXT NOT NULL, updated INTEGER NOT NULL, item TEXT);
                            CREATE INDEX IF NOT EXISTS available ON imports(id) WHERE item IS NOT NULL;
                            CREATE INDEX IF NOT EXISTS pending ON imports(updated) WHERE item IS NULL;
                            CREATE INDEX IF NOT EXISTS phone_main ON imports(json_extract(spec,'$.parts.main.sha256')) WHERE item IS NOT NULL;
                            CREATE INDEX IF NOT EXISTS phone_motion ON imports(json_extract(spec,'$.parts.motion.sha256')) WHERE item IS NOT NULL;
                            CREATE TABLE IF NOT EXISTS preview_jobs(
                                id INTEGER PRIMARY KEY, due INTEGER NOT NULL DEFAULT 0,
                                failures INTEGER NOT NULL DEFAULT 0);
                            CREATE INDEX IF NOT EXISTS preview_due ON preview_jobs(due,id);
                            CREATE TABLE IF NOT EXISTS processing_flags(
                                stage TEXT PRIMARY KEY, enabled INTEGER NOT NULL);
                            CREATE TABLE IF NOT EXISTS analysis(
                                stage TEXT NOT NULL, asset INTEGER NOT NULL, version INTEGER NOT NULL,
                                model TEXT NOT NULL, offset_ms INTEGER NOT NULL DEFAULT 0,
                                state TEXT NOT NULL DEFAULT 'pending', value BLOB,
                                PRIMARY KEY(stage,asset,version,model,offset_ms));
                            CREATE INDEX IF NOT EXISTS analysis_status ON analysis(stage,state,asset);
                            CREATE INDEX IF NOT EXISTS analysis_dashboard ON analysis(stage,state,model)
                                WHERE state<>'segment';
                            CREATE TABLE IF NOT EXISTS gpu_inputs(
                                asset INTEGER NOT NULL, version INTEGER NOT NULL,
                                variant TEXT NOT NULL, offset_ms INTEGER NOT NULL,
                                size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, blob TEXT NOT NULL,
                                more_ms INTEGER, PRIMARY KEY(asset,version,variant,offset_ms));
                            CREATE TABLE IF NOT EXISTS disk_files(
                                path TEXT PRIMARY KEY, size INTEGER NOT NULL,
                                mtime INTEGER NOT NULL, uid TEXT, error INTEGER NOT NULL);
                            CREATE TABLE IF NOT EXISTS disk_retries(
                                path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime INTEGER NOT NULL,
                                attempts INTEGER NOT NULL, due INTEGER NOT NULL);
                            CREATE INDEX IF NOT EXISTS phone_taken ON imports(
                                coalesce(nullif(json_extract(item,'$.captured_at'),''),json_extract(spec,'$.captured_at'),''),
                                id) WHERE item IS NOT NULL;
                            CREATE INDEX IF NOT EXISTS phone_only ON imports(id)
                                WHERE item IS NOT NULL AND json_extract(spec,'$.directory') IS NULL;
                            CREATE INDEX IF NOT EXISTS receipt_sizes ON imports(
                                json_extract(item,'$.media_kind'),json_extract(spec,'$.parts.main.size'),
                                json_extract(spec,'$.parts.motion.size')) WHERE item IS NOT NULL;
                        ''')
                        # The presence of attempts is the migration marker. Commit
                        # the backfill with it so restarts never reset a retry budget.
                        db.execute('BEGIN IMMEDIATE')
                        if 'attempts' not in {r[1] for r in db.execute('PRAGMA table_info(analysis)')}:
                            db.execute('ALTER TABLE analysis ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0')
                            db.execute('ALTER TABLE analysis ADD COLUMN retry_at INTEGER NOT NULL DEFAULT 0')
                            db.execute("ALTER TABLE analysis ADD COLUMN error_code TEXT NOT NULL DEFAULT ''")
                            db.execute('ALTER TABLE analysis ADD COLUMN isolated INTEGER NOT NULL DEFAULT 0')
                            db.execute("""UPDATE analysis SET state='retry',attempts=1,error_code='previous'
                                          WHERE state='failed'""")
                        db.commit()
                        if self.unified and self.archive_id is None:
                            grid.install(db)
                        import_stacks.initialize(db)
                        selections.initialize(db)
                    self.initialized = True
        db = self._connect()
        db.row_factory = sqlite3.Row
        return db

    def _folder(self, uid, ready):
        folder = (self.originals if ready else self.root/'partial') / uid[:2] / uid
        if ready and self.unified:
            receipt = self.root/'receipts'/uid[:2]/uid
            if receipt.exists():
                folder = receipt
        if (self.check_root or self.media) and folder.resolve() != folder:
            raise FileNotFoundError
        return folder

    def resource(self, folder, role, part):
        if 'local' not in part:
            return safe_file(folder/(role+part['ext']),folder,PHOTOS|MOVIES)
        if not self.media:
            raise FileNotFoundError
        from .disk import local_file
        path, st = local_file(self,part['local'])
        if (st.st_size,st.st_mtime_ns)!=(part['size'],part['mtime']):
            raise FileNotFoundError
        return path

    @staticmethod
    def _lookup(db, uid):
        row = db.execute('SELECT * FROM imports WHERE uid=?', (digest(uid),)).fetchone()
        if not row:
            raise FileNotFoundError
        return row

    def _published(self, db, row):
        if row['item']:
            return json.loads(row['item'])
        # Recovery after a crash between atomic rename and SQLite commit.
        final = self._folder(row['uid'], True)
        if final.is_dir():
            item = json.loads((final / 'item.json').read_text(encoding='utf-8'))
            self._publish(db, row, item)
            return item

    def _publish(self, db, row, item):
        # A committed original and its preview job always survive together.
        # The same code recovers a rename that preceded a process restart.
        uid = row['uid']
        folder = self._folder(uid, True)
        spec = json.loads(row['spec'])
        main = spec['parts']['main']
        ext = item['extension']
        if main['ext'] != ext:
            # item.json is durable before this rename, so recovery can finish
            # either side of it. Never rename a partial or overwrite a file.
            if main['ext'] not in JPEG_SUFFIXES or ext not in STILL_SUFFIX.values():
                raise TransferError(409, 'inconsistent_storage')
            old, new = folder / ('main' + main['ext']), folder / ('main' + ext)
            if old.exists():
                if new.exists():
                    raise TransferError(409, 'inconsistent_storage')
                old.rename(new)
            else:
                # Recovery after a rename but before the SQLite commit. Only
                # the previously verified bytes may complete this receipt.
                if not new.is_file() or new.stat().st_size != main['size']:
                    raise TransferError(409, 'inconsistent_storage')
                with safe_file(new, folder, PHOTOS).open('rb') as original:
                    if hashlib.file_digest(original, 'sha256').hexdigest() != main['sha256']:
                        raise TransferError(409, 'inconsistent_storage')
            sync_dir(folder)
            main.update(original_filename=main['filename'], filename=item['filename'], ext=ext)
        if 'folder_token' in spec:
            from .folders import publish
            publish(self,db,spec,item,folder)
        needs_render = not all((folder / name).is_file() for name in ('preview.jpg', 'thumb.jpg'))
        db.execute('BEGIN IMMEDIATE')
        with db:
            if 'folder_token' in spec:
                db.execute('INSERT INTO disk_files VALUES (?,?,?,?,0)',
                           (main['local'],main['size'],main['mtime'],uid))
            db.execute('UPDATE imports SET item=?,spec=?,updated=? WHERE uid=?',
                       (json.dumps(item), json.dumps(spec), int(time.time()), uid))
            import_stacks.publish(db, row['id'])
            if needs_render:
                db.execute('INSERT OR IGNORE INTO preview_jobs(id) SELECT id FROM imports WHERE uid=?', (uid,))

    def _expire(self, db):
        # Only unfinished parts can expire. Never remove a published original.
        for row in db.execute('SELECT * FROM imports WHERE item IS NULL AND updated<? LIMIT 16',
                              (int(time.time()) - 30 * 86400,)).fetchall():
            if self._published(db, row):
                continue
            stage = self._folder(row['uid'], False)
            if stage.is_dir():
                shutil.rmtree(stage)
            db.execute('DELETE FROM imports WHERE uid=? AND item IS NULL', (row['uid'],))

    def begin(self, data):
        uid, spec = manifest(data)
        with self.writer, closing(self._open()) as db:
            from .folders import route, existing
            uid = route(self,db,spec,data,uid)
            row = db.execute('SELECT * FROM imports WHERE uid=?', (uid,)).fetchone()
            if not row:
                if 'folder_token' in spec and existing(self,db,spec):
                    return dict(upload_id=uid,complete=True,offsets={'main':spec['parts']['main']['size']},
                                chunk_size=CHUNK)
                self._expire(db)
                if db.execute('SELECT count(*) FROM imports WHERE item IS NULL').fetchone()[0] >= 1024:
                    raise TransferError(429, 'pending_limit')
                check_space(self.root, sum(p['size'] for p in spec['parts'].values()))
                db.execute('INSERT INTO imports(id,uid,spec,updated) SELECT high+1,?,?,? FROM receipt_counter WHERE singleton=1',
                           (uid, json.dumps(spec), int(time.time())))
                row = self._lookup(db, uid)
            done = self._published(db, row)
            folder = self._folder(uid, bool(done))
            if done and not row['item']:
                row = self._lookup(db, uid)  # publication recovery may have corrected the suffix
            if not done:
                folder.mkdir(parents=True, exist_ok=True)
                # If validation rejected a mislabeled file, a new begin with
                # its correct extension can reuse the already verified bytes.
                prior = json.loads(row['spec'])
                for role, part in prior['parts'].items():
                    old = folder / (role + part['ext'])
                    new = folder / (role + spec['parts'][role]['ext'])
                    if old != new and old.is_file():
                        old.rename(new)
                db.execute('UPDATE imports SET updated=?,spec=? WHERE uid=?',
                           (int(time.time()), json.dumps(spec), uid))
                row = self._lookup(db, uid)
            offsets = {}
            for role, part in json.loads(row['spec'])['parts'].items():
                path = self.resource(folder,role,part) if done else folder / (role + part['ext'])
                size = path.stat().st_size if path.is_file() else 0
                if size > part['size'] or (done and size != part['size']):
                    raise TransferError(409, 'inconsistent_storage')
                if done:
                    with path.open('rb') as original:
                        if hashlib.file_digest(original, 'sha256').hexdigest() != part['sha256']:
                            raise TransferError(409, 'inconsistent_storage')
                offsets[role] = size
            return dict(upload_id=uid, complete=bool(done), offsets=offsets, chunk_size=CHUNK)

    def chunk(self, uid, role, offset, data):
        if not 0 < len(data) <= CHUNK:
            raise TransferError(413, 'chunk_size')
        number(offset, 0)
        with self.writer, closing(self._open()) as db:
            row = self._lookup(db, uid)
            part = json.loads(row['spec'])['parts'].get(role)
            if not part or self._published(db, row) or offset + len(data) > part['size']:
                raise TransferError(409, 'check_offset')
            path = self._folder(uid, False) / (role + part['ext'])
            check_space(self.root, len(data))
            with path.open('ab') as stream:
                if stream.tell() != offset:
                    raise TransferError(409, 'check_offset')
                stream.write(data)
                stream.flush()
                if stream.tell() == part['size']:
                    os.fsync(stream.fileno())
            db.execute('UPDATE imports SET updated=? WHERE uid=?', (int(time.time()), uid))
            return dict(offset=offset + len(data))

    def finish(self, uid):
        with self.writer, closing(self._open()) as db:
            row = self._lookup(db, uid)
            item = self._published(db, row)
            if not item:
                item = self._verify(row)
                self._publish(db, row, item)
            return dict(id=item['id'], complete=True)

    def _verify(self, row):
        spec = json.loads(row['spec'])
        uid, parts = row['uid'], spec['parts']
        stage, final = self._folder(uid, False), self._folder(uid, True)
        if 'folder_token' in spec:
            final = self.root/'receipts'/uid[:2]/uid
            if final.resolve()!=final:
                raise FileNotFoundError
        paths = {role: stage / (role + p['ext']) for role, p in parts.items()}
        for name, path in paths.items():
            if not path.is_file() or path.stat().st_size != parts[name]['size']:
                raise TransferError(409, 'incomplete')
        check_space(self.root, 16 * 1024**2)
        for name, path in paths.items():
            with path.open('rb') as stream:
                actual = hashlib.file_digest(stream, 'sha256').hexdigest()
            if actual != parts[name]['sha256']:
                path.unlink()
                raise TransferError(422, 'checksum', role=name)
        main = parts['main']
        video = main['ext'] in MOVIES
        role = 'motion' if 'motion' in parts else 'main'
        try:
            if 'motion' in parts:
                motion = inspect_resource(paths['motion'])
                if motion['duration_ms'] > 60000:
                    raise MediaRejection('motion_too_long')
                role = 'main'
            meta = inspect_resource(paths['main'])
        except MediaRejection as exc:
            raise TransferError(422, 'unreadable_media', role=role, detail=str(exc)) from exc
        except ImportError as exc:
            raise TransferError(503, 'decoder_unavailable', role=role) from exc
        except Exception as exc:
            if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EIO):
                raise
            raise TransferError(422, 'unreadable_media', role=role) from exc
        aid = BASE + 2 * row['id']
        filename, ext = main['filename'], main['ext']
        if corrected := meta.get('corrected_suffix'):
            filename = Path(filename).stem[:250 - len(corrected)] + corrected
            ext = corrected
        folder = (spec['directory'] if 'folder_token' in spec else
                  'С диска/' + spec['directory'] if 'directory' in spec else 'С iPhone')
        item = dict(id=aid, version=1, folder=folder, filename=filename,
                    extension=ext, media_kind='video' if video else 'photo',
                    width=meta['width'], height=meta['height'], size=main['size'],
                    captured_at=meta.get('captured_at') or spec.get('captured_at') or None,
                    duration_ms=meta.get('duration_ms') or 0, camera=meta.get('camera') or '',
                    timestamp_ms=0, stack_count=1, stack_expanded=False)
        if 'motion' in parts:
            item.update(live_id=aid+1, live_version=1, live_filename=parts['motion']['filename'])
        with (stage / 'item.json').open('w', encoding='utf-8') as stream:
            json.dump(item, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        sync_dir(stage)
        final.parent.mkdir(parents=True, exist_ok=True)
        stage.rename(final)
        sync_dir(final.parent)
        return item

    @staticmethod
    def previews_enabled(db):
        return not db.execute("""SELECT 1 FROM processing_flags
            WHERE stage IN ('all','preview') AND enabled=0 LIMIT 1""").fetchone()

    def render_next(self):
        """One persistent job at a time, including unfinished work after restart."""
        if not self.database.is_file():
            return False
        with closing(self._open()) as db:
            if not self.previews_enabled(db):
                return False
            row = db.execute('''SELECT imports.* FROM preview_jobs JOIN imports USING(id)
                                WHERE due<=? AND failures<=3 ORDER BY due,id LIMIT 1''', (int(time.time()),)).fetchone()
        if row is None:
            return False
        try:
            self._render(row)
        except TransferError as exc:
            logging.getLogger(__name__).warning('Phone preview postponed (%d)', exc.status)
        return True

    def _render(self, row):
        # A visible tile can jump the backlog. No decoder or waiting reader
        # holds the upload lock, an SQLite transaction or the event loop.
        from fotoarchive.media import open_rgb
        folder = self._folder(row['uid'], True)
        if self.unified and 'local' in json.loads(row['spec'])['parts']['main']:
            folder = self.root/'receipts'/row['uid'][:2]/row['uid']
            if folder.resolve()!=folder:
                raise FileNotFoundError
        with self.render_lock, closing(self._open()) as db:
            if not db.execute('SELECT 1 FROM imports WHERE id=? AND uid=? AND item IS NOT NULL',
                              (row['id'],row['uid'])).fetchone():
                raise FileNotFoundError
            job = db.execute('SELECT due FROM preview_jobs WHERE id=?', (row['id'],)).fetchone()
            if not self.previews_enabled(db) or (job and job['due'] > time.time()):
                raise TransferError(503, 'preview_pending')
            try:
                self.rendering = True
                if not all((folder / name).is_file() for name in ('preview.jpg', 'thumb.jpg')):
                    main = json.loads(row['spec'])['parts']['main']
                    path = self.resource(folder,'main',main)
                    if 'local' in main:
                        folder.mkdir(mode=0o700,parents=True,exist_ok=True)
                    check_space(folder, 16 * 1024**2)
                    with open_rgb(path) as poster:
                        for name, side in [('preview.jpg', 2560), ('thumb.jpg', 448)]:
                            poster.thumbnail((side, side))
                            _save_preview(poster, folder / name)
                    sync_dir(folder)
            except Exception as exc:
                db.execute('''INSERT INTO preview_jobs(id,due,failures) VALUES(?,?,1)
                              ON CONFLICT(id) DO UPDATE SET failures=failures+1,
                              due=?+min(3600,30 << min(failures+1,7))''',
                           (row['id'], int(time.time())+30, int(time.time())))
                raise TransferError(503, 'preview_pending') from exc
            finally:
                self.rendering = False
            db.execute('DELETE FROM preview_jobs WHERE id=?', (row['id'],))
            now = time.monotonic()
            self.recent_previews = [t for t in self.recent_previews if t>now-60]+[now]

    def page(self, offset, limit):
        number(offset, 0, 10000000)
        number(limit, 1, 200)
        with closing(self._open()) as db:
            db.execute('BEGIN')
            where = "item IS NOT NULL AND json_extract(spec,'$.directory') IS NULL"
            where = selections.imported_where('', where, [])
            total = db.execute(f'SELECT count(*) FROM imports WHERE {where}').fetchone()[0]
            rows = db.execute(f'SELECT item,{CAPTURE} FROM imports WHERE {where} ORDER BY id DESC LIMIT ? OFFSET ?',
                              (limit, offset))
            items = [self._card(r) for r in rows]
        return dict(items=items, total=total, files=total, more=offset + len(items) < total, offset=offset)

    @staticmethod
    def _card(row):
        data = json.loads(row[0])
        if row[1]:
            data['captured_at'] = row[1]
        return project(data, CARD + ('live_filename',))

    def catalog_page(self, library, data):
        """Merge two read-only views. Keep the desktop snapshot and search index untouched."""
        hidden = visibility.snapshot(self)
        expanded = strings(data,'expanded',512)
        grouping = (data.get('stacks',True) is True and data.get('import_stacks',True) is True
                    and not data.get('q') and data.get('media_kind')!='video')
        # A burst occupies the sort position of its first match, even on a
        # page starting halfway through the expanded burst in either source.
        anchors = {}
        data = dict(data,expanded=[k for k in expanded if not k.startswith('i:')])
        data[ORDER_HINT] = anchors
        if library is None:
            filters(data)
            base = dict(items=[], files=0, total=0, more=False, offset=number(data.get('offset',0),0,10000000))
            number(data.get('limit',72),1,160)
            if (data.get('sort') or 'newest') not in (*SORTS, 'relevance'):
                raise ValueError('sort')
        else:
            base = library.page(data,hidden)
        if (library is not None and data.get('q')) or any(data.get(k) for k in ('people', 'examples', 'similar',
                                     'place', 'geo_bounds', 'has_gps', 'rejected')):
            return base
        if not self.database.is_file():
            return base | {'phone_total': 0}
        sort = data.get('sort') or 'newest'
        if sort == 'relevance':
            sort = 'newest'
        order = {'newest': CAPTURE+' DESC,id DESC', 'oldest': CAPTURE+',id',
                 'name': "json_extract(item,'$.filename') COLLATE NOCASE,id", 'added': 'id DESC'}[sort]
        criteria = ['item IS NOT NULL']
        params = []
        if folder := string(data,'folder',1024).strip('/'):
            criteria.append("instr(json_extract(item,'$.folder') || '/',?)=1")
            params.append(folder + '/')
        if query := string(data,'q',360):
            criteria.append("instr(fold(json_extract(item,'$.filename') || ' ' || json_extract(item,'$.folder')),?)>0")
            params.append(query.casefold())
        for field in ('media_kind', 'extension', 'camera'):
            if data.get(field):
                criteria.append(f"json_extract(item,'$.{field}')=?")
                params.append(data[field])
        if data.get('unknown_date') is True:
            criteria.append(CAPTURE+"=''")
        else:
            for key, op in (('date_from', '>='), ('date_to', '<=')):
                if data.get(key):
                    criteria.append(f"({CAPTURE}<>'' AND substr({CAPTURE},1,10){op}?)")
                    params.append(data[key])
        where = selections.imported_where(string(data,'collection_id',64), ' AND '.join(criteria), params)
        offset, limit = base['offset'], data.get('limit', 72)
        with closing(self._open()) as db:
            db.create_function('fold', 1, str.casefold)
            import_stacks.repair(db)
            db.execute('BEGIN')
            where += visibility.import_clause(db, hidden)
            revision = db.execute('SELECT revision FROM burst_state').fetchone()[0]
            key = (revision,where,tuple(params),order,hidden,grouping)
            with self.burst_lock:
                view = self.burst_view
                if view is None or view.key != key:
                    view = self.burst_view = import_stacks.View(db,key,where,params,order,grouping)
                visible, opened = view.expand(expanded if grouping else ())
            count, files = len(visible), view.files
            if not count:
                return base | {'phone_total': 0, 'phone_revision':revision}

            def phone(start, amount):
                return view.page(db,self._card,start,amount,visible,opened,anchors)

            def desktop(start, amount):
                if start >= base['total']:
                    return []
                if start == offset and amount <= limit:
                    return base['items'][:amount]
                return library.page(dict(data, offset=start, limit=amount),hidden)['items']

            def earlier(a, b):
                a, b = anchors.get(a['id'],a), anchors.get(b['id'],b)
                if sort == 'added':
                    return a['id'] > b['id']
                if sort == 'name':
                    return (a['filename'].translate(ASCII_FOLD), a['id']) < (b['filename'].translate(ASCII_FOLD), b['id'])
                x, y = (a.get('captured_at') or '', a['id']), (b.get('captured_at') or '', b['id'])
                return x < y if sort == 'oldest' else x > y

            total = base['total'] + count
            result = dict(total=total, files=base['files']+files, offset=offset, more=offset+limit < total,
                          phone_total=files, phone_revision=revision, items=[])
            if offset >= total:
                return result
            # Binary partition: count the phone items before this page. Never
            # load the preceding photos into memory, even at a deep offset.
            low, high = max(0, offset-base['total']), min(count, offset)
            while low < high:
                middle = (low+high)//2
                if earlier(phone(middle, 1)[0], desktop(offset-middle-1, 1)[0]):
                    low = middle + 1
                else:
                    high = middle
            left = phone(low, limit)
            right = desktop(offset-low, limit)
            i = j = 0
            while len(result['items']) < limit and (i < len(left) or j < len(right)):
                if j == len(right) or (i < len(left) and earlier(left[i], right[j])):
                    result['items'].append(left[i])
                    i += 1
                else:
                    result['items'].append(right[j])
                    j += 1
            return result

    def get(self, kind, asset_id, version):
        index, motion = divmod(asset_id - BASE, 2)
        if version != 1 or index < 1:
            raise FileNotFoundError
        with closing(self._open()) as db:
            row = db.execute('SELECT * FROM imports WHERE id=? AND item IS NOT NULL', (index,)).fetchone()
        if not row:
            raise FileNotFoundError
        folder = self._folder(row['uid'], True)
        role = 'motion' if motion else 'main'
        part = json.loads(row['spec'])['parts'].get(role)
        if not part:
            raise FileNotFoundError
        item = json.loads(row['item'])
        if kind == 'details' and not motion:
            if not item.get('captured_at'):
                item['captured_at'] = json.loads(row['spec']).get('captured_at') or None
            # Existing imports, too, have their GPS in the untouched original.
            # Only read it on demand, outside the upload and thumbnail paths.
            if part['ext'] in PHOTOS:
                try:
                    from fotoarchive import media  # register the HEIF opener after a restart
                    from fotoarchive.location import extract_location
                    path = self.resource(folder,'main',part)
                    if path.stat().st_size == part['size']:
                        item.update(detail_coordinates(extract_location(path)))
                except Exception:
                    # Malformed optional metadata must not hide the rest of the details.
                    pass
            return {k: v for k, v in item.items() if v is not None} | {'faces': []}
        if kind in ('thumb', 'preview') and not motion:
            if not (folder / (kind + '.jpg')).is_file():
                self._render(row)
                folder = self._folder(row['uid'],True)
            return safe_file(folder / (kind + '.jpg'), folder, {'.jpg'})
        path = self.resource(folder,role,part)
        st = path.stat()
        if st.st_size != part['size']:
            raise FileNotFoundError
        if kind == 'original':
            return path, part['filename']
        if kind == 'video' and part['ext'] in VIDEO_FORMATS:
            return path
        if motion and kind in ('live', 'hover'):
            from .live_preview import preview
            info = dict(id=asset_id, version=version, mtime_ns=st.st_mtime_ns, size=st.st_size)
            with self.video_locks[asset_id % len(self.video_locks)]:
                target = self.root / 'live'
                if self.check_root and target.is_symlink():
                    raise FileNotFoundError
                return safe_file(preview(path, info, target, small=kind == 'hover'), target, {'.mp4'})
        raise FileNotFoundError


def _save_preview(image, target):
    stream = tempfile.NamedTemporaryFile(dir=target.parent, prefix='.render-', delete=False)
    temp = Path(stream.name)
    try:
        with stream:
            image.save(stream, format='JPEG', quality=89)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)
