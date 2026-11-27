"""SQLite persistence (stored under settings.data_dir — /data on HF Spaces).

Holds chat.z.ai accounts (email/password + captured JWT) and key/value settings
(admin password hash, session secret, options).  Stdlib only, thread-safe.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from typing import Any, Optional

from .config import settings

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None


def _connect() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        path = os.path.join(settings.data_dir, "glm2api.db")
        _conn = sqlite3.connect(path, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _init(_conn)
    return _conn


def _init(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS accounts (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            email      TEXT UNIQUE NOT NULL,
            password   TEXT NOT NULL,
            token      TEXT,
            user_id    TEXT,
            status     TEXT NOT NULL DEFAULT 'new',  -- new|active|dead|logging_in
            note       TEXT DEFAULT '',
            fail_count INTEGER DEFAULT 0,
            last_login REAL,
            last_used  REAL,
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT
        );
        CREATE TABLE IF NOT EXISTS prompt_injections (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            name         TEXT NOT NULL,
            content      TEXT NOT NULL,
            role         TEXT NOT NULL DEFAULT 'user',      -- system|user|assistant
            position     TEXT NOT NULL DEFAULT 'after_system',  -- start|after_system|before_last_user|end
            model_filter TEXT DEFAULT '',                    -- substring match on model id; '' = all
            enabled      INTEGER NOT NULL DEFAULT 1,
            created_at   REAL NOT NULL
        );
        """
    )
    for col, decl in [("paused", "INTEGER DEFAULT 0"),
                     ("consecutive_errors", "INTEGER DEFAULT 0"),
                     ("total_requests", "INTEGER DEFAULT 0"),
                     ("last_error", "TEXT DEFAULT ''")]:
        try:
            conn.execute(f"ALTER TABLE accounts ADD COLUMN {col} {decl}")
        except Exception:
            pass
    conn.commit()


# ---- settings k/v ---------------------------------------------------------
def get_setting(key: str, default: Optional[str] = None) -> Optional[str]:
    with _lock:
        cur = _connect().execute("SELECT value FROM settings WHERE key=?", (key,))
        row = cur.fetchone()
        return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    with _lock:
        c = _connect()
        c.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        c.commit()


# ---- accounts -------------------------------------------------------------
def add_account(email: str, password: str, note: str = "") -> dict[str, Any]:
    with _lock:
        c = _connect()
        c.execute(
            "INSERT INTO accounts(email,password,note,status,created_at) "
            "VALUES(?,?,?,'new',?) "
            "ON CONFLICT(email) DO UPDATE SET password=excluded.password, note=excluded.note",
            (email.strip(), password, note, time.time()),
        )
        c.commit()
        return get_account_by_email(email.strip())  # type: ignore


def add_token_account(email: str, token: str, user_id: str, note: str = "") -> dict[str, Any]:
    """Insert (or upsert) an account that ALREADY has a captured JWT — no browser
    login needed. Stored straight to 'active'. Used by the paste-a-token path."""
    email = (email or "").strip()
    with _lock:
        c = _connect()
        c.execute(
            "INSERT INTO accounts(email,password,token,user_id,note,status,last_login,fail_count,created_at) "
            "VALUES(?,?,?,?,?,'active',?,0,?) "
            "ON CONFLICT(email) DO UPDATE SET token=excluded.token, user_id=excluded.user_id, "
            "status='active', note=excluded.note, last_login=excluded.last_login, fail_count=0",
            (email, "", token, user_id, note, time.time(), time.time()),
        )
        c.commit()
        return get_account_by_email(email)  # type: ignore


def list_accounts() -> list[dict[str, Any]]:
    with _lock:
        cur = _connect().execute("SELECT * FROM accounts ORDER BY id")
        return [dict(r) for r in cur.fetchall()]


def get_account(account_id: int) -> Optional[dict[str, Any]]:
    with _lock:
        cur = _connect().execute("SELECT * FROM accounts WHERE id=?", (account_id,))
        row = cur.fetchone()
        return dict(row) if row else None


def get_account_by_email(email: str) -> Optional[dict[str, Any]]:
    with _lock:
        cur = _connect().execute("SELECT * FROM accounts WHERE email=?", (email,))
        row = cur.fetchone()
        return dict(row) if row else None


def update_account(account_id: int, **fields: Any) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    with _lock:
        c = _connect()
        c.execute(f"UPDATE accounts SET {cols} WHERE id=?", (*fields.values(), account_id))
        c.commit()


