"""The original account owns its existing snapshot; every additional account owns a new directory."""
from contextlib import closing
from dataclasses import dataclass
import os
from pathlib import Path
import re
import secrets
import sqlite3
import unicodedata

from .phone import PhoneInbox


@dataclass(frozen=True)
class Account:
    name: str
    password_hash: str
    folder: str
    archive_id: str
    temporary: bool

    @property
    def owner(self):
        return self.archive_id == 'owner'


def username(value):
    if not isinstance(value, str):
        raise ValueError('user')
    value = unicodedata.normalize('NFC', value.strip())
    if not 1 <= len(value) <= 100 or any(unicodedata.category(c).startswith('C') for c in value):
        raise ValueError('user')
    return value


def folder_name(name):
    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,62}', name):
        raise ValueError('folder')
    if re.fullmatch(r'CON|PRN|AUX|NUL|COM\d|LPT\d', name, re.I):
        raise ValueError('reserved folder')
    return name


class Accounts:
    def __init__(self, cfg, initial):
        data = cfg.data_dir.resolve()
        base = os.environ.get('FOTOARCHIVE_ARCHIVES')
        self.root = Path(base) if base else data / 'archives'
        if (data/'.vault-required').exists():
            marker = self.root/'.fotoarchive-vault'
            if (not marker.is_file() or marker.is_symlink() or
                    marker.read_bytes()!=(data/'.vault-required').read_bytes() or
                    not (data/'phone-inbox'/('catalog.sqlite3' if (data/'phone-inbox'/'.catalog-v2').is_file()
                                             else 'imports.sqlite3')).is_file() or
                    not (data/'phone-inbox').resolve().is_relative_to(self.root)):
                raise ValueError('archive volume not mounted')
        if not self.root.is_absolute() or (base and not self.root.is_dir()):
            raise ValueError('missing archive volume')
        photos = cfg.root.resolve()
        if (self.root.resolve() != self.root or self.root.is_relative_to(photos) or
                photos.is_relative_to(self.root) or data.is_relative_to(self.root)):
            raise ValueError('archive roots overlap')
        private = data / 'web-accounts'
        private.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.database = private / 'users.sqlite3'
        if private.is_symlink() or self.database.is_symlink():
            raise ValueError('invalid account storage')
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS users(
                login TEXT PRIMARY KEY, name TEXT NOT NULL, password_hash TEXT NOT NULL,
                folder TEXT NOT NULL UNIQUE COLLATE NOCASE, archive_id TEXT NOT NULL UNIQUE,
                temporary INTEGER NOT NULL DEFAULT 0)''')
            name = username(initial['user'])
            row = db.execute("SELECT name FROM users WHERE archive_id='owner'").fetchone()
            if not row:
                db.execute("INSERT INTO users VALUES (?,?,?,'','owner',0)",
                           (name.casefold(), name, initial['password_hash']))
            elif row[0] != name:
                raise ValueError('owner does not match the existing archive')
        if os.name == 'posix':
            self.database.chmod(0o600)
        self.users = {}
        self.reload()

    def reload(self):
        with closing(sqlite3.connect(self.database)) as db:
            self.users = {row[0]: Account(*row[1:]) for row in db.execute(
                'SELECT login,name,password_hash,folder,archive_id,temporary FROM users')}

    def folder(self, account):
        if account.owner:
            raise ValueError('owner uses original paths')
        path = self.root / folder_name(account.folder)
        marker = path / '.fotoarchive-id'
        if (path.resolve(strict=True) != path or marker.is_symlink() or
                marker.read_text('ascii') != account.archive_id):
            raise FileNotFoundError('wrong archive')
        return path

    def add(self, name, folder, password_hash, temporary):
        name = username(name)
        path = self.root / folder_name(folder)
        if self.root.resolve(strict=True) != self.root:
            raise FileNotFoundError
        archive_id = secrets.token_hex(16)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute('INSERT INTO users VALUES (?,?,?,?,?,?)',
                       (name.casefold(), name, password_hash, folder, archive_id, temporary))
            # Never reuse, claim, move or remove an existing folder, even if it is empty.
            path.mkdir(mode=0o700)
            with (path / '.fotoarchive-id').open('x', encoding='ascii') as marker:
                marker.write(archive_id)
                marker.flush()
                os.fsync(marker.fileno())
            PhoneInbox(path, archive_id=archive_id).create_private()
        self.reload()

    def change(self, account, new_hash):
        with closing(sqlite3.connect(self.database)) as db, db:
            result = db.execute('''UPDATE users SET password_hash=?,temporary=0
                                   WHERE archive_id=? AND password_hash=?''',
                                (new_hash, account.archive_id, account.password_hash))
            if result.rowcount != 1:
                raise ValueError('stale credentials')
        self.reload()
