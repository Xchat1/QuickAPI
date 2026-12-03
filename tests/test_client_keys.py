import json
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from quickapi.client_keys import ClientKeyError, ClientKeys


class ClientKeysTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.directory = Path(workspace.name) / "state # fixture"
        self.store = ClientKeys(self.directory)
        self.db = self.directory / "client-keys.sqlite3"

    def test_creation_returns_secret_once_and_authenticates_by_public_id(self):
        self.assertFalse(self.store.enabled())
        self.assertEqual(self.store.list(), [])
        self.assertEqual(self.store.authorize("invalid"), (False, None))
        result = self.store.create("  自动化测试  ")
        public = dict(result)
        secret = public.pop("secret")
        self.assertEqual(public["name"], "自动化测试")
        self.assertIsNone(public["revoked_at"])
        self.assertEqual(
            datetime.fromisoformat(public["created_at"].replace("Z", "+00:00"))
            .utcoffset()
            .total_seconds(),
            0,
        )
        self.assertTrue(secret.startswith(public["prefix"] + "_"))
        self.assertEqual(self.store.list(), [public])
        self.assertEqual(self.store.authorize(secret), (True, public["id"]))
        self.assertEqual(self.store.authenticate(secret), public["id"])
        for candidate in (public["id"], public["prefix"], secret[:-1], secret + "x", None, "无效"):
            self.assertEqual(self.store.authorize(candidate), (True, None))
        with sqlite3.connect(self.db) as connection:
            (digest,) = connection.execute("SELECT digest FROM client_keys").fetchone()
        connection.close()
        self.assertEqual(len(digest), 32)
        self.assertNotIn(digest.hex(), json.dumps(self.store.list()))
        for path in self.directory.iterdir():
            if path.is_file():
                self.assertNotIn(secret.encode("ascii"), path.read_bytes())
        if os.name != "nt":
            self.assertEqual(self.db.stat().st_mode & 0o077, 0)

    def test_revocations_persist_and_keep_auth_enabled(self):
        first, second = self.store.create("same name"), self.store.create("same name")
        other = ClientKeys(self.directory)
        revoked = self.store.revoke(first["id"])
        self.assertIsNotNone(revoked["revoked_at"])
        self.assertNotIn("secret", revoked)
        self.assertEqual(self.store.revoke(first["id"]), revoked)
        self.assertIsNone(other.authenticate(first["secret"]))
        self.assertEqual(other.authenticate(second["secret"]), second["id"])
        self.assertTrue(other.enabled())
        other.revoke(second["id"])
        restart = ClientKeys(self.directory)
        self.assertEqual(restart.authorize(None), (True, None))
        self.assertIsNone(restart.authenticate(second["secret"]))
        self.assertEqual({row["id"] for row in restart.list()}, {first["id"], second["id"]})

    def test_concurrent_writers_and_revocation(self):
        def create(index):
            return ClientKeys(self.directory).create(f"worker {index}")

        with ThreadPoolExecutor(max_workers=8) as executor:
            created = list(executor.map(create, range(24)))
            self.assertEqual(len({key["id"] for key in created}), 24)
            self.assertEqual(len({key["secret"] for key in created}), 24)
            twice = [created[0]["id"], created[0]["id"], *[key["id"] for key in created[1:]]]
            revoked = list(executor.map(self.store.revoke, twice))
        self.assertEqual(revoked[0], revoked[1])
        self.assertEqual(self.store.authorize(created[0]["secret"]), (True, None))
        self.assertTrue(all(row["revoked_at"] for row in self.store.list()))

    def test_validation_and_storage_fail_closed(self):
        for name in (None, "", " \t", "line\nbreak", "x" * 81):
            with self.assertRaises(ClientKeyError) as invalid:
                self.store.create(name)
            self.assertEqual(invalid.exception.status, 400)
        with self.assertRaises(ClientKeyError) as missing:
            self.store.revoke("missing")
        self.assertEqual(missing.exception.status, 404)
        self.assertFalse(self.store.enabled())
        self.store.create("user")
        self.db.unlink()
        with self.assertRaises(ClientKeyError) as unavailable:
            self.store.authorize(None)
        self.assertEqual(unavailable.exception.status, 503)
        self.assertFalse(self.db.exists())

    @unittest.skipIf(os.name == "nt", "symlink creation may require a special Windows privilege")
    def test_storage_rejects_symlinks(self):
        target = self.directory / "unrelated"
        target.write_text("keep")
        self.db.unlink()
        self.db.symlink_to(target)
        with self.assertRaises(ClientKeyError):
            ClientKeys(self.directory)
        with self.assertRaises(ClientKeyError):
            self.store.authorize(None)
        self.assertEqual(target.read_text(), "keep")
