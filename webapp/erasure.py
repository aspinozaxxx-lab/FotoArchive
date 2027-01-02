"""Explicit, single-ticket deletion. No client-supplied filenames or recursive deletes."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import stat

from fotoarchive.config import SUPPORTED
from fotoarchive.live_photos import links
from . import import_stacks, selections
from .library import lookup
from .phone import digest


def sources(cfg, box, cat, db, aid, version):
    """Derive both originals again on every attempt, including a retry after interruption."""
    assets = [(aid,version)]
    paths = []
    folder = None
    if aid < selections.BASE:
        if cat is None:
            raise FileNotFoundError
        # A vault has two mounts of the same tree. Never choose a different
        # writable directory merely because the snapshot mount is read-only.
        root = Path(cfg.root).resolve(strict=True)
        media = box.media or root
        if not root.samefile(media) or media.resolve(strict=True)!=media:
            raise FileNotFoundError
        if links(cat).get(aid) is not None:
            raise ValueError('delete the Live Photo as a unit')
        assets.extend(cat.db.execute("""SELECT a.id,a.version FROM live_items l
                    JOIN assets a ON a.id=l.motion_id WHERE l.photo_id=? AND a.present=1""",(aid,)))
        if len(assets)>2:
            raise ValueError('ambiguous Live Photo')
        for i,v in assets:
            row = lookup(cat,i,v)
            rel = Path(row['path']).relative_to(root)
            if rel!=Path(row['relative_path'].replace('\\','/')) or rel.parts[0]==box.originals.name:
                raise ValueError('inconsistent path')
            paths.append((media,rel,row['size'],row['mtime_ns'],row['content_hash']))
    else:
        index, motion = divmod(aid-selections.BASE,2)
        receipt = db.execute('SELECT uid,spec,item FROM imports WHERE id=? AND item IS NOT NULL',(index,)).fetchone()
        if not receipt or motion or version!=1 or json.loads(receipt['item'])['id']!=aid:
            raise FileNotFoundError
        folder = box._folder(digest(receipt['uid']),True)
        parts = json.loads(receipt['spec'])['parts']
        if set(parts) not in ({'main'},{'main','motion'}):
            raise ValueError('invalid receipt')
        for role, part in parts.items():
            if 'local' in part:
                rel = Path(part['local'])
                if not box.media or rel.parts[0]==box.originals.name or not db.execute(
                        'SELECT 1 FROM disk_files WHERE path=? AND uid=?',(part['local'],receipt['uid'])).fetchone():
                    raise ValueError('local file changed')
                root = box.media
            else:
                root = box.originals
                rel = (folder/(role+part['ext'])).relative_to(root)
                if rel.parent!=folder.relative_to(root):
                    raise ValueError('incorrect receipt path')
            paths.append((root,rel,part['size'],part.get('mtime'),digest(part['sha256'])))
    return assets, paths, folder


def stamp(st):
    if not stat.S_ISREG(st.st_mode) or st.st_nlink!=1:
        raise ValueError('not an exclusive original')
    return [st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns]


def validate(source, prior):
    root, rel, size, mtime, checksum = source
    if (rel.is_absolute() or any(p.startswith('.') for p in rel.parts)
            or rel.suffix.lower() not in SUPPORTED or root.is_symlink()):
        raise ValueError('unsafe path')
    path = root/rel
    if path.resolve()!=path:
        raise ValueError('unsafe path')
    try:
        st = path.lstat()
    except FileNotFoundError:
        if prior is not None and prior[0]==str(rel):
            return prior
        raise
    identity = [str(rel),stamp(st)]
    if (st.st_dev!=root.stat().st_dev or st.st_size!=size or (mtime is not None and st.st_mtime_ns!=mtime)
            or (prior is not None and prior!=identity)):
        raise ValueError('file changed')
    if checksum:
        with path.open('rb') as f:
            if stamp(os.fstat(f.fileno()))!=identity[1] or hashlib.file_digest(f,'sha256').hexdigest()!=checksum:
                raise ValueError('original changed')
    return identity


def unlink_original(source, identity, retry):
    root, rel = source[:2]
    parent = root/rel.parent
    if parent.resolve()!=parent:
        raise ValueError('directory changed')
    try:
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if stamp(os.stat(rel.name,dir_fd=fd,follow_symlinks=False))!=identity[1]:
                raise ValueError('file changed')
            os.unlink(rel.name,dir_fd=fd)
            os.fsync(fd)
        finally:
            os.close(fd)
    except FileNotFoundError:
        if not retry:
            raise


def purge(cfg,box,data):
    wanted = selections.pairs(data)
    ticket = data.get('ticket')
    if len(data['items'])!=1 or not isinstance(ticket,str) or len(ticket)!=32:
        raise ValueError('select one trash entry')
    (aid,version), = wanted.items()
    with selections.catalogue(cfg,box) as cat, closing(box._open()) as db, db:
        def entry():
            row = db.execute('''SELECT plan FROM recycled WHERE asset=? AND version=? AND ticket=? AND purged=0''',
                             (aid,version,ticket)).fetchone()
            if row is None:
                raise ValueError('trash entry expired')
            return json.loads(row[0]) if row[0] else None

        prior = entry()
        assets, files, folder = sources(cfg,box,cat,db,aid,version)
        # Verify the entire pair before either unlink. Hashing a long video
        # does not hold a write transaction or stall incoming upload chunks.
        identities = [validate(file,prior[n] if prior else None) for n,file in enumerate(files)]
        if prior and prior!=identities:
            raise ValueError('different originals')
        with box.writer, box.render_lock:
            db.execute('BEGIN IMMEDIATE')
            if entry()!=prior or sources(cfg,box,cat,db,aid,version)!=(assets,files,folder):
                raise ValueError('trash entry changed')
            if folder and folder.exists():
                allowed = {str(rel.name) for root,rel,*_ in files if root==box.originals}
                if any(p.name not in allowed|{'preview.jpg','thumb.jpg','item.json'}
                       or not stat.S_ISREG(p.lstat().st_mode) for p in folder.iterdir()):
                    raise ValueError('unexpected receipt contents')
            # Persist the exact identities first. After a power loss a retry
            # may finish this ticket but cannot delete a new file at that path.
            db.execute('UPDATE recycled SET plan=? WHERE asset=?',(json.dumps(identities),aid))
            db.commit()
            db.execute('BEGIN IMMEDIATE')
            if entry()!=identities:
                raise ValueError('expired')
            for file, identity in zip(files,identities):
                unlink_original(file,identity,prior is not None)
            if folder:
                if folder.exists():
                    for name in ('preview.jpg','thumb.jpg','item.json'):
                        (folder/name).unlink(missing_ok=True)
                    folder.rmdir()
                index = (aid-selections.BASE)//2
                db.execute('DELETE FROM disk_files WHERE uid=(SELECT uid FROM imports WHERE id=?)',(index,))
                db.execute('DELETE FROM preview_jobs WHERE id=?',(index,))
                db.execute('DELETE FROM imports WHERE id=?',(index,))
                import_stacks.publish(db,index)
            else:
                # The read-only snapshot still contains the former records.
                db.executemany('''INSERT OR REPLACE INTO recycled(asset,version,removed,ticket,purged)
                                   VALUES(?,?,0,'',1)''',assets)
                db.execute('UPDATE burst_state SET revision=revision+1')
            db.executemany('DELETE FROM album_members WHERE asset=?',((i,) for i,_ in assets))
            db.executemany('DELETE FROM analysis WHERE asset=? AND version=?',assets)
            db.executemany('DELETE FROM gpu_inputs WHERE asset=? AND version=?',assets)
            db.commit()
    return dict(changed=1)
