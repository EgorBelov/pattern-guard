"""Offline, paired PostgreSQL backups. Restore only to a new isolated Compose project."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess as sp
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
KEY = Path.home() / '.config/pattern-guard/backup.agekey'
DATABASES = {'pattern_guard': ('guard', 'pg_schema_migrations', 'pg_jobs'),
             'tgbot': ('tg', 'schema_migrations', 'submissions')}
AGE = ['docker', 'run', '--rm', '--network', 'none', '-i']


def dev(project):
    return ['docker', 'compose', '--env-file', '/dev/null', '-p', project, '-f', str(ROOT / 'compose.yaml')]


def keygen(key):
    key.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if key.exists() or key.with_suffix('.pub').exists():
        raise SystemExit('Refusing to overwrite an existing backup key')
    secret = sp.check_output([*AGE, 'pgd-age:1', 'age-keygen'], stderr=sp.DEVNULL)
    public = sp.check_output([*AGE, 'pgd-age:1', 'age-keygen', '-y'], input=secret)
    with key.open('xb') as f:
        f.write(secret)
    with key.with_suffix('.pub').open('xb') as f:
        f.write(public)


def postgres(project):
    ids = sp.check_output(['docker', 'ps', '-q', '--filter', f'label=com.docker.compose.project={project}'],
                          text=True).split()
    if len(ids) != 1 or sp.check_output(['docker', 'inspect', '--format',
            '{{index .Config.Labels "com.docker.compose.service"}}', ids[0]], text=True).strip() != 'postgres':
        raise SystemExit('Only postgres may be running. Stop both apps first.')
    return ['docker', 'exec', '-i', ids[0]]


def sql(pg, db, query):
    return sp.check_output([*pg, 'psql', '-XAt', '-v', 'ON_ERROR_STOP=1', '-U', 'postgres', '-d', db,
                            '-c', query], text=True).strip()


def inventory(pg):
    if sql(pg, 'postgres', "SELECT count(*) FROM pg_stat_activity WHERE datname IN ('pattern_guard','tgbot') AND backend_type='client backend'") != '0':
        raise SystemExit('Database clients still connected')
    return {db: sql(pg, db, f'SELECT max(version), (SELECT count(*) FROM {table}) FROM {history}')
            for db, (_, history, table) in DATABASES.items()}


def digest(stream):
    h = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b''):
        h.update(block)
    return h.hexdigest()


def backup(project, directory, public):
    recipient = public.read_text().strip()
    pg = postgres(project)
    before = inventory(pg)
    now = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    dest = directory / f'{project}-{now}-{secrets.token_hex(4)}.age'
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        root = Path(tmp)
        with tempfile.TemporaryFile(dir=root) as plain:
            write_pair(plain, root, pg, project, before, now)
            plain.seek(0)
            with (root / 'pair.age').open('xb') as out:
                sp.run([*AGE, 'pgd-age:1', 'age', '-r', recipient], stdin=plain, stdout=out, check=True)
        os.link(root / 'pair.age', dest)
    return dest


def write_pair(plain, root, pg, project, before, now):
    hashes = {}
    with zipfile.ZipFile(plain, 'w') as pair:
        for db, (role, _, _) in DATABASES.items():
            with tempfile.TemporaryFile(dir=root) as dump:
                sp.run([*pg, 'pg_dump', '-Fc', '--no-acl', '-U', role, db], check=True, stdout=dump)
                dump.seek(0)
                hashes[db] = digest(dump)
                dump.seek(0)
                with pair.open(db, 'w', force_zip64=True) as entry:
                    shutil.copyfileobj(dump, entry)
        if postgres(project) != pg or inventory(pg) != before:
            raise SystemExit('Source changed during backup')
        pair.writestr('manifest.json', json.dumps(dict(format=1, utc=now, project=project,
                                                       inventory=before, sha256=hashes)))


def restore(archive, key):
    project = 'pgd-restore-' + secrets.token_hex(8)
    dc = dev(project)
    with archive.open('rb') as src, tempfile.TemporaryFile() as plain:
        sp.run([*AGE, '-v', f'{key.resolve(strict=True)}:/key:ro', 'pgd-age:1', 'age', '-d', '-i', '/key'],
               stdin=src, stdout=plain, stderr=sp.PIPE, check=True)
        with zipfile.ZipFile(plain) as pair:
            manifest = json.loads(pair.read('manifest.json'))
            if manifest['format'] != 1:
                raise ValueError('unsupported backup format')
            for db in DATABASES:
                with pair.open(db) as dump:
                    if digest(dump) != manifest['sha256'][db]:
                        raise ValueError('dump checksum mismatch')
            if sp.check_output(['docker', 'volume', 'ls', '-q', '--filter', f'name={project}']).strip():
                raise ValueError('restore target already exists')
            print('Restore project:', project, flush=True)
            sp.run([*dc, 'up', '-d', '--wait', '--wait-timeout', '120', 'postgres'], check=True)
            pg = postgres(project)
            for db, (role, _, _) in DATABASES.items():
                if sql(pg, db, "SELECT count(*) FROM pg_tables WHERE schemaname='public'") != '0':
                    raise ValueError('restore target is not empty')
                with pair.open(db) as dump, tempfile.TemporaryFile() as data:
                    shutil.copyfileobj(dump, data)
                    data.seek(0)
                    sp.run([*pg, 'pg_restore', '--single-transaction', '--no-owner', '--no-acl',
                            '-U', role, '-d', db], stdin=data, stderr=sp.DEVNULL, check=True)
            if inventory(pg) != manifest['inventory']:
                raise ValueError('restored inventory mismatch')
    return project


if __name__ == '__main__':
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--identity', type=Path, default=KEY)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('keygen')
    create = commands.add_parser('backup')
    create.add_argument('--project', choices=['pgd-dev', 'pgd-local', 'pgd-prod'], required=True)
    create.add_argument('--recipient', type=Path, default=KEY.with_suffix('.pub'))
    commands.add_parser('restore').add_argument('archive', type=Path)
    args = parser.parse_args()
    if args.command == 'keygen':
        keygen(args.identity)
    elif args.command == 'backup':
        print(backup(args.project, ROOT / 'deploy/backups', args.recipient))
    else:
        print('Verified:', restore(args.archive, args.identity))
