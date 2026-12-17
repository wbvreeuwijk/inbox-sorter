"""SQLite storage for learned rules, folder sync state and filed messages."""

from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS rules (
    account    TEXT NOT NULL,
    kind       TEXT NOT NULL CHECK (kind IN ('sender', 'domain')),
    value      TEXT NOT NULL,
    folder     TEXT NOT NULL,
    source     TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (account, kind, value)
);

CREATE TABLE IF NOT EXISTS folder_state (
    account     TEXT NOT NULL,
    folder      TEXT NOT NULL,
    uidvalidity INTEGER NOT NULL,
    last_uid    INTEGER NOT NULL,
    PRIMARY KEY (account, folder)
);

CREATE TABLE IF NOT EXISTS filed (
    account    TEXT NOT NULL,
    message_id TEXT NOT NULL,
    sender     TEXT NOT NULL,
    folder     TEXT NOT NULL,
    filed_at   TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (account, message_id)
);
"""


@dataclass(frozen=True)
class Rule:
    account: str
    kind: str
    value: str
    folder: str
    source: str
    updated_at: str = ""


class Store:
    def __init__(self, path: str | Path):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock, self._conn:
            self._conn.executescript(SCHEMA)

    def close(self) -> None:
        self._conn.close()

    # --- rules -----------------------------------------------------------

    def set_rule(self, account: str, kind: str, value: str, folder: str, source: str) -> bool:
        """Insert or update a rule. Returns True if anything changed."""
        value = value.lower()
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT folder FROM rules WHERE account=? AND kind=? AND value=?",
                (account, kind, value),
            ).fetchone()
            if row and row["folder"] == folder:
                return False
            self._conn.execute(
                """INSERT INTO rules (account, kind, value, folder, source)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT (account, kind, value) DO UPDATE SET
                     folder=excluded.folder, source=excluded.source,
                     updated_at=datetime('now')""",
                (account, kind, value, folder, source),
            )
            return True

    def delete_rule(self, account: str, kind: str, value: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM rules WHERE account=? AND kind=? AND value=?",
                (account, kind, value.lower()),
            )
            return cur.rowcount > 0

    def get_rule(self, account: str, kind: str, value: str) -> Rule | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM rules WHERE account=? AND kind=? AND value=?",
                (account, kind, value.lower()),
            ).fetchone()
        return Rule(**dict(row)) if row else None

    def list_rules(self, account: str | None = None) -> list[Rule]:
        query = "SELECT * FROM rules"
        args: tuple = ()
        if account:
            query += " WHERE account=?"
            args = (account,)
        query += " ORDER BY account, folder, kind, value"
        with self._lock:
            rows = self._conn.execute(query, args).fetchall()
        return [Rule(**dict(r)) for r in rows]

    # --- folder state ----------------------------------------------------

    def get_folder_state(self, account: str, folder: str) -> tuple[int, int] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT uidvalidity, last_uid FROM folder_state WHERE account=? AND folder=?",
                (account, folder),
            ).fetchone()
        return (row["uidvalidity"], row["last_uid"]) if row else None

    def set_folder_state(self, account: str, folder: str, uidvalidity: int, last_uid: int) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO folder_state (account, folder, uidvalidity, last_uid)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT (account, folder) DO UPDATE SET
                     uidvalidity=excluded.uidvalidity, last_uid=excluded.last_uid""",
                (account, folder, uidvalidity, last_uid),
            )

    # --- filed messages --------------------------------------------------

    def record_filed(self, account: str, message_id: str, sender: str, folder: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO filed (account, message_id, sender, folder)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT (account, message_id) DO UPDATE SET
                     sender=excluded.sender, folder=excluded.folder,
                     filed_at=datetime('now')""",
                (account, message_id, sender, folder),
            )

    def get_filed_folder(self, account: str, message_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT folder FROM filed WHERE account=? AND message_id=?",
                (account, message_id),
            ).fetchone()
        return row["folder"] if row else None

    def forget_filed(self, account: str, message_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM filed WHERE account=? AND message_id=?", (account, message_id)
            )

    def prune_filed(self, days: int = 90) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM filed WHERE filed_at < datetime('now', ?)", (f"-{days} days",)
            )
