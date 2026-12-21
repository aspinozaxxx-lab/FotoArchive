"""Play one silent Live Photo at thumbnail resolution, off the UI thread."""
from collections import deque
from threading import Event
from time import monotonic

from PySide6.QtCore import QRunnable
from PySide6.QtGui import QImage, QTransform


class LiveHover(QRunnable):
    def __init__(self, path, side):
        super().__init__()
        self.path = path
        self.side = min(512, max(160, side))
        self.cancel = Event()
        # A slow UI drops frames instead of accumulating queued Qt events.
        self.latest = deque(maxlen=1)
        self.finished = Event()

    def run(self):
        try:
            import av
            from .video import _stream
            with av.open(self.path, options={'protocol_whitelist':'file,crypto,data'}) as container:
                stream = _stream(container)
                if stream.width*stream.height > 4096**2:
                    return
                fps = max(1, min(120, float(stream.average_rate or 30)))
                while not self.cancel.is_set():
                    base = monotonic()
                    last = -1
                    for n, frame in enumerate(container.decode(stream)):
                        if self.cancel.is_set() or n >= 600:
                            return
                        if not n:
                            origin = frame.time or 0
                            angle = frame.rotation or float(stream.metadata.get('rotate',0))
                            scale = min(1,self.side/max(frame.width,frame.height))
                            w,h = max(1,round(frame.width*scale)),max(1,round(frame.height*scale))
                        t = frame.time-origin if frame.time is not None else n/fps
                        if t > 11:
                            return
                        if t-last < 1/32:
                            continue
                        if self.cancel.wait(base+t-monotonic()):
                            return
                        rgb = frame.reformat(width=w, height=h, format='rgb24')
                        plane = rgb.planes[0]
                        image = QImage(plane,w,h,plane.line_size,QImage.Format_RGB888).copy()
                        if angle:
                            image = image.transformed(QTransform().rotate(-angle))
                        self.latest.append(image)
                        last = t
                    if last < 0 or self.cancel.wait(base+last+1/fps-monotonic()):
                        return
                    container.seek(int(stream.start_time or 0),stream=stream)
        except (OSError,ValueError,TypeError,RuntimeError,OverflowError):
            # The original may go offline between catalogue lookup and hover.
            pass
        finally:
            self.finished.set()
