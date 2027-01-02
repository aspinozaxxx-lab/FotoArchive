"""Use FotoArchive's existing Protomaps cache, served behind the LAN login."""
from pathlib import Path
import re
import threading

from fotoarchive.map_tiles import TileCache


class Maps:
    def __init__(self,cfg):
        self.root = cfg.data_dir/'maps'/'detailed'
        self.assets = Path(__file__).parent.parent/'fotoarchive'/'assets'/'map'
        self.lock = threading.Lock()
        self.cache = None

    def read(self,name):
        if name in ('maplibre-gl.js','maplibre-gl.css','basemaps.js'):
            kind = 'text/css' if name.endswith('.css') else 'text/javascript'
            return (self.assets/name).read_bytes(),kind
        with self.lock:
            if self.cache is None:
                self.cache = TileCache(self.root)
                threading.Thread(target=self.cache.prepare_base,daemon=True,name='web-map-base').start()
        tile = re.fullmatch(r'tiles/(\d{1,2})/(\d{1,5})/(\d{1,5})\.mvt',name)
        if tile:
            return self.cache.tile(*map(int,tile.groups())),'application/vnd.mapbox-vector-tile'
        font = re.fullmatch(r'fonts/(Noto Sans (?:Regular|Medium|Italic))/(\d{1,5}-\d{1,5}\.pbf)',name)
        if font:
            return self.cache.resource('fonts','/'.join(font.groups())),'application/x-protobuf'
        if re.fullmatch(r'sprites/v4/(light|dark)(@2x)?\.(json|png)',name):
            kind = 'application/json' if name.endswith('.json') else 'image/png'
            return self.cache.resource('sprites',name[len('sprites/'):]),kind
        raise FileNotFoundError

    def close(self):
        if self.cache:
            self.cache.close()
