"""Bounded read sessions over the desktop catalogue, never over arbitrary paths."""
from collections import OrderedDict
from contextlib import closing
from datetime import date
import json
import os
from pathlib import Path, PureWindowsPath
import sqlite3
from threading import Lock
from time import monotonic

from fotoarchive import collections_store
from fotoarchive.browse_reader import BrowseViews
from fotoarchive.catalog import Catalog, Filters
from fotoarchive.config import SUPPORTED, VIDEO_FORMATS
from fotoarchive.navigation import navigation_counts
from fotoarchive.search_session import SearchSession
from . import grid, visibility, selections
from .import_stacks import ORDER_HINT

CARD = ('id','version','filename','folder','captured_at','media_kind','extension','width','height',
        'duration_ms','timestamp_ms','stack_count','stack_key','stack_expanded','live_id','live_version')
DETAIL = CARD + ('description','size','camera','geo_text','user_place')
SORTS = ('newest','oldest','name','added')


def string(data,key,size=256):
    value = data.get(key,'')
    if not isinstance(value,str) or len(value)>size or any(ord(c)<32 for c in value):
        raise ValueError(key)
    return value.strip()


def number(value,lo=1,hi=2**53-1):
    if type(value) is not int or not lo<=value<=hi:
        raise ValueError('number')
    return value


def strings(data,key,limit):
    arr = data.get(key,[])
    if not isinstance(arr,list) or len(arr)>limit:
        raise ValueError(key)
    return [string({'s':x},'s',128) for x in arr]


def filters(data):
    args = {k:string(data,k,1024) for k in ('folder','extension','camera','date_from','date_to',
                                             'media_kind','collection_id','place')}
    if args['media_kind'] not in ('','photo','video'):
        raise ValueError('type')
    for key in ('date_from','date_to'):
        if args[key] and date.fromisoformat(args[key]).year>=9999:
            raise ValueError(key)
    bounds = string(data,'geo_bounds',100)
    if bounds:
        coordinates = list(map(float,bounds.split(',')))
        if len(coordinates)!=4 or not (-180<=coordinates[0]<coordinates[2]<=180 and
                                        -90<=coordinates[1]<coordinates[3]<=90):
            raise ValueError('map bounds')
    return Filters(**args,unknown_date=data.get('unknown_date') is True,has_gps=data.get('has_gps') is True,
                   geo_bounds=bounds)


def project(row,keys):
    return {k:row[k] for k in keys if k in row and row[k] not in ('',None)}


def detail_coordinates(item):
    """Return one valid point for the details view. Prefer the user's correction."""
    for prefix in ('user_', ''):
        lat, lon = item.get(prefix + 'latitude'), item.get(prefix + 'longitude')
        if (type(lat) in (float, int) and -90 <= lat <= 90 and
                type(lon) in (float, int) and -180 <= lon <= 180):
            return dict(latitude=lat, longitude=lon)
    return {}


def mounted_path(stored, original_root, mount):
    """Translate a Windows snapshot at read time. safe_file checks the resolved path."""
    if not stored or not original_root:
        return stored
    try:
        relative = PureWindowsPath(stored).relative_to(PureWindowsPath(original_root))
    except ValueError:
        raise FileNotFoundError from None
    if not relative.parts or '..' in relative.parts or any(':' in part for part in relative.parts):
        raise FileNotFoundError
    return str(mount.joinpath(*relative.parts))


def lookup(cat,asset_id,version):
    result = cat.db.execute('''SELECT a.* FROM assets a WHERE id=? AND version=? AND present=1
        AND metadata_ready=1 AND NOT EXISTS(SELECT 1 FROM trash WHERE asset_id=a.id)''',
        (asset_id,version)).fetchone()
    if not result:
        raise FileNotFoundError
    row = dict(result)
    row['path'] = mounted_path(row['path'],os.getenv('FOTOARCHIVE_SOURCE_ROOT'),cat.cfg.root)
    row['thumbnail'] = mounted_path(row['thumbnail'],os.getenv('FOTOARCHIVE_SOURCE_DATA'),cat.cfg.data_dir)
    return row


