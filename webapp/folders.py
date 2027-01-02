"""Named, resumable browser folder uploads into a single private Media tree."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import stat
import unicodedata
import uuid

from . import phone
from .disk import key


def segment(value):
    if (not isinstance(value,str) or not value.strip() or value.startswith('.') or
            value.endswith((' ','.')) or len(value.encode('utf8'))>255 or
            any(ord(c)<32 or c in '/\\:*?"<>|' for c in value)):
        raise ValueError('invalid path component')
    return unicodedata.normalize('NFC',value)


def child(parent,name):
    if parent.is_symlink() or parent.resolve(strict=True)!=parent:
        raise ValueError('unsafe parent')
    found = [p for p in parent.iterdir() if key(p.name)==key(name)]
    if len(found)>1:
        raise ValueError('ambiguous name')
    return found[0] if found else None


def directory(box,path):
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_dev!=box.media.stat().st_dev or
            not path.is_relative_to(box.media) or path.resolve(strict=True)!=path):
        raise ValueError('unsafe destination')
    return info.st_ino


def prepare(box,data):
    if not box.unified:
        return dict(legacy=True)
    if data=={'op':'capabilities'}:
        return dict(folders=True)
    name = segment(data.get('name'))
    signature = phone.digest(data.get('signature'))
    choice = data.get('choice','')
    if choice not in ('','merge','rename'):
        raise ValueError('unknown choice')
    target = segment(data.get('rename')) if choice=='rename' else name
    with box.writer,closing(box._open()) as db,db:
        db.execute('BEGIN IMMEDIATE')
        directory(box,box.media)
        previous = db.execute('SELECT * FROM folder_batches WHERE source=? AND signature=?',
                              (name,signature)).fetchone()
        if previous:
            path = box.media/previous['target']
            if path.exists() and directory(box,path)==previous['inode']:
                return dict(token=previous['token'],name=path.name,resume=True)
        taken = child(box.media,target)
        reserved = key(target) in {key(box.originals.name),'fotoarchive-uploads'}
        merge = bool(taken and not reserved and not taken.is_symlink() and taken.is_dir())
        if (taken or reserved) and not (choice=='merge' and merge):
            names = {key(p.name) for p in box.media.iterdir()}
            n = 2
            while key(f'{name} ({n})') in names:
                n += 1
            return dict(conflict=True,merge=merge,name=name,suggestion=f'{name} ({n})')
        path = taken or box.media/target
        if not taken:
            path.mkdir(mode=0o700)
        inode = directory(box,path)
        token = uuid.uuid4().hex
        db.execute('INSERT OR REPLACE INTO folder_batches(source,signature,target,inode,token) VALUES(?,?,?,?,?)',
                   (name,signature,path.name,inode,token))
        return dict(token=token,name=path.name,resume=False)


def target_root(box,db,spec):
    token = spec.get('folder_token')
    if not isinstance(token,str) or len(token)!=32 or not box.unified:
        raise ValueError('missing folder selection')
    root = db.execute('SELECT target,inode FROM folder_batches WHERE token=?',(token,)).fetchone()
    if not root or root['target']!=spec['directory'].split('/')[0]:
        raise ValueError('folder mismatch')
    path = box.media/root['target']
    if directory(box,path)!=root['inode'] or key(path.name)==key(box.originals.name):
        raise ValueError('folder changed')
    return path


def route(box,db,spec,data,uid):
    if 'directory' not in spec or not box.unified:
        return uid
    if set(spec['parts'])!={'main'}:
        raise ValueError('one original per browser request')
    spec['folder_token'] = data.get('folder_token')
    spec['directory'] = '/'.join(segment(p) for p in spec['directory'].split('/'))
    target_root(box,db,spec)
    # A resumable upload belongs to its exact destination and content. Two
    # albums can deliberately contain the same bytes under different names.
    p = spec['parts']['main']
    token = json.dumps([uid,spec['directory'],segment(p['filename'])]).encode()
    return hashlib.sha256(b'web-folder-v1\0'+token).hexdigest()


def existing(box,db,spec):
    """Same bytes count as a resume only at the selected relative path."""
    parent = target_root(box,db,spec)
    for sub in spec['directory'].split('/')[1:]:
        parent = child(parent,segment(sub))
        if not parent:
            return False
        directory(box,parent)
    part = spec['parts']['main']
    path = child(parent,segment(part['filename']))
    if not path or path.is_symlink() or not path.is_file():
        return False
    from .disk import local_file
    rel = path.relative_to(box.media).as_posix()
    _,st = local_file(box,rel)
    if st.st_size!=part['size']:
        return False
    with path.open('rb') as f:
        return hashlib.file_digest(f,'sha256').hexdigest()==part['sha256']


def publish(box,db,spec,item,folder):
    """Make a fully validated file visible with an exclusive, same-volume link.
    A retry after a crash can recognize a completed link by inode or digest.
    """
    parent = target_root(box,db,spec)
    for sub in spec['directory'].split('/')[1:]:
        name = segment(sub)
        found = child(parent,name)
        parent = found or parent/name
        if not found:
            parent.mkdir(mode=0o700)
        directory(box,parent)
    part = spec['parts']['main']
    file = Path(segment(item['filename']))
    source = folder/('main'+part['ext'])
    known = {key(p.name):p for p in parent.iterdir()}
    for i in range(1,10001):
        name = file.name if i==1 else f'{file.stem} ({i}){file.suffix}'
        target = known.get(key(name),parent/name)
        if target.is_symlink():
            raise ValueError('unsafe destination')
        if not target.exists():
            if not source.is_file() or source.is_symlink():
                raise FileNotFoundError
            os.link(source,target,follow_symlinks=False)
            phone.sync_dir(parent)
        if source.exists() and target.samefile(source):
            source.unlink()
            phone.sync_dir(folder)
            break
        if not source.exists() and target.is_file() and target.stat().st_size==part['size']:
            with target.open('rb') as f:
                if hashlib.file_digest(f,'sha256').hexdigest()==part['sha256']:
                    break
    else:
        raise ValueError('no free name')
    rel = target.relative_to(box.media).as_posix()
    from .disk import local_file
    path, info = local_file(box,rel)
    if info.st_size!=part['size']:
        raise ValueError('file changed')
    part.update(local=rel,mtime=info.st_mtime_ns,filename=path.name)
    item.update(folder=Path(rel).parent.as_posix(),filename=path.name)
