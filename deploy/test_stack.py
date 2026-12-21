"""Exercise the two release images on fresh, uniquely named, offline Compose volumes."""

import argparse
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess as sp
import tempfile
import time

from backup import ROOT, backup, dev, keygen, postgres, restore, sql


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def check_pair(pg):
    job = sql(pg, 'tgbot', "SELECT job_id FROM submissions WHERE status='completed' AND message_id=71")
    require(job and sql(pg, 'tgbot', 'SELECT count(*) FROM submissions') == '1', 'missing or duplicated submission')
    require(sql(pg, 'tgbot', 'SELECT next_offset FROM polling_state') == '43', 'wrong polling cursor')
    require(sql(pg, 'pattern_guard', "SELECT j.id FROM pg_jobs j JOIN pg_message_versions m ON m.id=j.message_version_id WHERE m.message_id='-10001:71' AND j.status='completed'") == job, 'broken cross-DB link')
    return job


def previous(dc, pg, tmp):
    for service, directory, target in [('api', 'src/storage/migrations', '/app/src/storage/migrations'),
                                       ('telegram-bot', 'apps/telegram-bot/migrations', '/app/migrations')]:
        folder = tmp / service
        folder.mkdir()
        folder.chmod(0o755)
        migrations = sorted((ROOT / directory).glob('*.sql'))
        for path in migrations[:-1]:
            copy = Path(shutil.copyfile(path, folder / path.name))
            copy.chmod(0o644)
        mounts = ['-v', f'{folder}:{target}:ro']
        if service == 'api':
            # Simulate the previous release with its original checksums, including schema.sql.
            manifest = tmp / 'migrations.sha256'
            entries = (ROOT / 'src/storage/migrations.sha256').read_text(encoding='utf-8').splitlines()
            require(entries[-1].endswith(f'  migrations/{migrations[-1].name}'), 'unexpected last migration')
            manifest.write_text('\n'.join(entries[:-1]) + '\n', encoding='utf-8')
            manifest.chmod(0o644)
            mounts.extend(['-v', f'{manifest}:/app/src/storage/migrations.sha256:ro'])
        cmd = ['python', 'main.py', 'migrate'] if service == 'telegram-bot' else ['python', '-c', '''
import asyncio
from storage.postgres import Storage
async def init():
    db = Storage()
    await db.open()
    await db.initialize()
    await db.close()
asyncio.run(init())
''']
        sp.run([*dc, 'run', '--rm', '--no-deps', '-T', *mounts, service, *cmd], check=True)
    sql(pg, 'tgbot', """INSERT INTO connections(channel_id, discussion_chat_id, owner_id, moderators, profile_id, state)
                       VALUES (-10001,-10002,111111111,'{111111111}','default','active')""")


def test(dc, project, tmp):
    def compose(*args, **kwargs):
        return sp.run([*dc, *args], check=True, **kwargs)

    def up(*services):
        compose('up', '-d', '--no-build', '--wait', '--wait-timeout', '180', *services)

    compose('build')
    up('postgres')
    pg = postgres(project)
    require(sql(pg, 'postgres', "SELECT has_database_privilege('guard','tgbot','connect') OR has_database_privilege('tg','pattern_guard','connect')") == 'f', 'cross-DB access')
    previous(dc, pg, tmp)
    up()
    guide = sp.check_output([*dc, 'exec', '-T', 'api', 'cat', '/app/user-guide.html'])
    require(guide == (ROOT / 'docs/user-guide.html').read_bytes() and guide.count(b'__PGD_COMMIT__') == 1,
            'missing or stale public guide')
    images = {}
    for service in ('api', 'telegram-bot'):
        cid = sp.check_output([*dc, 'ps', '-q', service], text=True).strip()
        images[service] = sp.check_output(['docker', 'inspect', '--format', '{{.Image}}', cid], text=True).strip()
        compose('exec', '-T', service, 'python', '-c', '''
from pathlib import Path
import os
if not os.getuid() or any(p.name in ('.env','.git','.venv','data') or p.suffix == '.xlsx' for p in Path('.').rglob('*')):
    raise SystemExit('unexpected image contents or root user')
''')
    for db, history, folder, extra in [('tgbot', 'schema_migrations', 'apps/telegram-bot/migrations', 0),
                                        ('pattern_guard', 'pg_schema_migrations', 'src/storage/migrations', 1)]:
        require(int(sql(pg, db, f'SELECT count(*) FROM {history}')) == len(list((ROOT / folder).glob('*.sql'))) + extra,
                'incomplete migration history')
    deadline = time.monotonic() + 60
    while sql(pg, 'tgbot', "SELECT count(*) FROM submissions WHERE status='completed'") == '0':
        require(time.monotonic() < deadline, 'synthetic post not processed')
        time.sleep(1)
    job = check_pair(pg)
    compose('exec', '-T', 'telegram-bot', 'python', '-', input=(ROOT / 'deploy/smoke.py').read_bytes())
    compose('exec', '-T', '-e', 'PGUARD_API_KEY=wrong', 'api', 'python', '-c', '''
import httpx
from api.readiness import ready
try:
    ready()
except httpx.HTTPStatusError as exc:
    if exc.response.status_code != 401:
        raise
else:
    raise SystemExit('wrong API key did not yield 401')
''')
    compose('stop', 'api')
    compose('exec', '-T', 'telegram-bot', 'python', '-c', '''
import asyncio
from pguard_tg.app.readiness import ready
from pguard_tg.clients.common import ApiError
try:
    asyncio.run(ready())
except ApiError as exc:
    if exc.code not in ('api_connection', 'api_timeout'):
        raise
else:
    raise SystemExit('API outage not detected')
''')
    compose('stop', 'telegram-bot')
    key = tmp / 'test.agekey'
    keygen(key)
    archive = backup(project, tmp, key.with_suffix('.pub'))
    broken = tmp / 'truncated.age'
    broken.write_bytes(archive.read_bytes()[:-32])
    try:
        restore(broken, key)
    except sp.CalledProcessError as exc:
        require(exc.returncode == 1 and b'failed to decrypt and authenticate' in exc.stderr,
                'unexpected failure instead of corrupt ciphertext')
    else:
        raise RuntimeError('accepted truncated backup')
    restored = restore(archive, key)
    try:
        require(check_pair(postgres(restored)) == job, 'restore changed the job')
    finally:
        sp.run([*dev(restored), 'down', '-v'], check=True)
    compose('down')
    up()
    pg = ['docker', 'exec', '-i', sp.check_output([*dc, 'ps', '-q', 'postgres'], text=True).strip()]
    require(check_pair(pg) == job, 'restart lost or duplicated a job')
    for service, image in images.items():
        cid = sp.check_output([*dc, 'ps', '-q', service], text=True).strip()
        require(sp.check_output(['docker', 'inspect', '--format', '{{.Image}}', cid], text=True).strip() == image,
                'image changed during test')
    return images


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--images', type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    project = 'pgd-ci-' + secrets.token_hex(8)
    dc = ['docker', 'compose', '--env-file', '/dev/null', '-p', project,
          '-f', 'deploy/compose.yaml', '-f', 'deploy/compose.dev.yaml', '-f', 'deploy/compose.ci.yaml']
    os.chdir(ROOT)
    try:
        with tempfile.TemporaryDirectory() as temp:
            images = test(dc, project, Path(temp))
    finally:
        sp.run([*dc, 'down', '-v', *([] if args.images else ['--rmi', 'local'])], check=True)
    if args.images:
        args.images.write_text(json.dumps(images))
    print('OK: schema upgrade, polling, linked jobs, outage, encrypted restore, restart')