def safe_file(path,root,suffixes):
    path = Path(path).resolve(strict=True)
    if not path.is_relative_to(root.resolve(strict=True)) or path.suffix.lower() not in suffixes or not path.is_file():
        raise FileNotFoundError
    return path


class Files:
    def __init__(self,cfg):
        self.cfg = cfg
        self.inbox = None
        self.locks = [Lock() for _ in range(16)]

    def available(self,asset_id,version):
        if self.inbox and self.inbox.database.is_file():
            with closing(self.inbox._open()) as db:
                if db.execute('SELECT 1 FROM recycled WHERE asset=? AND version=? AND purged=1',
                              (asset_id,version)).fetchone():
                    raise FileNotFoundError

    def portrait(self,face_id):
        with closing(Catalog.open_reader(self.cfg)) as cat:
            face = cat.face_info(face_id)
            if not face:
                raise FileNotFoundError
            self.available(face['asset_id'],face['file_version'])
            lookup(cat,face['asset_id'],face['file_version'])
            path = mounted_path(face['thumbnail'],os.getenv('FOTOARCHIVE_SOURCE_DATA'),self.cfg.data_dir)
            return safe_file(path,self.cfg.data_dir/'faces',{'.webp'})

    def frame(self,face_id):
        from fotoarchive.media import PreviewCache
        with closing(Catalog.open_reader(self.cfg)) as cat:
            face = cat.face_info(face_id)
            if not face or not face.get('unit_id'):
                raise FileNotFoundError
            self.available(face['asset_id'],face['file_version'])
            row = lookup(cat,face['asset_id'],face['file_version'])
        path = safe_file(row['path'],self.cfg.root,VIDEO_FORMATS)
        stat = path.stat()
        if (stat.st_size,stat.st_mtime_ns)!=(row['size'],row['mtime_ns']):
            raise FileNotFoundError
        root = self.cfg.data_dir/'previews'
        with self.locks[row['id']%len(self.locks)]:
            preview = PreviewCache(root,self.cfg.preview_budget).get(row|dict(timestamp_ms=face['timestamp_ms']))
        return safe_file(preview,root,{'.jpg'})

    def get(self,kind,asset_id,version):
        self.available(asset_id,version)
        with closing(Catalog.open_reader(self.cfg)) as cat:
            if kind=='thumb' and grid.indexed(cat):
                entry = cat.db.execute("""SELECT thumbnail FROM assets INDEXED BY web_grid
                    WHERE present=1 AND metadata_ready=1 AND id=? AND version=?
                    AND NOT EXISTS(SELECT 1 FROM trash WHERE asset_id=assets.id)""",
                    (asset_id,version)).fetchone()
                if not entry or not entry[0]:
                    raise FileNotFoundError
                thumb = mounted_path(entry[0],os.getenv('FOTOARCHIVE_SOURCE_DATA'),self.cfg.data_dir)
                return safe_file(thumb,self.cfg.data_dir/'thumbnails',{'.webp','.jpg','.png'})
            row = lookup(cat,asset_id,version)
            if kind=='details':
                from fotoarchive.live_photos import decorate
                item = cat.media_units.asset_at(row)
                decorate(cat,[item])
                result = project(item,DETAIL) | detail_coordinates(item)
                unit = item.get('unit_id')
                if row['media_kind']=='photo' or unit:
                    result['faces'] = [project(f,('id','box')) for f in cat.faces_for(asset_id,unit)]
                return result
            if kind in ('live','hover') or (kind=='preview' and row['extension'] in VIDEO_FORMATS):
                if row['extension']!='.mov' or not cat.db.execute(
                        'SELECT 1 FROM live_items WHERE motion_id=?',(asset_id,)).fetchone():
                    raise FileNotFoundError
        if kind=='thumb':
            if not row.get('thumbnail'):
                raise FileNotFoundError
            return safe_file(row['thumbnail'],self.cfg.data_dir/'thumbnails',{'.webp','.jpg','.png'})
        path = safe_file(row['path'],self.cfg.root,SUPPORTED)
        stat = path.stat()
        if (stat.st_size,stat.st_mtime_ns)!=(row['size'],row['mtime_ns']):
            raise FileNotFoundError
        if kind=='original' or (kind=='video' and path.suffix.lower() in VIDEO_FORMATS):
            return path
        if kind in ('live','hover') and path.suffix.lower()=='.mov':
            from .live_preview import preview
            with self.locks[asset_id%len(self.locks)]:
                root = self.cfg.data_dir/'previews'/'live'
                return safe_file(preview(path,row,root,small=kind=='hover'),root,{'.mp4'})
        if kind!='preview':
            raise FileNotFoundError
        from fotoarchive.media import PreviewCache
        cache = self.cfg.data_dir/'previews'
        with self.locks[asset_id%len(self.locks)]:
            return safe_file(PreviewCache(cache,self.cfg.preview_budget).get(row),cache,{'.jpg'})


