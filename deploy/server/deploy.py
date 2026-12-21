#!/usr/bin/env python3
"""Switch the production VPS to a verified release.

The SSH deployment key is restricted in /root/.ssh/authorized_keys:
    command="/opt/pattern-guard/deploy.py",restrict
It may only request the command "deploy" and send three PGD_* lines on stdin.
Local administration may run the script as root with --release-file.

The script preserves config files, pulls exact image digests before stopping
the applications, makes an encrypted paired database backup, applies migrations
through the normal container startup, and verifies readiness. If a new release
fails while both schemas are unchanged, the previous images are restored. After
a schema change the old images are not started, because code rollback does not
roll back data; the release file then follows the new schema and the operator
has to intervene.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path("/opt/pattern-guard")
RELEASE = ROOT / "release.env"
PREVIOUS = ROOT / "release.previous.env"
LOCK = ROOT / "deploy.lock"
HISTORY = ROOT / "deploy-history.log"
BACKUP_SCRIPT = ROOT / "deploy" / "backup.py"
BACKUP_PUBLIC = ROOT / "config" / "backup.pub"
AGE_DIR = ROOT / "deploy" / "age"
AGE_IMAGE = "pgd-age:1"
PROJECT = "pgd-prod"
MIN_FREE_BYTES = 2 * 1024 * 1024 * 1024
MAX_INPUT_BYTES = 4096
FIELDS = {
    "PGD_COMMIT": re.compile(r"[0-9a-f]{40}"),
    "PGD_API_IMAGE": re.compile(r"ghcr\.io/egorbelov/pattern-guard-api@sha256:[0-9a-f]{64}"),
    "PGD_BOT_IMAGE": re.compile(r"ghcr\.io/egorbelov/pattern-guard-bot@sha256:[0-9a-f]{64}"),
}
REQUIRED_FILES = (
    ROOT / "compose.yaml",
    ROOT / "compose.prod.yaml",
    ROOT / "config" / "postgres.env",
    ROOT / "config" / "api.env",
    ROOT / "config" / "telegram-bot.env",
    ROOT / "config" / "telegram-bot.toml",
    BACKUP_SCRIPT,
    BACKUP_PUBLIC,
    AGE_DIR / "Dockerfile",
)


class DeployError(Exception):
    pass


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def say(message: str) -> None:
    print(f"[deploy] {message}", flush=True)


def warn(message: str) -> None:
    print(f"[deploy] {message}", file=sys.stderr, flush=True)


def history(message: str) -> None:
    try:
        with HISTORY.open("a", encoding="utf-8") as handle:
            handle.write(f"{now()} {message}\n")
        os.chmod(HISTORY, 0o600)
    except OSError as exc:
        warn(f"cannot write deploy history: {exc}")


def run(cmd: list[str], *, check: bool = True, capture: bool = False, input_text: str | None = None):
    say("+ " + " ".join(cmd))
    try:
        result = subprocess.run(cmd, text=True, input=input_text, capture_output=capture)
    except OSError as exc:
        raise DeployError(f"cannot run {cmd[0]}: {exc}") from None
    if check and result.returncode != 0:
        if capture:
            if result.stdout:
                warn(result.stdout[-4000:])
            if result.stderr:
                warn(result.stderr[-4000:])
        raise DeployError(f"command failed ({result.returncode}): {' '.join(cmd[:3])}")
    return result


def compose(env_file: Path, *args: str, check: bool = True, capture: bool = False):
    return run(
        [
            "docker",
            "compose",
            "--env-file",
            str(env_file),
            "-f",
            str(ROOT / "compose.yaml"),
            "-f",
            str(ROOT / "compose.prod.yaml"),
            *args,
        ],
        check=check,
        capture=capture,
    )


def parse_release(text: str) -> dict[str, str]:
    if len(text.encode("utf-8")) > MAX_INPUT_BYTES:
        raise DeployError("release input is too large")
    lines = text.splitlines()
    if len(lines) != 3:
        raise DeployError("release input must contain exactly three PGD_* lines")
    parsed: dict[str, str] = {}
    for line in lines:
        key, separator, value = line.partition("=")
        if not separator or key not in FIELDS or key in parsed:
            raise DeployError("release input has an unexpected line")
        if not FIELDS[key].fullmatch(value):
            raise DeployError(f"invalid value for {key}")
        parsed[key] = value
    if set(parsed) != set(FIELDS):
        raise DeployError("release input is incomplete")
    return parsed


def release_text(data: dict[str, str]) -> str:
    return "".join(f"{key}={data[key]}\n" for key in ("PGD_COMMIT", "PGD_API_IMAGE", "PGD_BOT_IMAGE"))


def read_release(path: Path = RELEASE) -> dict[str, str]:
    try:
        return parse_release(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise DeployError(f"cannot read {path}: {exc}") from None


def write_atomic(path: Path, text: str, *, mode: int = 0o600) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def temp_release(data: dict[str, str]) -> Path:
    fd, name = tempfile.mkstemp(prefix=".release.", suffix=".env", dir=str(ROOT))
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(release_text(data))
    os.chmod(name, 0o600)
    return Path(name)


def read_request(argv: list[str]) -> dict[str, str]:
    if "SSH_ORIGINAL_COMMAND" in os.environ:
        if os.environ.get("SSH_ORIGINAL_COMMAND") != "deploy" or argv:
            raise DeployError("SSH entry point is limited to the deploy command")
        raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise DeployError("release input is too large")
        return parse_release(raw.decode("ascii"))
    if len(argv) == 2 and argv[0] == "--release-file":
        try:
            return read_release(Path(argv[1]))
        except OSError as exc:
            raise DeployError(f"cannot read release file: {exc}") from None
    raise DeployError("usage: deploy.py --release-file PATH (or the restricted SSH deploy command)")


def preflight(new_env: Path) -> None:
    for path in REQUIRED_FILES:
        if not path.is_file():
            raise DeployError(f"missing required file: {path}")
    if shutil.disk_usage(ROOT).free < MIN_FREE_BYTES:
        raise DeployError("not enough free disk space for a deployment backup")
    if run(["docker", "image", "inspect", AGE_IMAGE], check=False, capture=True).returncode != 0:
        say(f"building {AGE_IMAGE}")
        run(["docker", "build", "-t", AGE_IMAGE, str(AGE_DIR)])
    compose(new_env, "config", "-q", capture=True)
    if not compose(RELEASE, "ps", "-q", "postgres", capture=True).stdout.strip():
        raise DeployError("postgres container is not running")


def pull_images(data: dict[str, str]) -> None:
    for key in ("PGD_API_IMAGE", "PGD_BOT_IMAGE"):
        reference = data[key]
        run(["docker", "pull", reference])
        output = run(
            ["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", reference],
            capture=True,
        ).stdout
        try:
            digests = json.loads(output)
        except json.JSONDecodeError:
            raise DeployError(f"cannot inspect pulled image {reference}") from None
        if reference not in digests:
            raise DeployError(f"pulled image does not match {reference}")


def running_services() -> list[str]:
    output = run(
        [
            "docker",
            "ps",
            "--filter",
            f"label=com.docker.compose.project={PROJECT}",
            "--format",
            '{{.Label "com.docker.compose.service"}}',
        ],
        capture=True,
    ).stdout
    return [line for line in output.splitlines() if line]


def stop_apps() -> None:
    compose(RELEASE, "stop", "-t", "180", "telegram-bot", "api")
    running = set(running_services())
    if running - {"postgres"}:
        raise DeployError("application containers are still running: " + ", ".join(sorted(running - {"postgres"})))


def schema_versions(env_file: Path) -> dict[str, int]:
    def version(database: str, table: str) -> int:
        output = compose(
            env_file,
            "exec",
            "-T",
            "postgres",
            "psql",
            "-XAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "postgres",
            "-d",
            database,
            "-c",
            f"SELECT coalesce(max(version),0) FROM {table}",
            capture=True,
        ).stdout.strip()
        if not output.isdigit():
            raise DeployError(f"unexpected schema version for {database}")
        return int(output)

    return {
        "pattern_guard": version("pattern_guard", "pg_schema_migrations"),
        "tgbot": version("tgbot", "schema_migrations"),
    }


def create_backup() -> str:
    output = run(
        [sys.executable, str(BACKUP_SCRIPT), "backup", "--project", PROJECT, "--recipient", str(BACKUP_PUBLIC)],
        capture=True,
    ).stdout.strip()
    lines = [line for line in output.splitlines() if line.strip()]
    if not lines:
        raise DeployError("backup script did not report an archive")
    archive = Path(lines[-1].strip())
    if not archive.is_file():
        raise DeployError(f"backup archive is missing: {archive}")
    return str(archive)


def verify(env_file: Path) -> None:
    for service in ("postgres", "api", "telegram-bot"):
        container = compose(env_file, "ps", "-q", service, capture=True).stdout.strip()
        if not container:
            raise DeployError(f"{service} container is not running")
        state = run(
            [
                "docker",
                "inspect",
                "--format",
                "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}",
                container,
            ],
            capture=True,
        ).stdout.strip()
        if state != "healthy":
            raise DeployError(f"{service} is not healthy: {state}")
    compose(env_file, "exec", "-T", "api", "python", "-m", "api.readiness")
    compose(env_file, "exec", "-T", "telegram-bot", "python", "-m", "pguard_tg.app.readiness")


def activate(env_file: Path) -> None:
    compose(env_file, "up", "-d", "--wait", "--wait-timeout", "300")
    verify(env_file)


def failed_logs(env_file: Path) -> str:
    output = compose(env_file, "logs", "--no-color", "--tail=40", "api", "telegram-bot", check=False, capture=True)
    text = "\n".join(part for part in (output.stdout, output.stderr) if part)
    return text[-6000:]


def deploy(data: dict[str, str]) -> None:
    current = read_release()
    if data == current:
        say("release is already active; verifying the running stack")
        activate(RELEASE)
        history(f"verify commit={data['PGD_COMMIT']} result=ok")
        return

    new_env = temp_release(data)
    try:
        preflight(new_env)
        pull_images(data)
        before = schema_versions(RELEASE)
        say(f"schema before: {before}")
        try:
            stop_apps()
            backup = create_backup()
            say(f"backup: {backup}")
        except Exception as exc:
            warn(f"stage before the new release failed: {exc}")
            try:
                activate(RELEASE)
            except Exception as restore_exc:
                history(f"deploy commit={data['PGD_COMMIT']} failed=pre_release restore=failed: {exc}; {restore_exc}")
                raise DeployError(f"deployment stopped before the new release ({exc}); restoring previous release failed: {restore_exc}") from None
            history(f"deploy commit={data['PGD_COMMIT']} failed=pre_release restore=ok: {exc}")
            raise DeployError(f"deployment stopped before the new release ({exc}); previous release restored") from None

        try:
            activate(new_env)
            after = schema_versions(new_env)
        except Exception as exc:
            warn(f"new release failed: {exc}")
            logs = failed_logs(new_env)
            if logs:
                warn(logs)
            try:
                after = schema_versions(new_env)
            except Exception as schema_exc:
                warn(f"cannot read schema after the failed start: {schema_exc}")
                after = None
            if after == before:
                try:
                    activate(RELEASE)
                except Exception as rollback_exc:
                    history(f"deploy commit={data['PGD_COMMIT']} failed=start rollback=failed: {exc}; {rollback_exc}")
                    raise DeployError(
                        f"new release failed ({exc}); rollback to previous release failed: {rollback_exc}"
                    ) from None
                history(f"deploy commit={data['PGD_COMMIT']} failed=start rollback=ok: {exc}")
                raise DeployError(f"new release failed ({exc}); previous release restored") from None

            write_atomic(PREVIOUS, release_text(current))
            write_atomic(RELEASE, release_text(data))
            history(f"deploy commit={data['PGD_COMMIT']} failed=start rollback=skipped schema={before}->{after}: {exc}")
            raise DeployError(
                "new release failed after a possible schema change; automatic code rollback is skipped. "
                "The release file now follows the new images; restore data only from the backup if needed."
            ) from None

        write_atomic(PREVIOUS, release_text(current))
        write_atomic(RELEASE, release_text(data))
        history(
            f"deploy commit={data['PGD_COMMIT']} result=ok backup={backup} "
            f"schema={before}->{after}"
        )
        say(
            f"deployed commit={data['PGD_COMMIT']} backup={backup} "
            f"schema={before}->{after}"
        )
    finally:
        try:
            new_env.unlink()
        except OSError:
            pass


def publish_guide(commit: str, directory: Path = Path('/srv/pattern-guard-guide')) -> None:
    if not directory.is_dir():
        return
    result = compose(RELEASE, 'exec', '-T', 'api', 'cat', '/app/user-guide.html', capture=True)
    if result.stdout.count('__PGD_COMMIT__') != 1:
        raise DeployError('invalid guide in API image')
    write_atomic(directory / 'index.html', result.stdout.replace('__PGD_COMMIT__', commit), mode=0o644)
    say(f'published guide for {commit}')


def main(argv: list[str]) -> int:
    os.umask(0o077)
    try:
        data = read_request(argv)
        lock = LOCK.open("a", encoding="utf-8")
        try:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise DeployError("another deployment is already running") from None
            deploy(data)
            try:
                publish_guide(data["PGD_COMMIT"])
            except (DeployError, OSError) as exc:
                raise DeployError(f"release active, guide not updated: {exc}") from None
        finally:
            lock.close()
        return 0
    except DeployError as exc:
        warn(f"deployment failed: {exc}")
        return 1
    except Exception:
        warn("unexpected deployment error:")
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
