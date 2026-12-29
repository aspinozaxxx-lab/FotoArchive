"""Deploy a reviewed code-only commit to an existing FotoArchive Compose host."""
import argparse
import hashlib
import io
import os
import tarfile
import tempfile
from pathlib import Path
import re
import shlex
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
# This list is deliberately narrower than the project. Never send local files,
# certificates, working tree changes, models or databases to the host.
PATHS = ('webapp', 'fotoarchive/*.py', 'fotoarchive/assets/map',
         'requirements-web.txt', 'deploy/web')
REMOTE = r"""
set -euo pipefail
umask 077
cd "$HOME/fotoarchive"
exec 9>.web-release.lock
flock -n 9
docker() { sudo -n docker "$@"; }
dc() { docker compose --env-file "$PWD/compose.env" -f "$PWD/release/deploy/web/compose.yaml" "$@"; }
cid=$(dc ps -q web)
test -n "$cid"
old=$(docker inspect -f '{{.Image}}' "$cid")
test "$old" = "$(docker image inspect -f '{{.Id}}' fotoarchive-web:local)"
test -d release && test ! -L release
stage=$(mktemp -d "stage-$1.XXXXXXXX")
trap 'if [[ "$stage" == stage-* && -d "$stage" ]]; then rm -rf -- "$stage"; fi' EXIT
cat > "$stage/package.tar"
echo "$2  $stage/package.tar" | sha256sum -c -
mkdir "$stage/src"
tar -xf "$stage/package.tar" -C "$stage/src" --no-same-owner
for file in requirements-web.txt deploy/web/{compose.yaml,Dockerfile,Dockerfile.dockerignore,requirements.txt}; do
    cmp "release/$file" "$stage/src/$file"
done
cp "$stage/src/deploy/web/Dockerfile.dockerignore" "$stage/src/.dockerignore"
image=fotoarchive-web:stage-$1
docker build --network=none --pull=false -q -t "$image" -f - "$stage/src" <<'DOCKER'
FROM fotoarchive-web:local
USER root
RUN python -c "import shutil; shutil.rmtree('/app/fotoarchive'); shutil.rmtree('/app/webapp')"
COPY --chmod=0755 fotoarchive/ /app/fotoarchive/
COPY --chmod=0755 webapp/ /app/webapp/
USER 1000:1000
RUN python -c "import webapp.server, webapp.reconcile, webapp.snapshot"
DOCKER
test "$old" = "$(docker image inspect -f '{{.Id}}' fotoarchive-web:local)"
test "$cid" = "$(dc ps -q web)"
docker run --rm --network none --read-only --memory 1g --cpus=1 --cap-drop=ALL \
    --security-opt no-new-privileges --volumes-from "$cid:ro" \
    --tmpfs /tmp:rw,noexec,nosuid,size=100m "$image" python -c '
import sqlite3
from webapp.server import Settings
from webapp.reconcile import Reconciler
from webapp.phone import PhoneInbox
c=Settings.load()
assert c.root.is_dir()
db=sqlite3.connect("file:/data/portable/browse.sqlite3?mode=ro&immutable=1",uri=True)
assert db.execute("select 1 from assets where present=1 limit 1").fetchone()
PhoneInbox("/tmp/test")._open().close()
print("Read-only catalogue and temporary inbox OK")'
if [ "$3" != apply ]; then echo "Preflight OK. Running service unchanged."; exit; fi
dc exec -T web python -c '
import sqlite3,sys,time,pathlib
p=pathlib.Path("/data/phone-inbox/imports.sqlite3")
if p.is_file():
    db=sqlite3.connect(p.as_uri()+"?mode=ro",uri=True)
    if db.execute("select 1 from imports where item is null and updated>? limit 1",(time.time()-600,)).fetchone():
        sys.exit("Active upload. Retry later.")'
probe() {
    dc exec -T web python -c '
import ssl,http.client,pathlib,hashlib
c=http.client.HTTPSConnection("127.0.0.1",8743,timeout=4,context=ssl._create_unverified_context())
c.connect()
assert c.sock.getpeercert(binary_form=True)==pathlib.Path("/config/FotoArchive.cer").read_bytes()
c.request("GET","/app.js")
r=c.getresponse()
assert r.status==200 and r.read()==pathlib.Path("/app/webapp/app.js").read_bytes()
c.request("GET","/api/navigation")
assert c.getresponse().status==401'
}
probe
previous="release-before-$stage"
docker tag "$old" fotoarchive-web:previous
restore() {
    trap - ERR HUP INT TERM
    set +e
    if test -d "$previous"; then
        if test -d release; then mv release "$stage/failed"; fi
        mv "$previous" release
        docker tag "$old" fotoarchive-web:local
        dc up -d --no-deps --no-build web
        echo "Restored previous release" >&2
    fi
    exit 1
}
trap restore ERR HUP INT TERM
mv release "$previous"
mv "$stage/src" release
docker tag "$image" fotoarchive-web:local
dc up -d --no-deps --no-build web
for n in {1..20}; do
    if probe 2>/dev/null && [ "$(docker inspect -f '{{.Image}}' "$(dc ps -q web)")" = "$(docker image inspect -f '{{.Id}}' "$image")" ]; then
        trap - ERR HUP INT TERM
        echo "HTTPS and authentication OK. Installed $1. Previous sources in $previous."
        exit 0
    fi
    sleep 1
done
restore
"""


