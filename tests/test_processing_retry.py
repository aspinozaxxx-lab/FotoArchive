"""Synthetic archives only. No live SSH, model or original media."""
from contextlib import closing
from io import BytesIO
from types import SimpleNamespace
import errno
import json
import sqlite3

from PIL import Image, IptcImagePlugin
import pytest

from fotoarchive import location
from fotoarchive.video_caption import validate_caption
from scripts import gpu_gateway as bridge
from test_fast_grid import unified
from test_gateway import Loopback, queue
from test_phone import inbox
from test_workspace_v07 import catalog
from webapp import disk, phone, processing


def stage(controller, users, name):
    report = controller.report(users,probe=False)['archives'][0]
    return next(x for x in report['stages'] if x['id']==name)


def test_failed_model_retry_is_new_work_over_same_cached_blob(inbox,catalog,monkeypatch):
    controller,users = queue(inbox,catalog,1,'caption')
    users[0][0].name='test'
    client = controller.connection = Loopback(monkeypatch)
    clock = [1000]
    monkeypatch.setattr(processing.time,'time',lambda:clock[0])
    attempts = []
    def service(verb,path,data=None):
        if path=='jobs':
            attempts.append(data['context'].get('attempt',0))
        if path=='jobs/0':
            return dict(status='done',result=dict(stages={},errors={'caption':'JSONDecodeError: private.jpg'}))
        return client.service(verb,path,data)
    monkeypatch.setattr(bridge,'call',service)
    controller.run(*controller.next_job(users))
    status = stage(controller,users,'caption')
    assert (status['retrying'],status['errors'],status['pending'])==(1,0,1)
    assert 'private' not in json.dumps(status)
    assert not controller.next_job(users)
    clock[0]+=59
    assert not controller.next_job(users)
    clock[0]+=1
    processing.change(inbox,'caption',False)
    assert not controller.next_job(users)
    processing.change(inbox,'caption',True)
    with closing(inbox._open()) as db:
        assert db.execute("SELECT error_code FROM analysis WHERE stage='caption'").fetchone()[0]=='model_output'
    monkeypatch.setattr(processing,'material',lambda *a:pytest.fail('decoded twice'))
    controller.run(*controller.next_job(users))
    status = stage(controller,users,'caption')
    assert (status['done'],status['retrying'],status['errors'])==(1,0,0)
    assert attempts==[0,1] and len(client.files)==1
    assert client.saved==[('0','discarded'),('1','saved')]
    assert controller.next_job(users) is None


def test_retries_are_bounded_and_survive_restart(inbox,catalog,monkeypatch):
    controller,users = queue(inbox,catalog,1)
    users[0][0].name='test'
    clock = [2000]
    monkeypatch.setattr(processing.time,'time',lambda:clock[0])
    for pause in (60,300,1800):
        job = controller.next_job(users)[2]
        processing.save(inbox,job,None,failed=True,reason='timeout')
        inbox = phone.PhoneInbox(inbox.root)
        users[0] = users[0][0],inbox
        clock[0]+=pause-1
        assert not controller.next_job(users)
        clock[0]+=1
    job = controller.next_job(users)[2]
    processing.save(inbox,job,None,failed=True,reason='timeout')
    clock[0]+=86400
    controller = processing.Controller(catalog.cfg)
    users[0] = users[0][0],phone.PhoneInbox(inbox.root)
    assert not controller.next_job(users)
    status = stage(controller,users,'faces')
    assert status['errors']==1 and status['retrying']==0 and status['pending']==0
    assert status['issues']==['Истекло время ожидания · 1']


def test_upgrade_only_reopens_unclassified_failures_once(inbox):
    inbox.root.mkdir()
    with closing(sqlite3.connect(inbox.database)) as db:
        db.executescript("""CREATE TABLE analysis(stage TEXT,asset INTEGER,version INTEGER,model TEXT,
            offset_ms INTEGER DEFAULT 0, state TEXT DEFAULT 'pending', value BLOB,
            PRIMARY KEY(stage,asset,version,model,offset_ms));
            INSERT INTO analysis VALUES('video',1,1,'m',0,'segment',x'12');
            INSERT INTO analysis VALUES('video',1,1,'m',30000,'failed',NULL);""")
    with closing(inbox._open()) as db:
        assert [tuple(r) for r in db.execute('SELECT state,attempts,value FROM analysis ORDER BY offset_ms')]==[
            ('segment',0,b'\x12'),('retry',1,None)]
    processing.save(inbox,('video',1,1,'m',30000),{'description':'ok'},more=60000)
    with closing(phone.PhoneInbox(inbox.root)._open()) as db:
        assert [r[0] for r in db.execute('SELECT state FROM analysis ORDER BY offset_ms')]==[
            'segment','segment','pending']


