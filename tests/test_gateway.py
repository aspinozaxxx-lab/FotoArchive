"""Synthetic traffic through the same bounded protocol as the home server."""
from contextlib import closing
from hashlib import sha256
from io import BytesIO, StringIO
from types import SimpleNamespace
import subprocess

import pytest
from PIL import Image

from scripts import gpu_gateway as bridge
from webapp import processing
from test_phone import inbox, publish
from test_workspace_v07 import catalog


def test_cpu_is_measured_on_gateway_and_invalid_samples_are_absent(monkeypatch, catalog):
    stat = iter(['cpu  1 2 3 4 5 6 7 8 9 10\ncpu0 500 500', 'cpu  2 2 5 11 5 6 7 8 12 13'])
    monkeypatch.setattr(bridge, 'open', lambda *a, **kw: StringIO(next(stat)), raising=False)
    monkeypatch.setattr(bridge, 'call', lambda *a: dict(state='working', private='ignored', rate=12))
    monkeypatch.setattr(bridge, 'gpu_sample', lambda: (94, 4200, 32000))
    monkeypatch.setattr(bridge.time, 'sleep', lambda _: None)
    sample = bridge.health()
    assert sample['cpu_util'] == 30 and sample['util'] == 94 and 'private' not in sample
    assert bridge.cpu_usage((100, 40), (120, 60)) == 0
    assert bridge.cpu_usage((100, 40), (120, 40)) == 100
    assert bridge.cpu_usage((100, 40), (100, 40)) is None
    assert bridge.cpu_usage((100, 40), (120, 39)) is None
    class Status:
        def __init__(self, _): pass
        def request(self, op):
            assert op == 'status'
            return dict(sample, secret='hidden')
        def close(self): pass
    monkeypatch.setattr(processing, 'Gateway', Status)
    def report():
        return processing.Controller(catalog.cfg).report([])['gpu']
    assert report() == dict(cpu_util=30, util=94, used=4200, total=32000, state='working', rate=12)
    for bad in (None, '5', True, -1, 200):
        sample['cpu_util'] = bad
        assert 'cpu_util' not in report()
    del sample['cpu_util']
    assert report()['util'] == 94


def test_cpu_visible_with_failed_gpu_probe(monkeypatch):
    times = iter([(100, 50), (200, 125)])
    monkeypatch.setattr(bridge, 'cpu_times', lambda: next(times))
    monkeypatch.setattr(bridge.time, 'sleep', lambda _: None)
    monkeypatch.setattr(bridge, 'call', lambda *a: dict(state='ready'))
    def fail():
        raise subprocess.TimeoutExpired('smi', 4)
    monkeypatch.setattr(bridge, 'gpu_sample', fail)
    sample = bridge.health()
    assert sample['cpu_util'] == 25 and sample['state'] == 'gpu_unavailable'
    assert 'util' not in sample


class Loopback:
    """Local supervisor stand-in, including a cache, acknowledgements and disconnects."""
    def __init__(self, monkeypatch):
        self.window = bridge.WINDOW
        self.files, self.jobs, self.saved = {}, {}, []
        self.events = []
        self.link = bridge.Bridge()
        self.disconnect = False
        monkeypatch.setattr(bridge, 'call', self.service)

    def service(self, verb, path, data=None):
        if path == 'lease':
            return dict(state='ready')
        if path.startswith('blobs/'):
            key = path[6:]
            if verb == 'HEAD':
                return key in self.files
            assert key not in self.files and sha256(data).hexdigest() == key
            self.files[key] = data
            return {}
        if path == 'jobs':
            assert data['context']['origin'] == 'owner'
            assert data['blob'] in self.files
            key = str(len(self.jobs))
            self.jobs[key] = next(iter(data['stages']))
            return dict(key=key)
        if path.startswith('jobs/'):
            if self.disconnect:
                raise ConnectionError
            key = path[5:]
            return dict(status='done', result=dict(stages={self.jobs[key]:dict(test=key)}))
        assert path == 'receipts'
        self.saved.extend(data['receipts'].items())
        return {}

    def request(self, op, data=b'', **kwargs):
        self.events.append((op, kwargs.get('slot', 0)))
        return self.link.handle(dict(op=op, **kwargs), BytesIO(data))

    def close(self):
        self.link.close()


