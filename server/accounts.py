"""Very small account store: username + password, kept in SQLite with scrypt hashes.

No password rules on purpose (the organizer asked for a simple system); only empty values
and absurd lengths are refused. Passwords are never stored in plain text.

Organizer commands:
    python -m server.accounts add <username> [password]     # prompts if password omitted
    python -m server.accounts passwd <username> [password]
    python -m server.accounts delete <username>
    python -m server.accounts name <username> <顯示名稱>      # 改顯示名稱
    python -m server.accounts list
Database path: $MATCH_ACCOUNTS_DB or data/accounts.db
"""
from __future__ import annotations

import getpass
import hashlib
import hmac
import os
import secrets
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAX_USERNAME = 32
MAX_PASSWORD = 256
SCRYPT = dict(n=2 ** 14, r=8, p=1, dklen=32)


class AccountError(ValueError):
    pass


def default_path() -> Path:
    return Path(os.environ.get("MATCH_ACCOUNTS_DB", ROOT / "data" / "accounts.db"))


def _hash(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, **SCRYPT)


class AccountStore:
    def __init__(self, path: Path | None = None):
        self.path = Path(path or default_path())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS users (
                username TEXT PRIMARY KEY COLLATE NOCASE,
                salt BLOB NOT NULL, hash BLOB NOT NULL, created REAL NOT NULL)""")
            cols = {r[1] for r in db.execute("PRAGMA table_info(users)")}
            if "display" not in cols:
                db.execute("ALTER TABLE users ADD COLUMN display TEXT COLLATE NOCASE")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        self._dummy_salt = secrets.token_bytes(16)

    def _db(self):
        return sqlite3.connect(self.path, timeout=10)

    @staticmethod
    def check(username: str, password: str) -> tuple[str, str]:
        if not isinstance(username, str) or not isinstance(password, str):
            raise AccountError("帳號和密碼都要是文字")
        username = username.strip()
        if not username or len(username) > MAX_USERNAME:
            raise AccountError(f"帳號長度要在 1 到 {MAX_USERNAME} 個字之間")
        if any(ord(c) < 32 for c in username):
            raise AccountError("帳號不能有控制字元")
        if not password or len(password) > MAX_PASSWORD:
            raise AccountError("密碼不能是空的")
        return username, password

    def create(self, username: str, password: str) -> str:
        username, password = self.check(username, password)
        salt = secrets.token_bytes(16)
        if self._display_taken(username, None):
            raise AccountError("這個名稱已經有人用了")
        try:
            with self._db() as db:
                db.execute("INSERT INTO users (username, salt, hash, created) VALUES (?, ?, ?, ?)",
                           (username, salt, _hash(password, salt), time.time()))
        except sqlite3.IntegrityError:
            raise AccountError("這個帳號已經有人用了") from None
        return username

    @staticmethod
    def check_display(display: str) -> str:
        if not isinstance(display, str):
            raise AccountError("名稱要是文字")
        display = display.strip()
        if not display or len(display) > MAX_USERNAME:
            raise AccountError(f"名稱長度要在 1 到 {MAX_USERNAME} 個字之間")
        if any(ord(c) < 32 for c in display):
            raise AccountError("名稱不能有控制字元")
        return display

    def _display_taken(self, display: str, owner: str | None) -> bool:
        """A display name may not equal another account's username or display name."""
        with self._db() as db:
            rows = db.execute("SELECT username FROM users WHERE (username=? OR display=?)", (display, display)).fetchall()
        return any(owner is None or r[0].lower() != owner.lower() for r in rows)

    def set_display(self, username: str, display: str) -> str:
        display = self.check_display(display)
        if self._display_taken(display, username):
            raise AccountError("這個名稱已經有人用了")
        with self._db() as db:
            cur = db.execute("UPDATE users SET display=? WHERE username=?", (display, username.strip()))
        if cur.rowcount == 0:
            raise AccountError("沒有這個帳號")
        return display

    def display_name(self, username: str) -> str:
        with self._db() as db:
            row = db.execute("SELECT username, display FROM users WHERE username=?", (username.strip(),)).fetchone()
        if row is None:
            return username
        return row[1] or row[0]

    def set_password(self, username: str, password: str) -> None:
        username, password = self.check(username, password)
        salt = secrets.token_bytes(16)
        with self._db() as db:
            cur = db.execute("UPDATE users SET salt=?, hash=? WHERE username=?", (salt, _hash(password, salt), username))
        if cur.rowcount == 0:
            raise AccountError("沒有這個帳號")

    def delete(self, username: str) -> None:
        with self._db() as db:
            cur = db.execute("DELETE FROM users WHERE username=?", (username.strip(),))
        if cur.rowcount == 0:
            raise AccountError("沒有這個帳號")

    def verify(self, username, password) -> str | None:
        """Return the canonical username if the password matches, else None."""
        try:
            username, password = self.check(username, password)
        except AccountError:
            return None
        with self._db() as db:
            row = db.execute("SELECT username, salt, hash FROM users WHERE username=?", (username,)).fetchone()
        if row is None:
            _hash(password, self._dummy_salt)  # same cost either way, so timing does not reveal which usernames exist
            return None
        name, salt, stored = row
        return name if hmac.compare_digest(_hash(password, salt), stored) else None

    def exists(self, username: str) -> bool:
        with self._db() as db:
            return db.execute("SELECT 1 FROM users WHERE username=?", (username.strip(),)).fetchone() is not None

    def list(self) -> list[tuple[str, float]]:
        with self._db() as db:
            return db.execute("SELECT username, created FROM users ORDER BY created").fetchall()


class LoginLimiter:
    """At most `limit` failed logins per key in `window` seconds."""

    def __init__(self, limit: int = 10, window: float = 60.0):
        self.limit, self.window = limit, window
        self.fails: dict[str, list[float]] = {}

    def blocked(self, key: str) -> bool:
        now = time.monotonic()
        recent = [t for t in self.fails.get(key, []) if now - t < self.window]
        self.fails[key] = recent
        return len(recent) >= self.limit

    def failed(self, key: str) -> None:
        self.fails.setdefault(key, []).append(time.monotonic())


def main(argv: list[str]) -> int:
    if len(argv) < 1 or argv[0] not in ("add", "passwd", "delete", "list", "name"):
        print(__doc__)
        return 1
    store = AccountStore()
    cmd = argv[0]
    try:
        if cmd == "list":
            for name, created in store.list():
                shown = store.display_name(name)
                extra = f"\t（顯示為 {shown}）" if shown != name else ""
                print(f"{name}\t{time.strftime('%Y-%m-%d %H:%M', time.localtime(created))}{extra}")
            return 0
        if len(argv) < 2:
            print("需要帳號名稱")
            return 1
        name = argv[1]
        if cmd == "delete":
            store.delete(name)
            print(f"已刪除 {name}")
            return 0
        if cmd == "name":
            if len(argv) < 3:
                print("需要新的顯示名稱")
                return 1
            print(f"{name} 現在顯示為 {store.set_display(name, argv[2])}")
            return 0
        pw = argv[2] if len(argv) > 2 else getpass.getpass("密碼：")
        if cmd == "add":
            print(f"已建立 {store.create(name, pw)}")
        else:
            store.set_password(name, pw)
            print(f"已更新 {name} 的密碼")
        return 0
    except AccountError as e:
        print(f"錯誤：{e}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