def save_selection(cfg,data,inbox=None):
    if inbox is not None:
        return selections.collect(cfg, inbox, data)
    name = string(data,'name',120)
    cid = string(data,'id',64)
    selected = data.get('items')
    if not isinstance(selected,list) or not 1<=len(selected)<=500:
        raise ValueError('selection')
    ids = []
    for pair in selected:
        if not isinstance(pair,list) or len(pair)!=2:
            raise ValueError('selection')
        ids.append(tuple(map(number,pair)))
    # A short edit transaction. No scanner, schema upgrades or file operations.
    uri = (cfg.data_dir/'catalog.sqlite3').resolve().as_uri()+'?mode=rw'
    with closing(sqlite3.connect(uri,uri=True,timeout=2)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        result = collections_store.edit(db,'add' if cid else 'create',cid,name,ids)
        excluded = visibility.exclusions(db,visibility.snapshot(inbox))
        return result | dict(collections=collections_store.summary(db,excluded=excluded)['collections'])


class Library:
    """All view and model state lives on a single executor thread."""
    def __init__(self,cfg):
        self.cfg = cfg
        self.views = self.encoder = self.index = None
        self.searches = OrderedDict()
        self.text_vectors = OrderedDict()
        self.facets = None
        self.inbox = None

    def open(self):
        if self.views is None:
            self.views = BrowseViews(self.cfg)
        return self.views.control

    def close(self):
        for sess in self.searches.values():
            sess.catalog.close()
        self.searches.clear()
        self.text_vectors.clear()
        if self.index:
            self.index.close()
        if self.views:
            self.views.close()
            self.views = None
        self.encoder = self.index = None

    def status(self):
        stats = self.open().state('startup_status',{}).get('stats',{})
        return project(stats,('metadata','total','embeddings','faces','captions','errors'))

    def warm_search(self):
        """Run on the search thread, separately from directory browsing."""
        if self.index is None:
            self.search_index()
        if self.encoder is None:
            from fotoarchive.inference import Embedder
            # Only the query text is encoded here. Images are never reprocessed.
            if os.name == 'nt':
                candidate = Embedder(self.cfg)
            else:
                candidate = Embedder(self.cfg, provider='CPUExecutionProvider')
            self.text_vectors['фотография'] = candidate.text('фотография')
            self.encoder = candidate

    def text_vector(self, query):
        key = query.strip().lower()
        if key not in self.text_vectors:
            if self.encoder is None:
                self.warm_search()
            self.text_vectors[key] = self.encoder.text(query)
            if len(self.text_vectors) > 64:
                self.text_vectors.popitem(last=False)
        self.text_vectors.move_to_end(key)
        return self.text_vectors[key]

    def prepare_search(self):
        self.warm_search()
        if os.environ.get('FOTOARCHIVE_SEARCH') == 'portable' and grid.indexed(self.open()):
            from . import ranked
            ranked.order_book(self.open())
            self.index.warm_vectors()
            # Exercise each search source and prime the version-checked ID set.
            # Only the owner uses this Library. Other archives have their own route.
            for sort in ('relevance', 'newest'):
                self.page(dict(q='фотография', sort=sort, limit=1, video_moments=False))

    def filtered(self,data,hidden=None):
        if hidden is None:
            hidden = visibility.snapshot(self.inbox)
        return visibility.filtered(self.open(), filters(data), hidden, self.inbox)

    def counts(self,data,hidden=None):
        flt = self.filtered(data,hidden)
        if flt.date_from and flt.date_to and flt.date_from>flt.date_to:
            raise ValueError('date range')
        counts = navigation_counts(self.open(),flt)
        counts['folders'] = [[r['folder'],r['count']] for r in counts['folders']]
        return counts

    def navigation(self,hidden=None):
        cat = self.open()
        db = cat.db
        if hidden is None:
            hidden = visibility.snapshot(self.inbox)
        scope = self.filtered({},hidden)
        rev = cat.state('browse_revision'), hidden, getattr(scope,'recycled',())
        if self.facets is None or self.facets[0]!=rev or monotonic()-self.facets[1]>300:
            sql, params = scope.expression()
            where = (' FROM assets INDEXED BY web_grid WHERE ' if grid.indexed(cat)
                     else ' FROM assets WHERE ')+sql+' '
            bounds = list(db.execute('SELECT min(substr(captured_at,1,10)),max(substr(captured_at,1,10))'+where,params).fetchone())
            cameras = [r[0] for r in db.execute('SELECT DISTINCT camera'+where+'ORDER BY camera',params) if r[0]]
            formats = [r[0] for r in db.execute('SELECT DISTINCT extension'+where+'ORDER BY extension',params) if r[0]]
            self.facets = rev,monotonic(),dict(bounds=bounds,cameras=cameras,formats=formats)
        people = [dict(r) for r in db.execute('SELECT id,name FROM people ORDER BY name')]
        albums = selections.summary(self.inbox,cat) if self.inbox else collections_store.summary(
            db,excluded=getattr(scope,'excluded',()))['collections']
        return self.facets[2] | self.counts({},hidden) | dict(people=people,collections=albums,status=self.status())

    def search_index(self):
        if os.environ.get('FOTOARCHIVE_SEARCH')=='portable':
            if self.index is None:
                from .portable import PortableIndex
                self.index = PortableIndex(self.open())
            return self.index
        from fotoarchive.search import SearchIndex
        if self.index is None:
            self.index = SearchIndex.open_reader(self.open())
        else:
            for table in (self.index.table,self.index.contexts,self.index.faces,self.index.scenes):
                table.checkout_latest()
        return self.index

    def suggestions(self,data):
        from .people import suggestions
        return suggestions(self.search_index(),self.filtered(data),data)

    def ranked(self,flt,query,similar,people,mode,offset,examples=(),rejected=(),sort='newest'):
        cat = self.open()
        collection = cat.db.execute('SELECT revision FROM collections WHERE id=?',(flt.collection_id,)).fetchone() if flt.collection_id else None
        key = (cat.state('browse_revision'),cat.state('video_people_revision'),repr(flt),query,similar,
               tuple(people),mode,tuple(examples),tuple(rejected),sort,collection[0] if collection else None)
        if key in self.searches and (offset or os.environ.get('FOTOARCHIVE_SEARCH')=='portable'):
            self.searches.move_to_end(key)
            return self.searches[key]
        self.search_index()
        groups = []
        if examples:
            from fotoarchive.face_search import resolve_examples
            _,vector = resolve_examples(cat,list(examples))
        elif people:
            import numpy as np
            from fotoarchive.video_people import person_vectors
            for pid in people:
                vectors = [np.asarray(v,dtype=np.float32) for v in person_vectors(cat,pid)]
                row = cat.db.execute('SELECT rejected FROM people WHERE id=?',(pid,)).fetchone()
                if not vectors or not row:
                    raise ValueError('person')
                groups.append(dict(vectors=vectors,rejected=json.loads(row[0])))
            vector = [v for group in groups for v in group['vectors']]
        elif similar:
            vector = cat.vector(similar)
            if vector is None:
                raise ValueError('embedding')
        else:
            vector = self.text_vector(query)
        reader = Catalog.open_reader(self.cfg)
        try:
            session = SearchSession(reader,self.index,1,flt,query,vector,[],mode='face' if people or examples else 'semantic',
                exclude_id=similar or None,face_groups=groups,people_mode=mode,excluded_faces=rejected,
                presentation={'sort':sort})
        except Exception:
            reader.close()
            raise
        if key in self.searches:
            self.searches.pop(key).catalog.close()
        self.searches[key] = session
        while len(self.searches)>3:
            self.searches.popitem(last=False)[1].catalog.close()
        return session

    def page(self,data,hidden=None,*,timing=None):
        self.open()
        flt = self.filtered(data,hidden)
        offset = number(data.get('offset',0),0,10000000)
        limit = number(data.get('limit',72),1,160)
        q = string(data,'q',360)
        people = strings(data,'people',8)
        examples = strings(data,'examples',128)
        rejected = strings(data,'rejected',1024)
        similar = number(data.get('similar',0),0)
        if sum(map(bool,[q,similar,people,examples]))>1 or (rejected and not examples):
            raise ValueError('search mode')
        sort = string(data,'sort',16) or 'newest'
        if sort not in (*SORTS, 'relevance'):
            raise ValueError('sort')
        if ((q or similar) and os.environ.get('FOTOARCHIVE_SEARCH')=='portable'
                and not (flt.geo_bounds or flt.has_gps or flt.place) and grid.indexed(self.open())):
            from . import ranked
            return ranked.page(self,flt,q,similar,sort,offset,limit,lambda item: project(item,CARD),
                               timing if timing is not None else {}, moments=data.get('video_moments') is not False)
        if q or similar or people or examples:
            sess = self.ranked(flt,q,similar,people,'any' if data.get('any') else 'all',offset,examples,rejected,sort)
        else:
            if sort=='relevance':
                sort = 'newest'
            opts = dict(stacks=data.get('stacks',True) is True,visual=True,seconds=5,versions=True,
                        sort=sort,expanded=strings(data,'expanded',512))
            if not (flt.geo_bounds or flt.has_gps or flt.place) and grid.indexed(self.open()):
                view = grid.Grid.select(self.open(), flt, opts['stacks'])
                return view.page(data,opts,flt.media_kind,offset,limit,lambda item: project(item,CARD))
            cmd = dict(id=1,filters=vars(flt),presentation=opts)
            _,sess,_ = self.views.select(cmd,lambda:False,filters=flt)
        p = sess.page(offset=offset,limit=limit,expand=True)
        if ORDER_HINT in data and sess.mode == 'browse' and opts['stacks']:
            ids = [a['id'] for a in p['items'] if (a.get('stack_count') or 0) > 1]
            if ids:
                marks = ','.join('?' for _ in ids)
                for row in sess.catalog.db.execute(f"""SELECT m.asset_id,a.id,a.captured_at,a.filename
                    FROM grouped_matches m JOIN active_search s ON s.ordinal=m.first
                    JOIN assets a ON a.id=s.asset_id WHERE m.asset_id IN ({marks})""",ids):
                    data[ORDER_HINT][row[0]] = dict(id=row[1],captured_at=row[2],filename=row[3])
        result = dict(items=[project(a,CARD) for a in p['items']],total=p['page_total'],
                    files=sess.total if sess.mode=='browse' else p['page_total'],
                    more=bool(p['has_more']),offset=offset)
        if flt.geo_bounds and not offset:
            from fotoarchive.library import Library as DesktopLibrary
            west,south,east,north = map(float,flt.geo_bounds.split(','))
            step = max(east-west,north-south)/36
            places = DesktopLibrary(sess.catalog).places(flt,step=step,labels=False,
                        asset_sql='SELECT asset_id FROM active_search' if sess.mode!='browse' else '')
            result['points'] = [project(point,('latitude','longitude','count','manual_count','metadata_count'))
                                for point in places['points']]
        return result
