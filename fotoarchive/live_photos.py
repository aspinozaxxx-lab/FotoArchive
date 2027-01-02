"""Apple Live Photos have two originals and one user-facing gallery item."""
from dataclasses import replace
import json
from pathlib import Path
import struct
from uuid import UUID


def identifier(value):
    try:
        uid = UUID(str(value))
        return uid.hex if uid.int else ''
    except (ValueError,TypeError):
        return ''


def photo_id(note):
    """MakerApple tag 17, an ASCII content UUID. Ignore other IDs in the note."""
    if not isinstance(note,bytes) or not note.startswith(b'Apple iOS\x00') or len(note)<16:
        return ''
    order = {b'MM':'>',b'II':'<'}.get(note[12:14])
    if not order:
        return ''
    count = struct.unpack_from(order+'H',note,14)[0]
    for i in range(min(count,(len(note)-16)//12)):
        key,kind,size,start = struct.unpack_from(order+'HHII',note,16+12*i)
        if key==17 and kind==2 and size in (36,37) and start+size<=len(note):
            return identifier(note[start:start+36].decode('ascii','replace'))
    return ''


def motion_id(tags):
    return identifier(tags.get('com.apple.quicktime.content.identifier'))


def live_motion(path,tags,duration_ms):
    content = motion_id(tags)
    if not content or duration_ms>10000 or Path(path).suffix.lower()!='.mov':
        return ''
    return content if any(k.startswith('com.apple.quicktime.live-photo.') for k in tags) or still_time(path) else ''


def still_time(path):
    """Inspect only the QuickTime movie atom. Skip the encoded image/audio bytes."""
    with Path(path).open('rb') as f:
        end = f.seek(0,2)
        f.seek(0)
        for _ in range(512):
            start = f.tell()
            header = f.read(8)
            if len(header)!=8:
                break
            size = int.from_bytes(header[:4],'big')
            if size==1:
                size = int.from_bytes(f.read(8),'big')
            if size==0:
                size = end-start
            if size<f.tell()-start or start+size>end:
                break
            if header[4:]==b'moov':
                return b'com.apple.quicktime.still-image-time' in f.read(min(start+size-f.tell(),8*1024**2))
            f.seek(start+size)
    return False


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS live_parts(
            asset_id INTEGER PRIMARY KEY REFERENCES assets(id) ON DELETE CASCADE,
            version INTEGER NOT NULL, content_id TEXT NOT NULL, motion INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS live_content ON live_parts(content_id,motion);
        CREATE VIEW IF NOT EXISTS live_items AS
        SELECT m.asset_id motion_id,
          (SELECT coalesce(min(CASE WHEN lower(substr(a.filename,1,length(a.filename)-length(a.extension)))=
                     lower(substr(v.filename,1,length(v.filename)-length(v.extension))) THEN a.id END),min(a.id))
           FROM live_parts p JOIN assets a ON a.id=p.asset_id
           WHERE p.content_id=m.content_id AND p.motion=0 AND a.folder=v.folder
            AND a.version=p.version AND a.present=1 AND a.metadata_ready=1) photo_id
        FROM live_parts m JOIN assets v ON v.id=m.asset_id
        WHERE m.motion=1 AND v.version=m.version AND v.present=1 AND v.metadata_ready=1;
    ''')


def remember(db,asset_id,version,content_id,motion):
    db.execute('DELETE FROM live_parts WHERE asset_id=?',(asset_id,))
    if content_id:
        db.execute('INSERT INTO live_parts VALUES(?,?,?,?)',(asset_id,version,content_id,int(motion)))


def scan_existing(cfg,stopped=lambda:False):
    """One-time migration. Visit only identified MOVs and their possible stills."""
    from .catalog import Catalog
    from . import media  # Registers HEIC support.
    from contextlib import closing
    with closing(Catalog.open_reader(cfg)) as cat:
        if cat.state('live_photo_v1'):
            return [],True
        videos = cat.db.execute("""SELECT id,version,path,folder,filename,duration_ms,metadata_json FROM assets
            WHERE present=1 AND metadata_ready=1 AND extension='.mov' AND duration_ms<=10000
            AND metadata_json LIKE '%com.apple.quicktime.content.identifier%'""").fetchall()
        found = []
        complete = True
        for v in videos:
            if stopped():
                return [],False
            try:
                tags = json.loads(v['metadata_json'])['video_tags']
                cid = live_motion(v['path'],tags,v['duration_ms'])
                if not cid:
                    continue
                found.append((v['id'],v['version'],cid,1))
                stem = Path(v['filename']).stem.casefold()
                candidates = cat.db.execute("""SELECT id,version,path FROM assets INDEXED BY assets_folder
                    WHERE folder=? AND present=1 AND metadata_ready=1 AND extension IN ('.heic','.heif','.jpeg','.jpg')
                    AND lower(substr(filename,1,length(filename)-length(extension)))=?""",(v['folder'],stem))
                for p in candidates:
                    with media.Image.open(p['path']) as image:
                        key = photo_id(image.getexif().get_ifd(34665).get(37500))
                    if key==cid:
                        found.append((p['id'],p['version'],cid,0))
                        break
            except OSError:
                complete = False
            except (TypeError,KeyError,ValueError,SyntaxError,struct.error):
                continue
        return found,complete


def install(catalog,result):
    records,complete = result
    db = catalog.db
    with db:
        changed = db.total_changes
        db.executemany('''INSERT OR IGNORE INTO live_parts
            SELECT id,version,?,? FROM assets WHERE id=? AND version=? AND metadata_ready=1 AND present=1''',
            ((cid,motion,aid,version) for aid,version,cid,motion in records))
        changed = db.total_changes-changed
        if changed:
            db.execute("UPDATE app_state SET value=CAST(value AS INTEGER)+1 WHERE key='browse_revision'")
        if complete:
            db.execute("INSERT OR REPLACE INTO app_state VALUES('live_photo_v1','true')")
    return changed


def links(catalog):
    """Keep only IDs, never full asset rows. Refresh on indexing, restore or trash."""
    revision = catalog.state('browse_revision')
    cached = getattr(catalog,'_live_links',None)
    if cached and cached[0]==revision:
        return cached[1]
    result = {}
    if catalog.db.execute("SELECT 1 FROM sqlite_master WHERE name='live_items'").fetchone():
        result = dict(catalog.db.execute("SELECT motion_id,photo_id FROM live_items ORDER BY motion_id"))
    catalog._live_links = (revision,result)
    return result


def display_sql(catalog,filters):
    if not links(catalog):
        return filters.expression()
    sql,params = replace(filters,media_kind='').expression()
    # Existing collections containing just the movie retain that original.
    paired = 'SELECT motion_id FROM live_items WHERE photo_id IS NOT NULL'
    if filters.collection_id:
        paired += ' AND photo_id IN (SELECT asset_id FROM collection_items WHERE collection_id=?)'
        params.append(filters.collection_id)
    sql += f' AND id NOT IN ({paired})'
    if filters.media_kind=='video':
        sql += " AND media_kind='video' AND id NOT IN (SELECT motion_id FROM live_items)"
    elif filters.media_kind=='photo':
        sql += " AND (media_kind='photo' OR id IN (SELECT motion_id FROM live_items))"
    return sql,params


def kind_sql(catalog,alias=''):
    col = alias+'media_kind'
    if not links(catalog):
        return col
    return f"CASE WHEN {col}='video' AND {alias}id IN (SELECT motion_id FROM live_items) THEN 'photo' ELSE {col} END"


def searchable_pairs(catalog,filters):
    """Motion can match a person/action even when the still does not."""
    if filters.media_kind=='video' or not links(catalog):
        return {}
    where,params = replace(filters,media_kind='').expression()
    rows = catalog.db.execute(f"""SELECT l.motion_id,a.id,a.version FROM live_items l
        CROSS JOIN assets a ON a.id=l.photo_id WHERE {where}""",params)
    return {motion:(photo,version) for motion,photo,version in rows}


def decorate(catalog,items):
    """Attach the moving original to visible cards in a single bounded read."""
    mapping = links(catalog)
    if not mapping or not items:
        return
    by_id = {a['id']:a for a in items}
    ids = [m for m,p in mapping.items() if m in by_id or p in by_id]
    if not ids:
        return
    marks = ','.join('?'*len(ids))
    for m in catalog.db.execute(f"""SELECT id,version,path FROM assets WHERE id IN ({marks})
        AND present=1 AND metadata_ready=1 AND media_kind='video' ORDER BY id""",ids):
        motion = m['id']
        asset = by_id.get(mapping[motion]) or by_id.get(motion)
        if asset and not asset.get('live_id'):
            asset.update(live_id=motion,live_version=m['version'],live_path=m['path'],media_kind='photo')
