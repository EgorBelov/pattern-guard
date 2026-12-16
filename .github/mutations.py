"""Run targeted fault injections against one application's isolated test environment."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


CASES = {
    'core': [
        ('llm/gateway.py', 'choice.get("finish_reason") != "stop" or ', '',
         'test_gigachat.CloudTests.test_filtered_completion_never_allows', 'filtered completion accepted'),
        ('storage/postgres.py', 'row["version"] != item.version or ', '',
         'test_queue.QueueTests.test_feedback_requires_matching_job_and_decision', 'accepted feedback for wrong version'),
    ],
    'bot': [
        ('pguard_tg/ui/decisions.py', "job.version != row['version'] or ", '',
         'test_delete.TestDelete.test_wrong_version_at_execution', 'deleted wrong version'),
        ('pguard_tg/ui/decisions.py', " or job.verdict.recommendation != 'review'", '',
         'test_delete.TestDelete.test_withdrawn_review_at_execution', 'deleted without review'),
    ],
}


def run(test, src, expected=None):
    env = dict(os.environ, PYTHONPATH=f'{src}:tests', PYTHON_DOTENV_DISABLED='1', LLM_PROVIDER='mock')
    result = subprocess.run([sys.executable, '-m', 'unittest', test], env=env, timeout=45,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    output = result.stdout
    if expected is None:
        ok = result.returncode == 0 and output.rstrip().endswith('OK')
    else:
        ok = (result.returncode == 1 and 'FAILED (failures=' in output and 'errors=' not in output
              and any(line.startswith('AssertionError:') and expected in line for line in output.splitlines()))
    if not ok:
        raise SystemExit(f'Unexpected result for {test} (mutation: {expected}):\n{output}')


def main(component):
    for file, before, after, test, expected in CASES[component]:
        run(test, 'src')
        with tempfile.TemporaryDirectory() as tmp:
            src = shutil.copytree('src', Path(tmp) / 'src', ignore=shutil.ignore_patterns('__pycache__'))
            if component == 'bot':
                shutil.copy('config.example.toml', tmp)
                shutil.copytree('migrations', Path(tmp) / 'migrations')
            target = src / file
            code = target.read_text()
            if code.count(before) != 1:
                raise SystemExit(f'Update mutation for {file}: expected one matching site')
            target.write_text(code.replace(before, after))
            run(test, src, expected)
            print(f'Detected: {expected} ({test})')


if __name__ == '__main__':
    main(sys.argv[1])