def delete_account(account_id: int) -> None:
    with _lock:
        c = _connect()
        c.execute("DELETE FROM accounts WHERE id=?", (account_id,))
        c.commit()


def active_accounts() -> list[dict[str, Any]]:
    with _lock:
        cur = _connect().execute(
            "SELECT * FROM accounts WHERE status='active' AND token IS NOT NULL "
            "AND COALESCE(paused, 0) = 0 "
            "ORDER BY COALESCE(last_used, 0) ASC"
        )
        return [dict(r) for r in cur.fetchall()]


def mark_used(account_id: int) -> None:
    update_account(account_id, last_used=time.time())


def pause_account(account_id: int) -> None:
    update_account(account_id, paused=1)


def pause_account_by_user_id(user_id: str, error: str = "") -> int | None:
    """Pause the account whose z.ai user_id matches. USER_BLOCKED carries the
    id upstream, so the pause needs no token round-trip. Returns the row id
    (or None when no account matches — e.g. a guest token's user)."""
    user_id = (user_id or "").strip()
    if not user_id:
        return None
    try:
        with _lock:
            c = _connect()
            row = c.execute(
                "SELECT id FROM accounts WHERE user_id=?", (user_id,)).fetchone()
            if not row:
                return None
            aid = int(row["id"])
            c.execute(
                "UPDATE accounts SET paused=1, status='dead', "
                "last_error=? WHERE id=?", (error[:500], aid))
            c.commit()
            return aid
    except Exception:
        return None


def resume_account(account_id: int) -> None:
    update_account(account_id, paused=0, consecutive_errors=0)


def report_account_error(account_id: int, error: str = "") -> None:
    acct = get_account(account_id)
    if not acct:
        return
    ce = (acct.get("consecutive_errors") or 0) + 1
    fc = (acct.get("fail_count") or 0) + 1
    try:
        update_account(account_id, consecutive_errors=ce, fail_count=fc, last_error=error[:500])
    except Exception:
        pass


def reset_account_errors(account_id: int) -> None:
    try:
        update_account(account_id, consecutive_errors=0, last_error="")
    except Exception:
        pass


def account_served(account_id: int) -> None:
    """One successful request through this account: lifetime counter +1 and
    the error streak clears — a single atomic UPDATE."""
    try:
        with _lock:
            c = _connect()
            c.execute("UPDATE accounts SET total_requests=COALESCE(total_requests,0)+1, "
                      "consecutive_errors=0, last_error='' WHERE id=?", (account_id,))
            c.commit()
    except Exception:
        pass


# ---- prompt injections ------------------------------------------------------
INJECTION_ROLES = ("system", "user", "assistant")
INJECTION_POSITIONS = ("start", "after_system", "before_last_user", "end")


def list_injections() -> list[dict[str, Any]]:
    with _lock:
        cur = _connect().execute(
            "SELECT * FROM prompt_injections ORDER BY position, id")
        return [dict(r) for r in cur.fetchall()]


def add_injection(name: str, content: str, role: str = "user",
                  position: str = "after_system", model_filter: str = "") -> dict[str, Any]:
    role = role if role in INJECTION_ROLES else "user"
    position = position if position in INJECTION_POSITIONS else "after_system"
    with _lock:
        c = _connect()
        c.execute(
            "INSERT INTO prompt_injections(name,content,role,position,model_filter,enabled,created_at) "
            "VALUES(?,?,?,?,?,1,?)",
            (name.strip() or "unnamed", content, role, position,
             (model_filter or "").strip(), time.time()),
        )
        c.commit()
        row = c.execute(
            "SELECT * FROM prompt_injections WHERE id=last_insert_rowid()").fetchone()
        return dict(row)


def update_injection(injection_id: int, **fields: Any) -> None:
    if not fields:
        return
    if "role" in fields and fields["role"] not in INJECTION_ROLES:
        fields.pop("role")
    if "position" in fields and fields["position"] not in INJECTION_POSITIONS:
        fields.pop("position")
    cols = ", ".join(f"{k}=?" for k in fields)
    with _lock:
        c = _connect()
        c.execute(f"UPDATE prompt_injections SET {cols} WHERE id=?",
                  (*fields.values(), injection_id))
        c.commit()


def delete_injection(injection_id: int) -> None:
    with _lock:
        c = _connect()
        c.execute("DELETE FROM prompt_injections WHERE id=?", (injection_id,))
        c.commit()
