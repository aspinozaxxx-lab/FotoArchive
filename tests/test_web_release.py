from pathlib import Path
import subprocess
import io
import tarfile

import pytest

from scripts import deploy_web


def test_restricted_mac_key_accepts_only_the_two_reviewed_operations():
    commit = '0123456789abcdef' * 2 + 'a' * 8
    for mode in ('check','apply'):
        assert deploy_web.parse_operation(f'fotoarchive {mode} {commit}') == (mode,commit)
    for invalid in ('','bash','fotoarchive deploy ', 'fotoarchive apply HEAD',
                    'fotoarchive check ' + commit + '\n','fotoarchive apply ' + commit + ' extra',
                    'fotoarchive check ' + commit[:-1], 'fotoarchive check ' + commit.upper()):
        with pytest.raises(ValueError):
            deploy_web.parse_operation(invalid)


def test_archive_uses_committed_blobs_only(tmp_path):
    def git(*args):
        return subprocess.check_output(['git', *args], cwd=tmp_path)
    git('init','-q')
    (tmp_path/'webapp').mkdir()
    code = tmp_path/'webapp'/'app.js'
    code.write_bytes(b'const view = 1;\n')
    git('add','--','webapp/app.js')
    git('-c','user.name=Fixture','-c','user.email=test@example.invalid',
        '-c','commit.gpgsign=false','commit','-qm','fixture')
    (tmp_path/'webapp'/'local.key').write_text('test fixture',encoding='utf-8')
    sha,data = deploy_web.package(tmp_path)
    assert sha == git('rev-parse','HEAD').decode().strip()
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        assert archive.getnames() == ['webapp/app.js']
        assert archive.extractfile('webapp/app.js').read() == b'const view = 1;\n'
    code.write_bytes(b'new uncommitted content')
    with pytest.raises(ValueError,match='Commit changes'):
        deploy_web.package(tmp_path)
    assert deploy_web.package(Path(tmp_path),from_server=True) == (sha,data)
