"""Run from the root venv against two dedicated test databases."""
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time

import httpx
import psycopg
from psycopg.conninfo import conninfo_to_dict

ROOT = Path(__file__).resolve().parents[1]
BOT = ROOT / 'apps/telegram-bot'


def main():
    core = os.environ['PGUARD_TEST_DATABASE_URL']
    bot = os.environ['TG_TEST_DATABASE_URL']
    if (conninfo_to_dict(core).get('dbname'), conninfo_to_dict(bot).get('dbname')) != ('integration_test', 'bot_test'):
        raise ValueError('Expected dedicated integration_test and bot_test databases')
    with psycopg.connect(core, autocommit=True) as db, tempfile.TemporaryDirectory() as tmp:
        if db.execute("SELECT 1 FROM pg_tables WHERE schemaname NOT IN ('pg_catalog', 'information_schema')").fetchone():
            raise RuntimeError('integration_test must be empty')
        socket = str(Path(tmp) / 'api.sock')
        key = secrets.token_urlsafe(32)
        Path(tmp, 'tg-test.json').write_text('{"stop_words":["тестмаркер"],"level_zero":{"enabled":true}}')
        env = dict(PATH=os.environ['PATH'], PYTHONPATH='src', PYTHON_DOTENV_DISABLED='1', LLM_PROVIDER='mock')
        api = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'main:app', '--uds', socket, '--no-access-log'],
                               cwd=ROOT, env=dict(env, DATABASE_URL=core, PGUARD_API_KEY=key, PGUARD_PROFILES_DIR=tmp))
        try:
            with httpx.Client(transport=httpx.HTTPTransport(uds=socket, trust_env=False), timeout=2) as client:
                for _ in range(150):
                    if api.poll() is not None:
                        raise RuntimeError('Test API exited during startup')
                    try:
                        if client.get('http://localhost/ready').status_code == 200:
                            break
                    except httpx.ConnectError:
                        pass
                    time.sleep(0.2)
                else:
                    raise RuntimeError('Test API not ready')
            subprocess.run([BOT / '.venv/bin/python', '-m', 'unittest', '-v',
                            'test_pipeline.TestPipeline.test_six_updates', 'http_integration.TestHTTP'],
                           cwd=BOT, check=True, timeout=90, env=dict(env, CI='true', PYTHONPATH='src:tests',
                               TG_TEST_DATABASE_URL=bot, TG_TEST_GUARD_SOCKET=socket, TG_TEST_GUARD_KEY=key))
            rows = db.execute('''SELECT m.message_id, f.version, f.decision, f.action_status, f.reason, f.source
                                 FROM pg_feedback f JOIN pg_jobs j ON j.id=f.job_id
                                 JOIN pg_message_versions m ON m.id=j.message_version_id''').fetchall()
            if rows != [('-1000000000002:183', 1, 'delete', 'succeeded', 'spam', 'moderator')]:
                raise AssertionError('Expected exactly one feedback record for the deleted comment')
        finally:
            api.terminate()
            try:
                api.wait(timeout=10)
            except subprocess.TimeoutExpired:
                api.kill()
                api.wait()
                raise


if __name__ == '__main__':
    main()