def test_repair_only_bad_snapshot_segments_preserves_successes(unified,catalog):
    cfg,box = unified
    with catalog.db as db:
        db.execute("""INSERT INTO jobs(asset_id,stage,file_version,model_version,status)
                      VALUES(7,'video',1,'old','error')""")
        for t,state in [(0,'error'),(30000,'done'),(60000,'error')]:
            uid = f'7:segment:{t}'
            db.execute("INSERT INTO units(id,asset_id,kind,timestamp_ms) VALUES(?,7,'segment',?)",(uid,t))
            db.execute("""INSERT INTO unit_jobs(unit_id,stage,file_version,model_version,status)
                          VALUES(?,'video',1,'old',?)""",(uid,state))
    user = SimpleNamespace(owner=True,name='test')
    users = [(user,box)]
    processing.change(box,'video',True)
    controller = processing.Controller(cfg)
    try:
        assert stage(controller,users,'video')['retrying']==1
        jobs = controller.next_job(users,grouped=True)[2]
        assert [j[-1] for j in jobs]==[0,60000]
        processing.save(box,jobs[0],{'one':1},more=30000)
        assert not stage(controller,users,'video')['done']
        processing.save(box,jobs[1],{'two':2},more=90000)
        info = stage(controller,users,'video')
        assert info['done']==1 and not info['errors'] and not info['pending']
        assert not controller.next_job(users)
        assert catalog.db.execute("SELECT count(*) FROM unit_jobs WHERE stage='video' AND status='error'").fetchone()[0]==2
    finally:
        controller.library.close()
    restarted = processing.Controller(cfg)
    try:
        assert not restarted.next_job(users)
        assert stage(restarted,users,'video')['done']==1
    finally:
        restarted.library.close()


def test_videos_keep_valid_observations_without_guessing_times():
    good = dict(start_ms=30500,end_ms=31000,description='дверь открыта')
    bad = dict(start_ms=0,end_ms=10,description='виден дом')
    data = dict(description='дом',events=[bad,good])
    with pytest.raises(ValueError):
        validate_caption(data,30000,60000)
    validated = validate_caption(data,30000,60000,omit_invalid_times=True)
    assert validated['events']==[good] and validated['description']=='дом'
    for broken in ('{"description":"partial',{'description':' '},{'description':'x','events':[False]}):
        with pytest.raises(ValueError):
            validate_caption(broken,30000,60000,omit_invalid_times=True)


def test_compact_photo_prompt_requires_valid_description():
    from fotoarchive.remote_worker import photo_caption
    class Model:
        def describe(self,**kwargs):
            raise ValueError('Модель не завершила ответ')
        def complete(self,prompt,schema,**kwargs):
            assert kwargs['image_data']==b'jpeg'
            prompts.append(prompt)
            return dict(description='снимок' if len(prompts)<3 else '',objects=[],actions=[],uncertainties=[])
    prompts = []
    with pytest.raises(ValueError):
        photo_caption(Model(),b'jpeg',0)
    for n in (1,2):
        assert photo_caption(Model(),b'jpeg',n)['description']=='снимок'
    with pytest.raises(ValueError):
        photo_caption(Model(),b'jpeg',3)
    assert len(set(prompts))==3


def test_disk_io_delay_kept_on_restart_and_cleared_on_success(unified,catalog,monkeypatch):
    cfg,box = unified
    p = box.media/'test.jpg'
    Image.new('RGB',(16,16)).save(p)
    def unavailable(*args):
        raise OSError(errno.EIO,'test')
    with monkeypatch.context() as patch:
        patch.setattr(disk,'inspect',unavailable)
        disk.Scanner(cfg).scan(box,False,0)
    disk.Scanner(cfg).scan(box,False,0)
    with closing(box._open()) as db:
        assert db.execute('SELECT attempts FROM disk_retries').fetchone()[0]==1
        db.execute('UPDATE disk_retries SET due=1')
    disk.Scanner(cfg).scan(box,False,0)
    with closing(box._open()) as db:
        assert not db.execute('SELECT * FROM disk_retries').fetchall()
        assert db.execute('SELECT error FROM disk_files').fetchone()[0]==0


def test_bad_iptc_does_not_prevent_location(tmp_path,monkeypatch):
    path = tmp_path/'sample.jpg'
    Image.new('RGB',(12,12)).save(path)
    def broken(image):
        raise SyntaxError('bad tag')
    monkeypatch.setattr(IptcImagePlugin,'getiptcinfo',broken)
    assert location.extract_location(path)['latitude'] is None


def test_gateway_rejects_arbitrary_attempts():
    for value in (True,-1,4,'1'):
        with pytest.raises(ValueError):
            bridge.Bridge().start(0,dict(stage='video',scope='owner',size=0,attempt=value),BytesIO())


def test_reuse_complete_video_segment_only_on_exact_match(unified,catalog):
    from fotoarchive.video_archive import initialize
    cfg,box = unified
    initialize(catalog)
    job = ('video',7,1,processing.MODELS['video'],0)
    assert processing.segment_end(0,60000,3840,2160)==7000
    with catalog.db as db:
        db.execute('UPDATE assets SET duration_ms=60000 WHERE id=7')
        db.execute("INSERT INTO units(id,asset_id,kind,timestamp_ms) VALUES('sample',7,'segment',0)")
        db.execute("""INSERT INTO unit_jobs(unit_id,stage,file_version,model_version,status)
                      VALUES('sample','video',1,?,'done')""",(job[3],))
        db.execute("INSERT INTO video_segments(unit_id,end_ms,base_json) VALUES('sample',30000,?)",
                   (json.dumps(dict(description='test')),))
        assert not processing.snapshot_segment(db,job)
        db.execute("INSERT INTO video_caption_vectors VALUES('sample',1,?,?)",
                   (processing.MODELS['embedding'],bytes(3072)))
        assert processing.snapshot_segment(db,job)==(dict(snapshot_unit='sample',caption=dict(description='test')),30000)
        assert not processing.snapshot_segment(db,(*job[:3],'other',0))
        assert not processing.snapshot_segment(db,('video',7,2,job[3],0))
        db.execute("UPDATE video_segments SET end_ms=29000")
        assert not processing.snapshot_segment(db,job)
