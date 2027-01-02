"""Restricted SSH command on the FotoArchive GPU host. No shell or arbitrary job lookups."""
import hashlib
import http.client
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time


WINDOW = 4
MAX_PACKED = 256 * 1024**2 + 65536


def call(verb, path, data=None):
    """Only reach the local FotoArchive supervisor. Its token stays on this host."""
    if isinstance(data, dict):
        data = json.dumps(data).encode()
    token = Path(__file__).with_name('token').read_text().strip()
    c = http.client.HTTPConnection('127.0.0.1', 18765, timeout=45)
    try:
        c.request(verb, '/' + path, data, headers={'Authorization': 'Bearer ' + token})
        response = c.getresponse()
        if verb == 'HEAD' and response.status in (200, 404):
            return response.status == 200
        if response.status != 200:
            raise ConnectionError
        return json.loads(response.read())
    finally:
        c.close()


def cpu_times():
    # Aggregate all logical processors. Guest time is already in user/nice.
    with open('/proc/stat', encoding='ascii') as f:
        name, *fields = f.readline().split()
    if name != 'cpu' or len(fields) < 8:
        raise ValueError
    ticks = list(map(int, fields[:8]))
    return sum(ticks), ticks[3] + ticks[4]


def cpu_usage(before, after):
    elapsed = after[0] - before[0]
    idle = after[1] - before[1]
    if elapsed > 0 and 0 <= idle <= elapsed:
        return round(100 * (elapsed - idle) / elapsed)


def gpu_sample():
    compat = Path('/opt/fotoarchive/nvml-compat/bin/nvidia-smi')
    args = [str(compat) if compat.is_file() else '/usr/bin/nvidia-smi',
            '--query-gpu=utilization.gpu,memory.used,memory.total', '--format=csv,noheader,nounits']
    raw = subprocess.check_output(args, timeout=4, stderr=subprocess.DEVNULL)
    util, used, total = map(int, raw.splitlines()[0].split(b','))
    return util, used, total


def health():
    status = call('GET', 'status')
    result = {k: status[k] for k in ('state', 'rate', 'cache_bytes', 'cache_limit') if k in status}
    result['window'] = WINDOW
    try:
        before = cpu_times()
    except (OSError, ValueError):
        before = None
    # Short independent sample, including when CUDA is idle or unavailable.
    try:
        first = gpu_sample()
        time.sleep(.35)
        util, used, total = gpu_sample()
        result.update(util=round((first[0] + util) / 2), used=used, total=total)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        time.sleep(.35)
        result['state'] = 'gpu_unavailable'
    if before is not None:
        try:
            result['cpu_util'] = cpu_usage(before, cpu_times())
        except (OSError, ValueError):
            pass
    return result


class Bridge:
    """One lease and a bounded set of receipts scoped to this SSH connection."""
    def __init__(self):
        self.session = secrets.token_hex(24)
        self.pending = {}
        self.status = None
        self.renew_at = 0

    def renew(self):
        if time.monotonic() >= self.renew_at:
            self.status = call('POST', 'lease', dict(session=self.session, active=True))['state']
            self.renew_at = time.monotonic() + 3
        return self.status

    def close(self):
        if self.status is not None:
            call('POST', 'lease', dict(session=self.session, active=False))

    def start(self, slot, request, stream):
        stage, size, scope = request['stage'], request['size'], request['scope']
        attempt = request.get('attempt', 0)
        if (slot in self.pending or type(size) is not int or not 0 <= size <= MAX_PACKED
                or type(attempt) is not int or not 0 <= attempt <= 3
                or stage not in ('embedding', 'faces', 'location', 'caption', 'video')
                or not re.fullmatch(r'owner|[a-f0-9]{32}', scope)):
            raise ValueError
        context = dict(origin=scope)
        if attempt:
            # A new inference key, but still the same cached media blob.
            # Network reconnects reuse the key for this exact attempt.
            context['attempt'] = attempt
        if stage == 'video':
            context.update(model='omni', people=[])
        if stage == 'location':
            context.update(location={'geo_text': request['location'][:2048]})
        key = request['blob']
        if not re.fullmatch('[a-f0-9]{64}', key):
            raise ValueError
        if size:
            # An earlier segment may be running as the next one arrives.
            data = bytearray(size)
            pos = 0
            while pos < size:
                n = stream.readinto(memoryview(data)[pos:pos+1024**2])
                if not n:
                    raise EOFError
                pos += n
                if self.pending:
                    self.renew()
            if hashlib.sha256(data).hexdigest() != key:
                raise ValueError
        state = self.renew()
        if state in ('waiting_training', 'gpu_unavailable', 'retrying'):
            return dict(state=state)
        if not call('HEAD', 'blobs/' + key):
            if not size:
                return dict(state='missing')
            call('PUT', 'blobs/' + key, data)
        self.renew()
        job = call('POST', 'jobs', dict(session=self.session, blob=key,
                   stages={stage: request['version']}, context=context))
        self.pending[slot] = job['key'], stage
        return dict(state='submitted')

    def handle(self, request, stream):
        op = request['op']
        # A previous home server uses slot 0 exclusively.
        slot = request.get('slot', 0)
        if type(slot) is not int or not 0 <= slot < WINDOW:
            raise ValueError
        if op == 'status':
            return health()
        if op == 'cache':
            key = request['blob']
            if not re.fullmatch('[a-f0-9]{64}', key):
                raise ValueError
            return dict(state='hit' if call('HEAD', 'blobs/' + key) else 'miss')
        if op == 'start':
            return self.start(slot, request, stream)
        key, stage = self.pending[slot]
        state = self.renew()
        if op == 'poll':
            result = call('GET', 'jobs/' + key)
            if result['status'] != 'done':
                return dict(state=state)
            output = result['result']
            if stage in output['stages'] and not output.get('errors'):
                return dict(state='done', value=output['stages'][stage],
                            provider=output.get('providers', {}).get(stage, ''))
            # Never forward traces, model output, filenames or user data.
            error = str((output.get('errors') or {}).get(stage,'')).lower()
            if any(s in error for s in ('timeout','timed out','истекло время')):
                reason = 'timeout'
            elif any(s in error for s in ('json','модель не завершила','описани','ответ модели',
                                          'временные отметки','unterminated','expecting ')):
                reason = 'model_output'
            else:
                reason = 'gpu'
            return dict(state='failed', reason=reason)
        if op == 'ack':
            receipt = 'saved' if request['saved'] is True else 'discarded'
            call('POST', 'receipts', dict(session=self.session, receipts={key:receipt}))
            del self.pending[slot]
            return dict(state='ok')
        raise ValueError


def main():
    bridge = Bridge()
    try:
        stream = sys.stdin.buffer
        while line := stream.readline(16384):
            if not line.endswith(b'\n'):
                break
            reply = bridge.handle(json.loads(line), stream)
            print(json.dumps(reply, separators=(',', ':'), allow_nan=False), flush=True)
    except Exception:
        print('{"state":"unavailable"}', flush=True)
    finally:
        bridge.close()


if __name__ == '__main__':
    main()
