from contextlib import closing
import sqlite3
import pytest

from test_phone import publish, photo, resource
from test_workspace_v07 import catalog
from webapp import folders, phone, disk, selections
from webapp.consolidate import assemble


@pytest.fixture
def box(tmp_path,monkeypatch):
    root = tmp_path/'vault'
    root.mkdir()
    (root/'.fotoarchive-vault').touch()
    box = phone.PhoneInbox(root/'archive',archive_id='test')
    box.root.mkdir()
    box.create_private()
    monkeypatch.setattr(phone,'RESERVE',0)
    return box


def spec(dest,data,name='img.jpg'):
    return dict(directory=dest['name']+'/Камера',folder_token=dest['token'],files=[resource(data,name)])


def transfer(box,payload,data):
    uid = box.begin(payload)['upload_id']
    box.chunk(uid,'main',0,data)
    return box.finish(uid)['id']


def test_folder_resume_rename_and_merge_no_overwrite(box,catalog):
    assert box.database.name=='catalog.sqlite3'
    assert not (box.root/'imports.sqlite3').exists()
    job = dict(name='Отпуск',signature='a'*64)
    dest = folders.prepare(box,job)
    assert not dest['resume']
    data = photo()
    payload = spec(dest,data)
    uid = box.begin(payload)['upload_id']
    box.chunk(uid,'main',0,data[:33])
    box = phone.PhoneInbox(box.root,archive_id='test')
    assert folders.prepare(box,job)==dict(dest,resume=True)
    assert box.begin(payload)['offsets']==dict(main=33)
    box.chunk(uid,'main',33,data[33:])
    aid = box.finish(uid)['id']
    file = box.media/'Отпуск'/'Камера'/'img.jpg'
    assert file.read_bytes()==data
    assert box.get('original',aid,1)[0].samefile(file)
    assert box.get('thumb',aid,1).is_file()
    assert box.begin(payload)['complete']
    assert box.catalog_page(None,dict(folder='Отпуск'))['files']==1
    assert box.page(0,20)['files']==0
    second = dict(job,signature='b'*64)
    conflict = folders.prepare(box,second)
    assert conflict['conflict'] and conflict['merge']
    separate = folders.prepare(box,dict(second,choice='rename',rename='Море'))
    assert separate['name']=='Море' and folders.prepare(box,second)['token']==separate['token']
    transfer(box,spec(separate,data),data)
    assert (box.media/'Море'/'Камера'/'img.jpg').read_bytes()==data
    merged = folders.prepare(box,dict(job,signature='c'*64,choice='merge'))
    assert box.begin(spec(merged,data))['complete']
    different = data+b'changed'
    other = transfer(box,spec(merged,different),different)
    assert file.read_bytes()==data
    assert file.with_name('img (2).jpg').read_bytes()==different
    assert box.get('original',other,1)[1]=='img (2).jpg'
    disk.Scanner(catalog.cfg).scan(box,False,0)
    assert box.catalog_page(None,{})['files']==3
    _, iphone = publish(box,data)
    assert box.get('original',iphone,1)[0].is_relative_to(box.media/'IPhoneUpload')
    assert box.page(0,20)['files']==1
    selections.trash(catalog.cfg,box,dict(op='remove',items=[[aid,1]]))
    entry = selections.trash(catalog.cfg,box,dict(op='list'))['items'][0]
    selections.trash(catalog.cfg,box,dict(op='purge',ticket=entry['trash_ticket'],items=[[aid,1]]))
    assert not file.exists() and file.with_name('img (2).jpg').read_bytes()==different


def test_folder_binding_rejects_reserved_names_links_and_other_batches(box,tmp_path):
    for name in ('..','a/b','a\\b','..x','.hidden','',':','C:','/'):
        with pytest.raises(ValueError):
            folders.prepare(box,dict(name=name,signature='a'*64))
    for name in ('iphoneupload','FotoArchive-Uploads'):
        result = folders.prepare(box,dict(name=name,signature='f'*64,choice='merge'))
        assert result['conflict'] and not result['merge']
    outside = tmp_path/'outside'
    outside.mkdir()
    (box.media/'Link').symlink_to(outside,target_is_directory=True)
    assert not folders.prepare(box,dict(name='Link',signature='0'*64))['merge']
    target = folders.prepare(box,dict(name='Море',signature='b'*64))
    payload = spec(target,photo())
    for p in (dict(payload,directory='Чужой'),dict(payload,folder_token='9'*32),
              dict(payload,directory='Море/../Other'),dict(payload,directory='Море/.secret')):
        with pytest.raises(ValueError):
            box.begin(p)
    (box.media/'Море'/'Камера').symlink_to(outside,target_is_directory=True)
    with pytest.raises(ValueError):
        box.begin(payload)
    assert not list(outside.iterdir())


def test_merge_databases_on_copies_and_final_sync(box,tmp_path):
    staged = tmp_path/'test.sqlite3'
    publish(box,photo())
    assert assemble(staged,box.database)['imports']==1
    publish(box,photo('PNG'),'f.png')
    assert assemble(staged,box.database,refresh=True)['imports']==2
    with closing(sqlite3.connect(staged)) as db:
        assert db.execute('PRAGMA integrity_check').fetchall()==[('ok',)]
        assert db.execute('SELECT high FROM receipt_counter').fetchone()==(2,)
        assert db.execute('SELECT archive_id FROM archive_identity').fetchone()==('test',)
    with pytest.raises(ValueError):
        assemble(box.database,box.database)