def package(root=ROOT, *, from_server=False):
    def git(*args):
        return subprocess.check_output(['git', *args], cwd=root)
    rev = git('rev-parse', '--verify', 'HEAD^{commit}').decode().strip()
    if not re.fullmatch('[a-f0-9]{40}', rev):
        raise ValueError('commit')
    paths = git('ls-files', '-z', '--', *PATHS).decode().strip('\0').split('\0')
    allowed = re.compile(r'(webapp/[\w-]+\.(py|js|html|css|svg)|fotoarchive/[\w-]+\.py|'
                         r'fotoarchive/assets/map/[\w.-]+\.(js|css|html|txt|md)|'
                         r'requirements-web\.txt|deploy/web/(compose.yaml|Dockerfile|Dockerfile.dockerignore|requirements.txt))')
    if not all(allowed.fullmatch(p) for p in paths):
        raise ValueError('unexpected path in web distribution')
    if not from_server and git('status', '--porcelain', '--untracked-files=no', '--', *PATHS):
        raise ValueError('Commit changes first')
    # Read the committed blobs directly. Git archive can apply platform-specific
    # checkout filters, including Windows CRLF conversion of the Dockerfile.
    tree = git('ls-tree', '-r', rev, '--', *paths).splitlines()
    if len(tree) != len(paths) or not all(row.startswith(b'100') for row in tree):
        raise ValueError('symlink, submodule or missing entry in distribution')
    blobs = b''.join(row.split()[2] + b'\n' for row in tree)
    source = io.BytesIO(subprocess.check_output(['git', 'cat-file', '--batch'], input=blobs, cwd=root))
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode='w') as archive:
        for row in tree:
            oid, kind, size = source.readline().split()
            if kind != b'blob' or oid != row.split()[2]:
                raise ValueError('invalid Git object')
            entry = tarfile.TarInfo(row.split(b'\t')[1].decode())
            entry.size = int(size)
            archive.addfile(entry, source)
            if source.read(1) != b'\n':
                raise ValueError('truncated Git object')
    return rev, out.getvalue()


def parse_operation(command):
    match = re.fullmatch(r'fotoarchive (check|apply) ([a-f0-9]{40})', command)
    if not match:
        raise ValueError('Only FotoArchive check and apply are supported')
    return match.groups()


def incoming():
    """Run only as a pinned, independently installed SSH forced command.

    The key selects one of two operations and the expected branch tip. Neither
    the shell program, the archive nor a git URL ever comes from the SSH client.
    """
    import fcntl
    mode, expected = parse_operation(os.environ.get('SSH_ORIGINAL_COMMAND',''))
    os.umask(0o077)
    home = Path.home()
    os.environ.clear()
    os.environ.update(HOME=str(home), PATH='/usr/bin:/bin', LANG='C.UTF-8',
                      GIT_TERMINAL_PROMPT='0', GIT_CONFIG_GLOBAL='/dev/null',
                      GIT_CONFIG_NOSYSTEM='1', GIT_ALLOW_PROTOCOL='https')
    parent = home / 'fotoarchive'
    with (parent / '.source-check.lock').open('a') as lock, tempfile.TemporaryDirectory(dir=parent) as tmp:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        def git(*args):
            return subprocess.check_output(['git', *args], cwd=tmp, stdin=subprocess.DEVNULL, timeout=90)
        git('init','--quiet')
        git('fetch','--quiet','--no-tags','--no-recurse-submodules','--depth=1',
            'https://github.com/aspinozaxxx-lab/FotoArchive.git','refs/heads/codex/video-av-processing')
        if git('rev-parse','FETCH_HEAD').decode().strip() != expected:
            raise ValueError('The remote branch has changed. Check the commit before continuing.')
        git('update-ref','HEAD',expected)
        git('read-tree',expected)
        sha, data = package(Path(tmp), from_server=True)
        if sha != expected:
            raise ValueError('Unexpected commit')
        digest = hashlib.sha256(data).hexdigest()
        return subprocess.run(['/bin/bash','-c',REMOTE,'web-release',sha,digest,mode],
                              cwd=parent, input=data).returncode


def main():
    if sys.argv[1:] == ['--receive']:
        try:
            return incoming()
        except ValueError as exc:
            sys.exit(str(exc))
        except (OSError,subprocess.SubprocessError):
            sys.exit('Server source check failed')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('host', help='SSH destination or alias with a verified host key')
    parser.add_argument('--identity', type=Path)
    parser.add_argument('--known-hosts', type=Path)
    parser.add_argument('--apply', action='store_true', help='activate after successful preflight')
    parser.add_argument('--restricted', action='store_true', help='use a check/apply-only SSH key')
    args = parser.parse_args()
    if not re.fullmatch(r'[\w.][\w.@-]*', args.host):
        parser.error('Invalid destination')
    rev, data = package()
    digest = hashlib.sha256(data).hexdigest()
    cmd = ['ssh', '-oBatchMode=yes', '-oStrictHostKeyChecking=yes', '-oForwardAgent=no',
           '-oConnectTimeout=10', '-oServerAliveInterval=20', '-oClearAllForwardings=yes']
    if args.identity:
        cmd.extend(['-oIdentitiesOnly=yes', '-i', str(args.identity.resolve())])
    if args.known_hosts:
        cmd.extend(['-oHostKeyAlgorithms=ssh-ed25519', '-oUserKnownHostsFile="' + str(args.known_hosts.resolve()) + '"'])
    mode = 'apply' if args.apply else 'check'
    print(mode, rev, len(data), 'bytes', flush=True)
    if args.restricted:
        return subprocess.run(cmd + ['-T',args.host,'fotoarchive',mode,rev], stdin=subprocess.DEVNULL).returncode
    cmd.extend([args.host, shlex.join(['bash', '-c', REMOTE, 'web-release', rev, digest, mode])])
    return subprocess.run(cmd, input=data).returncode


if __name__ == '__main__':
    sys.exit(main())
