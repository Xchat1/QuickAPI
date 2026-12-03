"""Issue and revoke named client credentials for the public API."""

import hashlib
import os
import secrets
import sqlite3
import stat
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


def supplied_api_key(headers):
    scheme, _, value = headers.get("Authorization", "").partition(" ")
    return value if scheme.lower() == "bearer" else headers.get("x-api-key", "")


class ClientKeyError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


_PUBLIC = "id, name, prefix, created_at, revoked_at"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _digest(value: str | None) -> bytes | None:
    if not isinstance(value, str) or not value.startswith("q2k_") or not value.isascii():
        return None
    # The entire secret contains 256 random bits in addition to the public
    # prefix. SQLite receives only its digest, including in rollback journals.
    return hashlib.sha256(value.encode("ascii")).digest()


class ClientKeys:
    """Each operation uses its own SQLite connection and is safe to call from a worker thread."""

    def __init__(self, state: Path):
        self._db = Path(state).expanduser().absolute() / "client-keys.sqlite3"
        # mode=rw on subsequent connections fails closed if a live database
        # disappears; sqlite3 must not quietly create a new empty key store.
        self._uri = self._db.as_uri() + "?mode=rw"
        try:
            self._db.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if self._db.is_symlink():
                raise OSError
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(self._db, flags, 0o600)
            try:
                mode = os.fstat(fd).st_mode
                if not stat.S_ISREG(mode):
                    raise OSError
                if os.name != "nt" and mode & 0o077:
                    os.fchmod(fd, stat.S_IMODE(mode) & 0o600)
            finally:
                os.close(fd)
        except OSError:
            raise ClientKeyError("无法打开客户端密钥存储", 503) from None

        with self._connection() as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS client_keys (
                    id TEXT PRIMARY KEY NOT NULL,
                    name TEXT NOT NULL,
                    prefix TEXT NOT NULL,
                    digest BLOB NOT NULL UNIQUE CHECK (length(digest) = 32),
                    created_at TEXT NOT NULL,
                    revoked_at TEXT
                )"""
            )

    @contextmanager
    def _connection(self):
        try:
            if self._db.is_symlink():
                raise OSError
            with closing(sqlite3.connect(self._uri, uri=True, isolation_level="IMMEDIATE")) as db:
                db.row_factory = sqlite3.Row
                with db:
                    yield db
        except (OSError, sqlite3.Error):
            raise ClientKeyError("客户端密钥存储暂时不可用", 503) from None

    def list(self) -> list[dict]:
        with self._connection() as db:
            rows = db.execute(
                f"SELECT {_PUBLIC} FROM client_keys ORDER BY created_at DESC, rowid DESC"
            )
            return [dict(row) for row in rows]

    def create(self, name: str) -> dict:
        if not isinstance(name, str):
            raise ClientKeyError("密钥名称必须为文本")
        name = name.strip()
        if not name or len(name) > 80 or not name.isprintable():
            raise ClientKeyError("密钥名称须包含 1 至 80 个可打印字符")

        key_id = str(uuid4())
        prefix = "q2k_" + key_id[:8]
        secret = prefix + "_" + secrets.token_urlsafe(32)
        created_at = _now()
        with self._connection() as db:
            db.execute(
                "INSERT INTO client_keys (id, name, prefix, digest, created_at) VALUES (?, ?, ?, ?, ?)",
                (key_id, name, prefix, _digest(secret), created_at),
            )
        return {
            "id": key_id,
            "name": name,
            "prefix": prefix,
            "created_at": created_at,
            "revoked_at": None,
            "secret": secret,
        }

    def revoke(self, key_id: str) -> dict:
        with self._connection() as db:
            if not isinstance(key_id, str):
                raise ClientKeyError("客户端密钥不存在", 404)
            updated = db.execute(
                "UPDATE client_keys SET revoked_at = coalesce(revoked_at, ?) WHERE id = ?",
                (_now(), key_id),
            )
            if not updated.rowcount:
                raise ClientKeyError("客户端密钥不存在", 404)
            return dict(
                db.execute(f"SELECT {_PUBLIC} FROM client_keys WHERE id = ?", (key_id,)).fetchone()
            )

    def authorize(self, secret: str | None) -> tuple[bool, str | None]:
        """Read both the authentication policy and the matching active ID in one snapshot."""
        with self._connection() as db:
            row = db.execute(
                """SELECT EXISTS(SELECT 1 FROM client_keys),
                   (SELECT id FROM client_keys WHERE digest = ? AND revoked_at IS NULL)""",
                (_digest(secret),),
            ).fetchone()
            # Revoked records persist: revoking the final key keeps anonymous access disabled.
            return bool(row[0]), row[1]

    def authenticate(self, secret: str | None) -> str | None:
        return self.authorize(secret)[1]

    def enabled(self) -> bool:
        return self.authorize(None)[0]
