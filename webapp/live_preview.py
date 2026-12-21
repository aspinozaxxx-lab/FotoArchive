"""Small silent H.264 playback copies. Only for authenticated Live Photo requests."""
from fractions import Fraction
import os
from pathlib import Path
import tempfile
import time

BUDGET = 512*1024**2


def encode(source,target,side=1440):
    import av
    from fotoarchive.video import _stream
    with av.open(str(source),options={'protocol_whitelist':'file,crypto,data'}) as incoming:
        stream = _stream(incoming)
        if stream.width*stream.height>4096*4096:
            raise ValueError('frame size')
        rate = stream.average_rate or 30
        if not 1<=rate<=120:
            rate = 30
        with av.open(str(target),'w',format='mp4',options={'movflags':'+faststart'}) as out:
            video = None
            previous = -1
            for n,frame in enumerate(incoming.decode(stream)):
                if n>600:
                    raise ValueError('frame limit')
                if not video:
                    rotate = int(frame.rotation or float(stream.metadata.get('rotate',0)))%360
                    scale = min(1,side/max(frame.width,frame.height))
                    w,h = (max(2,round(dim*scale/2)*2) for dim in (frame.width,frame.height))
                    video = out.add_stream('libx264', rate=rate)
                    video.pix_fmt = 'yuv420p'
                    video.width,video.height = (h,w) if rotate in (90,270) else (w,h)
                    video.options = {'preset':'veryfast','crf':'19','threads':'2'}
                    video.time_base = video.codec_context.time_base = Fraction(1,90000)
                    start = frame.time or 0
                pts = max(previous+1,round(((frame.time-start) if frame.time is not None else n/rate)*90000))
                if pts>11*90000:
                    raise ValueError('clip length')
                previous = pts
                if rotate:
                    import numpy as np
                    rgb = frame.reformat(width=w,height=h,format='rgb24').to_ndarray()
                    image = av.VideoFrame.from_ndarray(np.ascontiguousarray(np.rot90(rgb,rotate//90)),format='rgb24')
                else:
                    image = frame.reformat(width=w,height=h,format='yuv420p')
                image.pts,image.time_base = pts,video.time_base
                image.pict_type = 0
                out.mux(video.encode(image))
            if not video:
                raise ValueError('no frames')
            out.mux(video.encode())


def preview(path,row,root,small=False):
    root.mkdir(exist_ok=True,parents=True)
    stem = f"{row['id']}_{row['version']}_{row['mtime_ns']}"
    target = root/(stem+('_tile.mp4' if small else '.mp4'))
    if target.is_file():
        try:
            os.utime(target,None)
        except OSError:
            pass
        return target
    with tempfile.NamedTemporaryFile(dir=root,suffix='.part',delete=False) as handle:
        temp = Path(handle.name)
    try:
        encode(path,temp,480 if small else 1440)
        st = path.stat()
        if (st.st_size,st.st_mtime_ns)!=(row['size'],row['mtime_ns']):
            raise FileNotFoundError
        os.replace(temp,target)
    finally:
        temp.unlink(missing_ok=True)
    files = []
    for p in root.glob('*.mp4'):
        try:
            st = p.stat()
            files.append((st.st_mtime,st.st_size,p))
        except OSError:
            pass
    total = sum(size for _,size,_ in files)
    for stamp,size,p in sorted(files):
        if total<=BUDGET:
            break
        if p!=target and time.time()-stamp>60:
            try:
                p.unlink()
                total -= size
            except OSError:
                pass
    return target
