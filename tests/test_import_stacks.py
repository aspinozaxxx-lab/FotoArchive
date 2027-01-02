"""Private vault bursts, with synthetic receipts and a small real desktop catalogue."""
from contextlib import closing
from datetime import datetime, timedelta
import json

import pytest

from test_phone import inbox, photo, publish
from test_workspace_v07 import catalog
from webapp import import_stacks as stacks, phone, processing, visibility
from webapp.library import Library


def add(box, stamp, *, camera='A', folder='С iPhone', kind='photo', original=None, live=False):
    captured = (datetime(2003,5,1,10) + timedelta(seconds=stamp)).isoformat() if stamp is not None else None
    with closing(box._open()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        i = db.execute('SELECT coalesce(max(id),0)+1 FROM imports').fetchone()[0]
        aid = phone.BASE+2*i
        item = dict(id=aid,version=1,filename=original or f'c{i:04}.jpg',media_kind=kind,
                    camera=camera,extension='.jpg',captured_at=captured,folder=folder,
                    stack_count=1,stack_expanded=False)
        if live:
            item.update(live_id=aid+1,live_version=1)
        spec = {} if folder=='С iPhone' else {'directory':folder}
        db.execute('INSERT INTO imports VALUES(?,?,?,?,?)',(i,str(i),json.dumps(spec),1,json.dumps(item)))
        stacks.publish(db,i)
        return aid


def embed(box, aid, vector, model=stacks.EMBED_VERSION):
    job = ('embedding',aid,1,model,0)
    with closing(box._open()) as db:
        db.execute('INSERT OR IGNORE INTO analysis(stage,asset,version,model,offset_ms) VALUES(?,?,?,?,?)',job)
    processing.save(box,job,vector,failed=vector is None)


def test_finish_does_not_wait_for_thumbnails_or_change_the_inbox(inbox):
    a,b = [publish(inbox,photo()+bytes([n]))[1] for n in (1,2)]
    result = inbox.catalog_page(None, {})
    assert (result['phone_total'], result['files'], result['total']) == (2,2,1)
    cover, = result['items']
    assert cover['stack_count']==2 and not cover['stack_expanded']
    assert cover['id']==b
    page = inbox.catalog_page(None,dict(expanded=[cover['stack_key']]))
    assert [r['id'] for r in page['items']]==[b,a]
    assert all(r['stack_expanded'] for r in page['items'])
    for options in (dict(stacks=False), dict(import_stacks=False)):
        assert inbox.catalog_page(None,options)['total']==2
    assert [r['stack_count'] for r in inbox.page(0,10)['items']]==[1,1]
    with closing(inbox._open()) as db:
        assert db.execute('SELECT count(*) FROM preview_jobs').fetchone()[0]==2
        assert db.execute('SELECT count(*) FROM analysis').fetchone()[0]==0


def test_retroactive_backfill_reuses_existing_results_for_each_vault(tmp_path):
    for n in range(2):
        (tmp_path/str(n)).mkdir()
        box = phone.PhoneInbox(tmp_path/str(n),archive_id=str(n))
        box.create_private()
        a,b = add(box,0),add(box,15)
        embed(box,a,[1,0])
        embed(box,b,[1,0] if n==0 else [0,1])
        with closing(box._open()) as db:
            db.execute('DROP TABLE burst_photos')
            db.execute('DROP TABLE burst_state')
            db.execute("""UPDATE imports SET spec=json_set(spec,'$.captured_at',json_extract(item,'$.captured_at')),
                          item=json_set(item,'$.captured_at',NULL)""")
            before = [tuple(r) for r in db.execute('SELECT * FROM imports')]
            prior = [tuple(r) for r in db.execute('SELECT * FROM analysis')]
        for _ in range(2):
            new = phone.PhoneInbox(box.root,archive_id=str(n))
            page = new.catalog_page(None,{})
            assert page['total']==n+1
            assert page['files']==2
            with closing(new._open()) as db:
                assert [tuple(r) for r in db.execute('SELECT * FROM imports')]==before
                assert [tuple(r) for r in db.execute('SELECT * FROM analysis')]==prior
                assert db.execute('SELECT count(*) FROM burst_changes').fetchone()[0]==0


def test_reconnect_split_and_repair_only_nearby_groups(inbox,monkeypatch):
    distant = [add(inbox,t) for t in (1000,1004)]
    a,b = add(inbox,0),add(inbox,10)
    assert inbox.catalog_page(None,{})['total']==3
    touched = []
    original = stacks._assign
    def track(db,rows):
        rows = list(rows)
        touched.extend(phone.BASE+2*r[0] for r in rows)
        return original(db,rows)
    monkeypatch.setattr(stacks,'_assign',track)
    middle = add(inbox,5)
    assert inbox.catalog_page(None,{})['total']==2
    with closing(inbox._open()) as db:
        db.execute('DELETE FROM imports WHERE id=?',((middle-phone.BASE)//2,))
    assert inbox.catalog_page(None,{})['total']==3
    embed(inbox,a,[1,0])
    embed(inbox,b,[0,1])
    before = inbox.catalog_page(None,{})
    assert before['total']==3
    embed(inbox,b,[1,0],model='obsolete')
    assert inbox.catalog_page(None,{})==before
    embed(inbox,b,[.93,.36])
    after = inbox.catalog_page(None,{})
    assert after['total']==2 and after['phone_revision']>before['phone_revision']
    assert after['files']==before['files']==4
    embed(inbox,b,None)
    assert inbox.catalog_page(None,{})['total']==3
    assert set(distant).isdisjoint(touched)


def test_visual_boundary_invalid_vectors_and_missing_dates(inbox):
    for i,vector in enumerate(([1.,0.],[1,0],[1,0],[0,0],[1,0,0],['bad'],[1,0])):
        aid = add(inbox,[0,15,31,40,49,60,74][i])
        embed(inbox,aid,vector)
    add(inbox,None)
    add(inbox,None)
    add(inbox,0,camera='B')
    add(inbox,0,kind='video')
    result = inbox.catalog_page(None,{})
    assert result['files']==11 and result['total']==10
    assert inbox.catalog_page(None,dict(unknown_date=True))['total']==2
    assert inbox.catalog_page(None,dict(media_kind='video'))['total']==1


def test_disk_folders_live_and_hidden_members(inbox):
    folder='С диска/Событие'
    add(inbox,0,folder=folder+'/RAW')
    live = add(inbox,4,folder=folder+'/JPEG',live=True)
    add(inbox,5,folder=folder+'/Другое')
    add(inbox,0)
    assert inbox.catalog_page(None,{})['total']==3
    page = inbox.catalog_page(None,dict(folder=folder))
    cover = next(r for r in page['items'] if r['stack_count']==2)
    assert cover['id']==live and cover['live_id']==live+1
    visibility.folders(inbox,None,dict(folder=folder+'/RAW',hidden=True))
    visible = inbox.catalog_page(None,dict(folder=folder,expanded=[cover['stack_key']]))
    assert all(r['stack_count']==1 for r in visible['items'])
    assert visible['total']==visible['files']==2
    visibility.folders(inbox,None,dict(folder=folder+'/RAW',hidden=False))
    assert inbox.catalog_page(None,dict(folder=folder))==page
    assert inbox.page(0,10)['total']==1


@pytest.mark.parametrize('order', ['newest','oldest','name','added'])
def test_mixed_pages_do_not_split_or_lose_interleaved_stacks(inbox,catalog,order):
    for seconds in (2,6,9,37,42):
        add(inbox,seconds)
    with closing(Library(catalog.cfg)) as reader:
        opts=dict(sort=order,include_phone=True,import_stacks=True)
        folded=inbox.catalog_page(reader,opts)
        assert folded['files']==15 and folded['phone_total']==5
        keys = [r['stack_key'] for r in folded['items'] if r.get('stack_count',1)>1]
        assert len(keys)==4
        for expand in ([],keys[:1],keys):
            data=dict(opts,expanded=expand)
            page=inbox.catalog_page(reader,data)
            json.dumps(page)
            assert page['total']==len(page['items'])
            for k in expand:
                positions=[i for i,a in enumerate(page['items']) if a.get('stack_key')==k]
                assert len(positions)==page['items'][positions[0]]['stack_count']
                assert positions==list(range(positions[0],positions[0]+len(positions)))
            for size in (1,2,4):
                items=[]
                for start in range(0,page['total']+1,size):
                    part=inbox.catalog_page(reader,dict(data,offset=start,limit=size))
                    assert part['more']==(start+size<page['total'])
                    items.extend(part['items'])
                assert items==page['items']
        assert len({r['id'] for r in page['items']})==15
        assert inbox.catalog_page(reader,dict(opts,stacks=False))['total']==15
