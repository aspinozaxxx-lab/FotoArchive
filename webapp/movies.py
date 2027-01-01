"""Full-length playback derivatives for archived AVI. Never used for exports."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
import os
from pathlib import Path
import shutil
import tempfile
import time

BUDGET = 8 * 1024**3
CLOCK = Fraction(1, 90000)


def encode(source, target):
    import av
    from fotoarchive.video import _stream
    with av.open(str(source), format='avi', options={'protocol_whitelist':'file'}) as incoming:
        stream = _stream(incoming)
        sound = next(iter(incoming.streams.audio), None)
        if not (0 < stream.width * stream.height <= 4096**2):
            raise ValueError('frame size')
        rate = stream.average_rate or 30
        if not 1 <= rate <= 120:
            rate = 30
        with av.open(str(target), 'w', format='mp4', options={'movflags':'+faststart'}) as out:
            video = out.add_stream('libx264', rate=rate)
            scale = min(1, 1920 / max(stream.width,stream.height))
            video.width, video.height = [max(2, round(n*scale/2)*2) for n in (stream.width,stream.height)]
            video.pix_fmt = 'yuv420p'
            video.options = {'preset':'veryfast','crf':'21','threads':'2'}
            video.time_base = video.codec_context.time_base = CLOCK
            if stream.sample_aspect_ratio:
                video.codec_context.sample_aspect_ratio = stream.sample_aspect_ratio
            if sound:
                audio = out.add_stream('aac', rate=48000)
                audio.layout, audio.bit_rate = 'stereo', 160000
                resampler = av.AudioResampler(format='fltp', layout='stereo', rate=48000)
            # Map both tracks onto the same timeline; do not assume constant fps.
            origin = (incoming.start_time or 0) / av.time_base
            frames = samples = 0
            audio_pts = None
            previous = -1
            for frame in incoming.decode(*([stream,sound] if sound else [stream])):
                if isinstance(frame, av.AudioFrame):
                    if audio_pts is None:
                        audio_pts = round(((frame.time or 0) - origin) * 48000)
                    for chunk in resampler.resample(frame):
                        # AVI can timestamp audio in whole MP3 packets. AAC
                        # needs a continuous sample clock, not those coarse ticks.
                        chunk.time_base = Fraction(1,48000)
                        chunk.pts = audio_pts + samples
                        out.mux(audio.encode(chunk))
                        samples += chunk.samples
                    continue
                if frames % 150 == 0:
                    if target.stat().st_size > BUDGET or shutil.disk_usage(target.parent).free < 256*1024**2:
                        raise OSError('playback cache full')
                seconds = frame.time - origin if frame.time is not None else frames/rate
                previous = max(previous+1, round(seconds/CLOCK))
                picture = frame.reformat(width=video.width, height=video.height, format='yuv420p')
                picture.pts, picture.time_base, picture.pict_type = previous, CLOCK, 0
                out.mux(video.encode(picture))
                frames += 1
            if not frames or (sound and not samples):
                raise ValueError('empty track')
            out.mux(video.encode())
            if sound:
                for chunk in resampler.resample(None):
                    chunk.time_base = Fraction(1,48000)
                    chunk.pts = audio_pts + samples
                    out.mux(audio.encode(chunk))
                    samples += chunk.samples
                out.mux(audio.encode())


def build(source, target, expected):
    root = target.parent
    root.mkdir(exist_ok=True, parents=True)
    with tempfile.NamedTemporaryFile(dir=root, suffix='.part', delete=False) as handle:
        temp = Path(handle.name)
    try:
        encode(source, temp)
        st = source.stat()
        if (st.st_size, st.st_mtime_ns) != expected or not temp.stat().st_size:
            raise FileNotFoundError
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)
    entries = []
    for path in root.glob('*.mp4'):
        try:
            st = path.stat()
            entries.append((st.st_mtime, st.st_size, path))
        except OSError:
            pass
    total = sum(size for _, size, _ in entries)
    for stamp, size, path in sorted(entries):
        if total <= BUDGET:
            break
        if path != target and stamp < time.time()-600:
            try:
                path.unlink()
                total -= size
            except OSError:
                pass
    return target


class Movies:
    """One encoder, bounded queue. Cancelling a range never cancels a shared encode."""
    def __init__(self, cfg):
        self.root = cfg.data_dir / 'previews' / 'movies'
        self.pool = ThreadPoolExecutor(1, thread_name_prefix='avi')
        self.jobs = {}

    async def playback(self, source, asset, version, poll=False, private=None):
        stat = source.stat()
        expected = stat.st_size, stat.st_mtime_ns
        if private and private.is_symlink():
            raise FileNotFoundError
        target = (private or self.root) / f'v1-{asset}-{version}-{stat.st_size}-{stat.st_mtime_ns}.mp4'
        if target.is_file() and not target.is_symlink():
            if time.time()-target.stat().st_mtime > 60:
                os.utime(target, None)
            return target
        loop = asyncio.get_running_loop()
        job = self.jobs.get(target)
        if job is None:
            if len(self.jobs) >= 4:
                raise RuntimeError('busy')
            job = loop.run_in_executor(self.pool, build, source, target, expected)
            self.jobs[target] = job
            def completed(future):
                # Leave failed futures available briefly so pollers see the error.
                failed = future.cancelled() or future.exception() is not None
                loop.call_later(30 if failed else 0, self.jobs.pop, target, None)
            job.add_done_callback(completed)
        if poll and not job.done():
            return None
        return await asyncio.shield(job)

    def close(self):
        self.pool.shutdown(cancel_futures=True)
