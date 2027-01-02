"""Export an immutable list of members, keeping just one decoded image in memory."""
from datetime import datetime
import os
from pathlib import Path
import tempfile
import time

from .catalog import Catalog
from .folders import in_trash
from .trash import file_identity, move_new


class Cancelled(Exception):
    pass


def jpeg(path, asset, output):
    from PIL import Image
    from .media import open_rgb
    with open_rgb(path, full_resolution=True) as image:
        tags = Image.Exif()
        tags[274] = 1  # open_rgb has already applied the display transform.
        if asset['captured_at']:
            date = datetime.fromisoformat(asset['captured_at']).strftime('%Y:%m:%d %H:%M:%S')
            tags[34665] = {36867: date}
        image.save(output, 'JPEG', quality=97, subsampling=0, exif=tags,
                   icc_profile=image.info.get('icc_profile'))


def export_one(asset, folder, mode, cancelled, suffixes):
    path = Path(asset['path'])
    identity = file_identity(path,asset)
    convert = mode == 'jpeg' and asset['media_kind'] != 'video'
    name = path.with_suffix('.jpg').name if convert else path.name
    copy = not convert or asset['extension'] in ('.jpg','.jpeg')
    with tempfile.NamedTemporaryFile(dir=folder, prefix='.fotoarchive-', suffix='.part', delete=False) as out:
        temp = Path(out.name)
    try:
        if copy:
            with path.open('rb') as original, temp.open('wb') as out:
                while block := original.read(1024*1024):
                    if cancelled():
                        raise Cancelled
                    out.write(block)
            os.utime(temp,ns=(asset['mtime_ns'],asset['mtime_ns']))
        else:
            jpeg(path,asset,temp)
        if cancelled():
            raise Cancelled
        if file_identity(path,asset) != identity:
            raise ValueError('Оригинал был заменён во время экспорта')
        key = name.casefold()
        number = suffixes.get(key,1)
        while True:
            destination = folder / (name if number == 1 else f'{Path(name).stem} ({number}){Path(name).suffix}')
            try:
                move_new(temp,destination)
                suffixes[key] = number+1
                return destination
            except FileExistsError:
                number += 1
    finally:
        temp.unlink(missing_ok=True)


def export_collection(cfg, collection_id, destination, mode, progress=lambda *_:None, cancelled=lambda:False):
    if mode not in ('original','jpeg'):
        raise ValueError('Неизвестный формат экспорта')
    folder = Path(destination).resolve()
    if in_trash(cfg.root.resolve(),folder):
        raise ValueError('Нельзя экспортировать в корзину FotoArchive')
    folder.mkdir(parents=True,exist_ok=True)
    reader = Catalog.open_reader(cfg)
    try:
        assets = reader.db.execute('''SELECT a.path,a.size,a.mtime_ns,a.media_kind,a.extension,a.captured_at
            FROM collection_items i JOIN assets a ON a.id=i.asset_id
            WHERE i.collection_id=? AND a.present=1 AND a.metadata_ready=1 ORDER BY i.asset_id''',
            (collection_id,)).fetchall()
    finally:
        reader.close()
    if not assets:
        raise ValueError('В подборке нет доступных файлов')
    errors, suffixes, success, last = [], {}, 0, 0
    for i,asset in enumerate(assets):
        if cancelled():
            break
        if time.monotonic() - last > 0.1:
            progress(i,len(assets),Path(asset['path']).name)
            last = time.monotonic()
        try:
            export_one(asset,folder,mode,cancelled,suffixes)
            success += 1
        except Cancelled:
            break
        except Exception as exc:
            errors.append(f"{asset['path']} — {exc}")
    return dict(total=len(assets),success=success,errors=errors[:30],failed=len(errors),
                cancelled=success+len(errors)<len(assets))