def test_scoped_gateway_accepts_legacy_and_refuses_unknown_slots(monkeypatch):
    client = Loopback(monkeypatch)
    original = b'opaque'
    start = dict(blob=sha256(original).hexdigest(), size=len(original), stage='faces',
                 scope='owner', version=processing.MODELS['faces'])
    for slot in (True, -1, 4, '0'):
        with pytest.raises(ValueError):
            client.request('start', original, **start, slot=slot)
    with pytest.raises(ValueError):
        client.request('start', b'bad___', **start)
    assert client.request('start', original, **start)['state'] == 'submitted'
    with pytest.raises(ValueError):
        client.request('start', original, **start)
    with pytest.raises(KeyError):
        client.request('poll', slot=1, key='0')
    assert client.request('poll')['value'] == {'test':'0'}
    assert client.request('ack', saved=True)['state'] == 'ok'
    assert client.saved == [('0', 'saved')]


def queue(box, catalog, count=7, stage='faces'):
    for n in range(count):
        image = BytesIO()
        Image.new('RGB', (120, 120), (n*8, 41, 126)).save(image, 'JPEG')
        publish(box, image.getvalue())
    user = SimpleNamespace(archive_id='owner', owner=False)
    processing.change(box, stage, True)
    controller = processing.Controller(catalog.cfg)
    return controller, [(user, box)]


def test_bounded_pipeline_matches_each_receipt_and_reuses_uploaded_inputs(inbox, catalog, monkeypatch):
    controller, users = queue(inbox, catalog)
    client = controller.connection = Loopback(monkeypatch)
    controller.run(*controller.next_job(users, grouped=True))
    events = [pair for pair in client.events if pair[0] != 'cache']
    assert events[:5] == [('start', n) for n in range(4)] + [('poll', 0)]
    assert not client.link.pending and len(client.saved) == 7
    with closing(inbox._open()) as db:
        values = db.execute("SELECT value FROM analysis WHERE stage='faces' ORDER BY asset DESC")
        import json, zlib
        assert [json.loads(zlib.decompress(row[0]))['test'] for row in values] == [str(i) for i in range(7)]
    processing.change(inbox, 'caption', True)
    controller.run(*controller.next_job(users, grouped=True))
    assert len(client.files) == 7 and len(client.saved) == 14 and not controller.next_job(users)


def test_broken_pipeline_keeps_every_unconfirmed_job(inbox, catalog, monkeypatch):
    controller, users = queue(inbox, catalog)
    client = controller.connection = Loopback(monkeypatch)
    client.disconnect = True
    with pytest.raises(ConnectionError):
        controller.run(*controller.next_job(users, grouped=True))
    assert not client.saved and controller.connection is None and controller.active is None
    assert len(controller.next_job(users, grouped=True)[2]) == 7


def test_stop_prevents_additional_dispatch_and_old_gateway_uses_one_slot(inbox, catalog, monkeypatch):
    controller, users = queue(inbox, catalog)
    client = controller.connection = Loopback(monkeypatch)
    del client.window
    request = client.request
    def pause(op, *args, **kw):
        if op == 'start':
            processing.change(inbox, 'all', False)
        return request(op, *args, **kw)
    client.request = pause
    controller.run(*controller.next_job(users, grouped=True))
    assert len(client.saved) == 1 and not controller.next_job(users)
    processing.change(inbox, 'all', True)
    assert len(controller.next_job(users, grouped=True)[2]) == 6


def test_per_stage_turns_and_video_lookahead(inbox, catalog, monkeypatch):
    controller, users = queue(inbox, catalog, count=26)
    assert len(controller.next_job(users, grouped=True)[2]) == processing.TURN['faces']
    processing.change(inbox, 'video', True)
    with closing(inbox._open()) as db:
        db.execute("""INSERT INTO analysis(stage,asset,version,model)
            SELECT 'video',asset,1,? FROM analysis WHERE stage='faces'""", (processing.MODELS['video'],))
    args = controller.next_job(users, grouped=True)
    assert len(args[2]) == processing.TURN['video']
    assert controller.next_job(users, grouped=True)[2][0][0] == 'faces'
    monkeypatch.setattr(processing, 'material', lambda *args: (b'video', '', 30000))
    client = controller.connection = Loopback(monkeypatch)
    controller.run(*args)
    assert [op for op, _ in client.events if op != 'cache'][:3] == ['start', 'start', 'poll']
    with closing(inbox._open()) as db:
        assert db.execute("SELECT count(*) FROM analysis WHERE state='segment'").fetchone()[0] == 4
        assert db.execute("SELECT count(*) FROM analysis WHERE offset_ms=30000 AND state='pending'").fetchone()[0] == 4


def test_no_geo_text_needs_no_remote_upload(inbox, catalog, monkeypatch):
    controller, users = queue(inbox, catalog, count=1, stage='location')
    client = controller.connection = Loopback(monkeypatch)
    monkeypatch.setattr(processing, 'material', lambda *args: (b'empty', '', None))
    controller.run(*controller.next_job(users, grouped=True))
    assert not client.events and not controller.next_job(users)
