"""Native cache handoff, including an optional two-user test on Linux CI."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from weather_proxy import __main__ as cli
from weather_proxy.storage import SQLiteStorage


class CacheHandoffTests(unittest.TestCase):
    def setUp(self):
        data = tempfile.TemporaryDirectory()
        private = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        self.addCleanup(private.cleanup)
        self.cache = Path(data.name) / "weather-proxy.sqlite3"
        self.vault = Path(private.name) / "tokens.sqlite3"
        self.config = Path(private.name) / "weather-proxy.yaml"
        self.config.write_text(json.dumps({"locations": {}, "accounts": {
            "forecast": {"provider": "openweathermapv3", "apikey": "private-key"}}}))
        self.store = SQLiteStorage(self.cache)
        self.store.put("tokens/station", {"refresh_token": "latest"})
        self.store.put("weather/home", {"temperature": 10})
        env = mock.patch.dict(os.environ, WEATHER_PROXY_SHARED_CACHE=str(self.cache),
                              WEATHER_PROXY_STORAGE_PATH=str(self.cache),
                              WEATHER_PROXY_TOKEN_PATH=str(self.vault),
                              WEATHER_PROXY_ENV_FILE=str(self.config.with_suffix(".env")))
        env.start()
        self.addCleanup(env.stop)

    def prepare(self):
        with mock.patch.object(sys, "argv", ["weather-proxy", "prepare-web", "--config", str(self.config)]):
            self.assertEqual(cli.main(), 0)

    def test_share_only_after_token_transfer(self):
        paths = []

        def check(command, check):
            self.assertTrue(check)
            self.assertEqual(command[0], "/usr/bin/setfacl")
            self.assertIn("g::---,o::---", command[2])
            self.assertIn("u:weatherproxy-web:", command[2])
            self.assertFalse(self.store.scan("tokens/"))
            self.assertEqual(SQLiteStorage(self.vault).get("tokens/station")["value"]["refresh_token"], "latest")
            self.assertEqual(self.vault.stat().st_mode & 0o777, 0o600)
            paths.append(Path(command[-1]))

        with mock.patch.object(cli.subprocess, "run", side_effect=check):
            self.prepare()
        self.assertEqual(paths, [self.cache, self.cache.parent / "weather-web.json", self.cache.parent])
        self.assertNotIn("private-key", paths[1].read_text())

    def test_failed_migration_keeps_legacy_data_private(self):
        with mock.patch.object(SQLiteStorage, "migrate_tokens", side_effect=RuntimeError("busy")), \
                mock.patch.object(cli, "grant_web_access") as grant:
            with self.assertRaisesRegex(RuntimeError, "busy"):
                self.prepare()
            grant.assert_not_called()
        self.assertEqual(self.cache.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.cache.stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.store.get("tokens/station"))

    @unittest.skipUnless(os.environ.get("WEATHERPROXY_TEST_ACL") == "1", "Needs Linux CI with sudo and acl")
    def test_native_web_identity_can_use_sqlite_and_cannot_read_tokens(self):
        with mock.patch.object(cli, "WEB_USER", "nobody"):
            self.prepare()
            self.prepare()  # A second start must preserve grants and rotated tokens.
        # Both services use the same primary group for SQLite WAL sidecars.
        web = ["sudo", "-n", "/usr/bin/setpriv", "--reuid=nobody", f"--regid={os.getgid()}",
               "--clear-groups", "--no-new-privs", "/usr/bin/python3", "-I", "-c"]
        script = """
import os, sqlite3, sys
from pathlib import Path
cache, vault = map(Path, sys.argv[1:3])
assert not os.access(vault, os.R_OK)
assert not os.access(cache.parent, os.R_OK)
assert not os.access(cache.parent / 'weather-web.json', os.W_OK)
assert 'private-key' not in (cache.parent / 'weather-web.json').read_text()
db = sqlite3.connect(cache)
assert db.execute("SELECT COUNT(*) FROM documents WHERE key GLOB 'tokens/*'").fetchone()[0] == 0
db.execute("INSERT INTO inbox(digest, account, received, payload) VALUES(?, 'station', 1, '{}')", (sys.argv[3],))
db.commit()
db.close()
"""
        subprocess.run([*web, script, self.cache, self.vault, "web-first"], check=True, cwd="/")
        with self.store.connection() as db:
            db.execute("SELECT * FROM documents").fetchall()
            subprocess.run([*web, script, self.cache, self.vault, "worker-first"], check=True, cwd="/")
        self.assertEqual({row["digest"] for row in self.store.pending()}, {"web-first", "worker-first"})
