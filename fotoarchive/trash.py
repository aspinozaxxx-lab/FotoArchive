"""The worker owns all file moves. Journal before I/O, never overwrite or retry an unlink."""
import json
import logging
import os
from pathlib import Path
import stat
import time
from uuid import UUID, uuid4

from .folders import TRASH_DIR, in_trash


def move_new(source, target):
    """Atomic no-clobber publication on Windows, also safe in POSIX tests."""
    if os.name == 'nt':
        os.rename(source, target)
    else:
        os.link(source, target)
        source.unlink()


def file_identity(path, asset):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400
            or info.st_size != asset['size'] or info.st_mtime_ns != asset['mtime_ns']):
        raise ValueError('Файл изменился. Проверьте обновления каталога.')
    return f'{info.st_dev}:{info.st_ino}'


class Trash:
    def __init__(self, catalog):
        self.catalog, self.db = catalog, catalog.db
        self.root = catalog.cfg.root.resolve()
        self.directory = self.root / TRASH_DIR
        self.has_edits = self.table('rotation_edits')

    def table(self, name):
        return bool(self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())

    def paths(self, asset, token, create=False):
        source = Path(asset['path'])
        if (UUID(token).hex != token or not source.is_relative_to(self.root) or in_trash(self.root, source)
                or source.resolve() != source or source != self.root / asset['relative_path']):
            raise ValueError('Путь за пределами исходного каталога или содержит ссылку')
        if create:
            self.directory.mkdir(exist_ok=True)
        if (not self.directory.is_dir() or self.directory.resolve() != self.directory or
                getattr(self.directory.lstat(),'st_file_attributes',0) & 0x400):
            raise ValueError('Папка корзины недоступна или заменена ссылкой')
        return source, self.directory / (token + '.fatrashed')

    def inventory(self, key, extension, present):
        saved = self.catalog.state('source_inventory', {})
        if 'total' not in saved or not self.table('source_inventory'):
            return
        if present:
            delta = self.db.execute('INSERT OR IGNORE INTO source_inventory VALUES(?)', (key,)).rowcount
        else:
            delta = -self.db.execute('DELETE FROM source_inventory WHERE path_key=?', (key,)).rowcount
        if delta:
            saved['total'] += delta
            counts = saved.setdefault('format_counts', {})
            counts[extension] = max(0, counts.get(extension,0) + delta)
            saved['completed_at'] = time.time()
            self.db.execute("UPDATE app_state SET value=? WHERE key='source_inventory'", (json.dumps(saved),))

    def visibility(self, asset, token, present):
        key = os.path.normcase(asset['path'])
        self.db.execute('UPDATE assets SET present=?,path_key=?,updated_at=? WHERE id=?',
                        (present,key if present else 'trash:'+token,time.time(),asset['id']))
        self.catalog._enqueue(asset['id'],asset['version'])
        self.inventory(key,asset['extension'],present)
        if present:
            self.db.execute('DELETE FROM trash WHERE asset_id=?',(asset['id'],))
        else:
            self.db.execute("UPDATE jobs SET status='pending' WHERE asset_id=? AND status='running'",(asset['id'],))
            self.db.execute("""UPDATE unit_jobs SET status='pending' WHERE status='running'
                AND unit_id IN (SELECT id FROM units WHERE asset_id=?)""",(asset['id'],))

    def move(self, asset_id, version):
        asset = self.catalog.get(asset_id)
        if (not asset or not asset['present'] or not asset['metadata_ready'] or asset['version'] != version
                or asset['path_key'] != os.path.normcase(asset['path'])):
            raise ValueError('Файл больше не соответствует выделению')
        if self.has_edits and self.db.execute("""SELECT 1 FROM rotation_edits WHERE asset_id=?
                AND status IN ('queued','prepared','indexing','undo_queued','undo_prepared','undo_indexing')""",
                (asset_id,)).fetchone():
            raise ValueError('Дождитесь завершения поворота')
        token = uuid4().hex
        source, target = self.paths(asset,token,create=True)
        identity = file_identity(source,asset)
        with self.db:
            self.db.execute("INSERT INTO trash VALUES(?,?,?,?,?,'moving')",
                            (asset_id,token,str(source),time.time(),identity))
            self.visibility(asset,token,False)
        try:
            move_new(source,target)
        except OSError:
            with self.db:
                self.visibility(asset,token,True)
            raise
        self.set_state(asset_id,'stored')

    def set_state(self, asset_id, state):
        with self.db:
            self.db.execute('UPDATE trash SET state=? WHERE asset_id=?',(state,asset_id))

    def stored(self, asset_id, token):
        row = self.db.execute('SELECT * FROM trash WHERE asset_id=? AND token=?',(asset_id,token)).fetchone()
        asset = self.catalog.get(asset_id)
        if (not row or not asset or asset['present'] or asset['path_key'] != 'trash:'+token
                or asset['path'] != row['original']):
            raise ValueError('Состав корзины изменился. Откройте её заново.')
        source, target = self.paths(asset,token)
        if file_identity(target,asset) != row['file_id']:
            raise ValueError('Файл в корзине был заменён')
        return asset, source, target

    def restore(self, asset_id, token):
        asset, source, target = self.stored(asset_id,token)
        if os.path.lexists(source) or self.db.execute('SELECT 1 FROM assets WHERE path_key=?',
                (os.path.normcase(str(source)),)).fetchone():
            raise ValueError('Исходное имя уже занято. Освободите его и повторите восстановление.')
        source.parent.mkdir(parents=True,exist_ok=True)
        self.set_state(asset_id,'restoring')
        try:
            move_new(target,source)
        except OSError:
            self.set_state(asset_id,'stored')
            raise
        with self.db:
            self.visibility(asset,token,True)

    def purge(self, asset_id, token):
        asset, _, target = self.stored(asset_id,token)
        if asset['content_hash']:
            from .media import sha256
            if sha256(target) != asset['content_hash']:
                raise ValueError('Содержимое файла изменилось. Файл сохранён в корзине.')
            self.stored(asset_id,token)
        self.set_state(asset_id,'purging')
        try:
            target.unlink()
        except OSError:
            self.set_state(asset_id,'stored')
            raise
        self.forget(asset)

    def forget(self, asset):
        self.clear_images(asset)
        key = (asset['id'],)
        with self.db:
            self.catalog._enqueue(asset['id'],asset['version'])
            self.db.execute('DELETE FROM embeddings WHERE unit_id IN (SELECT id FROM units WHERE asset_id=?)',key)
            for table in ('collection_items','stack_covers','stack_exclusions','jobs','faces','geo_embeddings',
                          'verification_cache','units','trash','rotation_edits','orientation_checks'):
                if self.table(table):
                    self.db.execute(f'DELETE FROM {table} WHERE asset_id=?',key)
            # Never recycle an asset ID. Old asynchronous results and cache names use it.
            self.db.execute("""UPDATE assets SET version=version+1,metadata_ready=0,path='',relative_path='',
                folder='',filename='',thumbnail=NULL,description='',observations_json=NULL,
                metadata_json=NULL,content_hash=NULL,camera='',captured_at=NULL,date_raw=NULL,
                latitude=NULL,longitude=NULL,altitude=NULL,geo_text='',geo_json='{}',
                user_place='',user_latitude=NULL,user_longitude=NULL WHERE id=? AND present=0""",key)

    def clear_images(self, asset):
        # Only known, generated cache names. Never unlink a path read from a DB field.
        data = self.catalog.cfg.data_dir.resolve()
        key,version = asset['id'],asset['version']
        bucket, base = str(key//1000), f'{key}_{version}'
        names = [(data/'thumbnails'/bucket,base+'.webp'),(data/'previews',base+'.jpg')]
        for (ms,) in self.db.execute('SELECT timestamp_ms FROM units WHERE asset_id=? AND timestamp_ms IS NOT NULL',(key,)):
            for folder,extension in [(data/'thumbnails'/bucket,'.webp'),(data/'previews','.jpg')]:
                names.append((folder, f'{base}_frame{int(ms)}{extension}'))
        for (face,) in self.db.execute('SELECT id FROM faces WHERE asset_id=?',(key,)):
            name = face.replace(':','_')
            if name.startswith(base+'_') and name.replace('_','').isalnum():
                names.append((data/'faces'/bucket, name+'.webp'))
        for folder,name in names:
            path = folder / name
            try:
                if path.resolve()==path and path.is_file() and not path.is_symlink():
                    path.unlink()
            except OSError:
                logging.getLogger(__name__).warning('Cannot remove cached preview %s',path)

    def recover(self):
        errors = []
        rows = self.db.execute("SELECT * FROM trash WHERE state<>'stored'").fetchall()
        for row in rows:
            try:
                asset = self.catalog.get(row['asset_id'])
                source, target = self.paths(asset,row['token'])
                # A missing drive or denied access is never evidence of deletion.
                try:
                    identity = file_identity(target,asset)
                except FileNotFoundError:
                    if row['state'] == 'purging':
                        self.forget(asset)
                        continue
                    if file_identity(source,asset) != row['file_id']:
                        raise ValueError('Оригинал был заменён')
                    with self.db:
                        self.visibility(asset,row['token'],True)
                else:
                    if identity != row['file_id']:
                        raise ValueError('Файл корзины был заменён')
                    self.set_state(row['asset_id'],'stored')
            except Exception as exc:
                errors.append(f"{row['original']} — {exc}")
        return errors


def run_batch(catalog, operation, items, emit, shutdown):
    store = Trash(catalog)
    if operation == 'duplicates':
        from .duplicates import validate_copy
        if len(items)<2 or len({i[0] for i in items})!=len(items) or len({i[2] for i in items})!=1:
            raise ValueError('Выберите один файл для сохранения и его точные копии')
        keep,identity = yield from validate_copy(catalog,items[0],shutdown)
        items = items[1:]
        emit(dict(type='trash_progress',done=1,total=len(items)+1))
        function = store.move
    else:
        function = {'move':store.move,'restore':store.restore,'purge':store.purge}[operation]
    errors, success, last = [], 0, 0
    for pos, item in enumerate(items,1):
        asset_id, guard = item[:2]
        if shutdown.is_set():
            break
        try:
            if operation == 'duplicates':
                candidate,_ = yield from validate_copy(catalog,item,shutdown)
                if (candidate['size']!=keep['size'] or candidate['path_key']==keep['path_key']
                        or file_identity(Path(keep['path']),keep)!=identity):
                    raise ValueError('Выбранный для сохранения файл изменился')
            function(asset_id,guard)
            success += 1
        except Exception as exc:
            asset = catalog.get(asset_id) or {}
            errors.append(f"{asset.get('filename',asset_id)} — {exc}")
        if time.monotonic() - last > 0.15:
            offset = int(operation=='duplicates')
            emit(dict(type='trash_progress', done=pos+offset, total=len(items)+offset))
            last = time.monotonic()
            yield
    return dict(type='trash_done', operation=operation, success=success, failed=len(errors), errors=errors[:30])
