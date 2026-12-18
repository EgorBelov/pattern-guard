import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pguard_tg.config import APP_DIR, ConfigError, load_config

EXAMPLE = (APP_DIR / "config.example.toml").read_text(encoding="utf-8")
ENV = {
    "TG_BOT_TOKEN": "synthetic-token",
    "PGUARD_API_KEY": "synthetic-key",
    "TG_DATABASE_URL": "postgresql://test:synthetic-password@localhost/bot",
}


class TestConfig(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "bot"
        self.root.mkdir()
        self.toml = self.root / "config.toml"
        self.toml.write_text(EXAMPLE)
        self.enterContext(patch.dict(os.environ, ENV, clear=True))

    def test_example_and_defaults(self):
        self.toml.write_text(EXAMPLE.replace("deletion_enabled = false", ""))
        config = load_config(self.root)
        self.assertFalse(config.settings.behavior.deletion_enabled)
        self.assertEqual(config.bot_token.get_secret_value(), ENV["TG_BOT_TOKEN"])
        self.assertNotIn("synthetic-", repr(config))

    def test_independent_editor_key(self):
        self.assertIsNone(load_config(self.root).rules_key)
        os.environ['PGUARD_API_KEY'] = 'a' * 40
        for key in ('short', 'a' * 40):
            os.environ['PGUARD_RULES_KEY'] = key
            with self.assertRaisesRegex(ConfigError, 'invalid_rules_key'):
                load_config(self.root)
        os.environ['PGUARD_RULES_KEY'] = 'b' * 40
        self.assertNotIn('b' * 40, repr(load_config(self.root)))

    def test_missing_config(self):
        self.toml.unlink()
        with self.assertRaisesRegex(ConfigError, "missing_config"):
            load_config(self.root)

    def test_legacy_config(self):
        legacy = EXAMPLE.replace('owner_id = 111111111', 'channel_id = -1000000000001\ndiscussion_chat_id = -1000000000002\nmoderators = [111111111, 222222222]\nreviewers = [444444444]\n\n')
        self.toml.write_text(legacy)
        self.assertEqual(load_config(self.root).settings.telegram.owner_id, 111111111)
        for old, new in [("-1000000000001", "1"), ("-1000000000002", "-1000000000001"),
                         ("[111111111, 222222222]", "[]"), ("444444444", "111111111"), ("444444444", "true")]:
            with self.subTest(new=new), self.assertRaises(ConfigError):
                self.toml.write_text(legacy.replace(old, new))
                load_config(self.root)

    def test_invalid_settings(self):
        for old, new in [
            ("[service]", "unknown = 1\n[service]"),
            ("[telegram]", "[telegram]\nunknown = 1"),
            ("333333333", "0"),
            ("owner_id = 111111111", ""),
            ("111111111", "true"),
            ("administrators = []", "channel_id = -1"),
            ("false", '"false"'),
            ("moderator_confirm", "auto"),
            ("retention_days = 7", "retention_days = 0"),
            ("stall_minutes = 10", "stall_minutes = -1"),
            ("0.05", "-0.1"),
            ("0.20", "1.1"),
            ("default", " "),
            ("[service]", "[broken"),
        ]:
            with self.subTest(new=new), self.assertRaisesRegex(ConfigError, "invalid_config"):
                self.toml.write_text(EXAMPLE.replace(old, new))
                load_config(self.root)

    def test_service_url_override(self):
        (self.root / '.env').write_text('PGUARD_API_URL=http://api:8000\n')
        self.assertEqual(load_config(self.root).settings.service.url.host, 'api')
        os.environ['PGUARD_API_URL'] = 'http://guard:8000'
        self.assertEqual(load_config(self.root).settings.service.url.host, 'guard')
        for url in ('', 'http://public.example', 'https://user:pass@guard.example'):
            with self.subTest(url=url), patch.dict(os.environ, PGUARD_API_URL=url), self.assertRaises(ConfigError):
                load_config(self.root)

    def test_service_url(self):
        for url in ["http://localhost", "http://[::1]", "http://api:8000",
                    "http://10.1.2.3", "https://guard.example"]:
            with self.subTest(url=url):
                self.toml.write_text(EXAMPLE.replace("http://127.0.0.1:8000", url))
                load_config(self.root)
        for url in ["http://guard.example", "http://8.8.8.8", "ftp://localhost",
                    "https://user:pass@guard.example", "https://guard.example?q=1",
                    "https://guard.example/#a"]:
            with self.subTest(url=url), self.assertRaises(ConfigError):
                self.toml.write_text(EXAMPLE.replace("http://127.0.0.1:8000", url))
                load_config(self.root)

    def test_missing_secrets_no_fallback(self):
        for name in ENV:
            with self.subTest(name=name), patch.dict(os.environ, DATABASE_URL="ignored"):
                del os.environ[name]
                with self.assertRaisesRegex(ConfigError, "missing_" + name.lower()):
                    load_config(self.root)

    def test_environment_overrides_local_file_even_if_empty(self):
        (self.root / ".env").write_text("TG_BOT_TOKEN=local\n")
        self.assertEqual(load_config(self.root).bot_token.get_secret_value(), ENV["TG_BOT_TOKEN"])
        os.environ["TG_BOT_TOKEN"] = ""
        with self.assertRaises(ConfigError):
            load_config(self.root)
        del os.environ["TG_BOT_TOKEN"]
        self.assertEqual(load_config(self.root).bot_token.get_secret_value(), "local")

    def test_cli_isolated_from_cwd_and_parent_env(self):
        shutil.copytree(APP_DIR / "src", self.root / "src", ignore=shutil.ignore_patterns("__pycache__"))
        (self.root.parent / ".env").write_text("TG_BOT_TOKEN=parent\n")
        del os.environ["TG_BOT_TOKEN"]

        def check(status, stdout, stderr):
            result = subprocess.run(
                [sys.executable, "-m", "pguard_tg", "check-config"],
                cwd=self.root.parent, env=dict(os.environ, PYTHONPATH=str(self.root / "src")),
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual((result.returncode, result.stdout, result.stderr), (status, stdout, stderr))

        check(1, "", "ERROR missing_tg_bot_token\n")
        (self.root / ".env").write_text("TG_BOT_TOKEN=synthetic-local\n")
        check(0, "OK\n", "")
        shutil.copy(APP_DIR / 'main.py', self.root)
        result = subprocess.run([sys.executable, str(self.root / 'main.py'), 'check-config'],
                                cwd=self.root.parent, capture_output=True, text=True, timeout=10)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, 'OK\n', ''))
        (self.root / ".env").write_text("TG_BOT_TOKEN='synthetic-incomplete\n")
        check(1, "", "ERROR invalid_env\n")
        self.toml.write_text(EXAMPLE + 'synthetic_secret = "synthetic-marker"\n')
        check(1, "", "ERROR invalid_config\n")
