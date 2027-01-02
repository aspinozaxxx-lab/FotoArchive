"""Stream a collection to a non-seekable ZIP without building the archive on disk."""
from contextlib import closing, contextmanager
from pathlib import Path
import re
import tempfile
from zipfile import ZipFile, ZipInfo, ZIP64_LIMIT

from fotoarchive.catalog import Catalog
from fotoarchive.config import SUPPORTED
from fotoarchive.export import jpeg
from .library import lookup, safe_file
from . import visibility, selections

BLOCK = 1024*1024


class Sink:
    def __init__(self):
        self.pending = bytearray()

    def write(self, data):
        self.pending.extend(data)
        return len(data)

    def flush(self):
        pass

    def drain(self):
        chunk = self.pending
        self.pending = bytearray()
        return chunk


def filename(value):
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_',value).strip(' .') or 'FotoArchive'


def members(cfg,cid,mode,inbox=None):
    if mode not in ('original','jpeg'):
        raise ValueError('mode')
    if inbox is not None:
        with selections.catalogue(cfg, inbox) as cat, closing(inbox._open()) as db:
            db.execute('BEGIN')
            name = selections.names(db, cat).get(cid)
            if not name:
                raise FileNotFoundError
            items = selections.visible_members(db, cat, cid, visibility.rules(db),
                                                dict(db.execute('SELECT asset,version FROM recycled')))
            assets = []
            if cat:
                from fotoarchive.live_photos import decorate
                decorate(cat, [a for a in items if a['id'] < selections.BASE])
            for item in items:
                assets.append((item['id'],item['version']))
                if item.get('live_id'):
                    assets.append((item['live_id'],item['live_version']))
            if not assets:
                raise FileNotFoundError
            return filename(name[0])+'.zip', list(dict.fromkeys(assets))
    with closing(Catalog.open_reader(cfg)) as cat:
        db = cat.db
        row = db.execute('SELECT name FROM collections WHERE id=?',(cid,)).fetchone()
        if not row:
            raise FileNotFoundError
        # Snapshot IDs and versions only. No long read transaction during transfer.
        hidden = visibility.snapshot(inbox)
        assets = [(aid,version) for aid,version,folder in db.execute('''SELECT a.id,a.version,a.folder FROM collection_items i
                 JOIN assets a ON a.id=i.asset_id LEFT JOIN trash t ON t.asset_id=a.id
                 WHERE i.collection_id=? AND a.present=1 AND a.metadata_ready=1 AND t.asset_id IS NULL
                 ORDER BY i.rowid''',(cid,)) if hidden.isdisjoint(visibility.ancestors(folder))]
        if not assets:
            raise FileNotFoundError
        return filename(row['name'])+'.zip', assets


@contextmanager
def source(path,asset,mode):
    stat = path.stat()
    if (stat.st_size, stat.st_mtime_ns)!=(asset['size'],asset['mtime_ns']):
        raise FileNotFoundError
    convert = mode=='jpeg' and asset['media_kind']!='video'
    if convert and path.suffix.lower() not in ('.jpg','.jpeg'):
        with tempfile.SpooledTemporaryFile(max_size=8*BLOCK) as f:
            jpeg(path,asset,f)
            size = f.tell()
            f.seek(0)
            yield path.with_suffix('.jpg').name,f,size
    else:
        with path.open('rb') as f:
            yield path.with_suffix('.jpg').name if convert else path.name,f,stat.st_size


def chunks(cfg,assets,mode,inbox=None):
    # All next()/close() calls run on the same executor thread.
    sink,used,numbers,failures = Sink(),set(),{},[]
    def unique(name):
        path = Path(filename(name))
        key = path.name.casefold()
        i = numbers.get(key,1)
        while True:
            candidate = path.name if i==1 else f'{path.stem} ({i}){path.suffix}'
            i += 1
            if candidate.casefold() not in used:
                used.add(candidate.casefold())
                numbers[key] = i
                return candidate

    reader = selections.catalogue(cfg,inbox) if inbox is not None else closing(Catalog.open_reader(cfg))
    with reader as cat, ZipFile(sink,'w',allowZip64=True) as archive:
        for aid,version in assets:
            label = f'№ {aid}'
            try:
                original_name = None
                if aid >= selections.BASE and inbox is not None:
                    import json
                    path, original_name = inbox.get('original',aid,version)
                    st = path.stat()
                    with closing(inbox._open()) as db:
                        raw = db.execute('SELECT item FROM imports WHERE id=?', ((aid-selections.BASE)//2,)).fetchone()
                    asset = json.loads(raw[0])
                    if aid % 2:
                        asset['media_kind'] = 'video'
                    elif asset['media_kind']=='photo':
                        original_name = asset['filename']
                        if mode == 'jpeg':
                            original_name = Path(original_name).with_suffix('.jpg').name
                    asset.update(size=st.st_size,mtime_ns=st.st_mtime_ns)
                else:
                    if cat is None:
                        raise FileNotFoundError
                    asset = lookup(cat,aid,version)
                    path = safe_file(asset['path'],cfg.root,SUPPORTED)
                label += ' · '+(original_name or path.name)
                with source(path,asset,mode) as (name,f,size):
                    entry = ZipInfo(unique(original_name or name))
                    entry.file_size = size
                    with archive.open(entry,'w',force_zip64=size>=ZIP64_LIMIT) as target:
                        while block:=f.read(BLOCK):
                            target.write(block)
                            if len(sink.pending)>=BLOCK:
                                yield sink.drain()
                    if entry.file_size!=size:
                        raise OSError('incomplete')
            except Exception:
                # Never expose absolute paths or exception details to the client.
                failures.append(label)
            if sink.pending:
                yield sink.drain()
        if failures:
            text = 'Не удалось прочитать или преобразовать полностью\r\n'+'\r\n'.join(failures)
            archive.writestr(unique('Ошибки экспорта.txt'),text.encode('utf-8-sig'))
    yield sink.drain()
