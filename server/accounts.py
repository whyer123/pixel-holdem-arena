"""Very small account store: username + password, kept in SQLite with scrypt hashes.

No password rules on purpose (the organizer asked for a simple system); only empty values
and absurd lengths are refused. Passwords are never stored in plain text.

Organizer commands:
    python -m server.accounts add <username> [password]     # prompts if password omitted
    python -m server.accounts passwd <username> [password]
    python -m server.accounts delete <username>
    python -m server.accounts name <username> <顯示名稱>      # 改顯示名稱
    python -m server.accounts admin <username> on|off         # 設定 / 取消管理員
    python -m server.accounts grant <username> <BB> [備註]     # 發籌碼（負數 = 扣）
    python -m server.accounts ledger                          # 發籌碼紀錄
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
            if "admin" not in cols:
                db.execute("ALTER TABLE users ADD COLUMN admin INTEGER NOT NULL DEFAULT 0")
            if "balance" not in cols:
                db.execute("ALTER TABLE users ADD COLUMN balance INTEGER NOT NULL DEFAULT 0")   # chips
            db.execute("""CREATE TABLE IF NOT EXISTS ledger (
                ts REAL NOT NULL, by_user TEXT, username TEXT NOT NULL, delta INTEGER NOT NULL,
                balance INTEGER NOT NULL, note TEXT)""")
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

    # ---------- admin & chips ----------
    def is_admin(self, username: str) -> bool:
        with self._db() as db:
            row = db.execute("SELECT admin FROM users WHERE username=?", (username.strip(),)).fetchone()
        return bool(row and row[0])

    def set_admin(self, username: str, on: bool) -> None:
        with self._db() as db:
            cur = db.execute("UPDATE users SET admin=? WHERE username=?", (1 if on else 0, username.strip()))
        if cur.rowcount == 0:
            raise AccountError("沒有這個帳號")

    def balance(self, username: str) -> int:
        with self._db() as db:
            row = db.execute("SELECT balance FROM users WHERE username=?", (username.strip(),)).fetchone()
        if row is None:
            raise AccountError("沒有這個帳號")
        return int(row[0])

    def add_chips(self, username: str, delta: int, by_user: str | None = None, note: str = "") -> int:
        """Change a balance by `delta` chips; grants are written to the ledger. Returns the new balance."""
        delta = int(delta)
        with self._db() as db:
            cur = db.execute("UPDATE users SET balance = balance + ? WHERE username=?", (delta, username.strip()))
            if cur.rowcount == 0:
                raise AccountError("沒有這個帳號")
            bal = db.execute("SELECT balance FROM users WHERE username=?", (username.strip(),)).fetchone()[0]
            if by_user is not None:
                db.execute("INSERT INTO ledger VALUES (?, ?, ?, ?, ?, ?)",
                           (time.time(), by_user, username.strip(), delta, bal, str(note)[:200]))
        return int(bal)

    def ledger(self, limit: int = 200) -> list[dict]:
        with self._db() as db:
            rows = db.execute("SELECT ts, by_user, username, delta, balance, note FROM ledger ORDER BY ts DESC LIMIT ?",
                              (limit,)).fetchall()
        return [dict(zip(("ts", "by", "username", "delta", "balance", "note"), r)) for r in rows]

    def users(self) -> list[dict]:
        with self._db() as db:
            rows = db.execute("SELECT username, display, admin, balance, created FROM users ORDER BY created").fetchall()
        return [{"username": u, "display_name": d or u, "admin": bool(a), "balance": int(b), "created": c}
                for u, d, a, b, c in rows]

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
    if len(argv) < 1 or argv[0] not in ("add", "passwd", "delete", "list", "name", "admin", "grant", "ledger"):
        print(__doc__)
        return 1
    store = AccountStore()
    cmd = argv[0]
    try:
        if cmd == "list":
            for u in store.users():
                extra = f"\t（顯示為 {u['display_name']}）" if u["display_name"] != u["username"] else ""
                adm = "\t管理員" if u["admin"] else ""
                print(f"{u['username']}\t{u['balance'] / 100:g}BB{adm}{extra}")
            return 0
        if cmd == "ledger":
            for e in store.ledger():
                print(f"{time.strftime('%m-%d %H:%M', time.localtime(e['ts']))}\t{e['by']} → {e['username']}\t"
                      f"{e['delta'] / 100:+g}BB\t餘額 {e['balance'] / 100:g}BB\t{e['note'] or ''}")
            return 0
        if len(argv) < 2:
            print("需要帳號名稱")
            return 1
        name = argv[1]
        if cmd == "delete":
            store.delete(name)
            print(f"已刪除 {name}")
            return 0
        if cmd == "admin":
            on = len(argv) < 3 or argv[2] not in ("off", "0", "no")
            store.set_admin(name, on)
            print(f"{name} {'是' if on else '不是'}管理員")
            return 0
        if cmd == "grant":
            if len(argv) < 3:
                print("需要 BB 數量")
                return 1
            bal = store.add_chips(name, round(float(argv[2]) * 100), by_user="(指令)", note=" ".join(argv[3:]))
            print(f"{name} 餘額 {bal / 100:g}BB")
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
