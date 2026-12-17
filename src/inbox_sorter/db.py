"""SQLite storage for learned rules, folder sync state and filed messages."""

from __future__ import annotations

import json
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

CREATE TABLE IF NOT EXISTS account_folders (
    account   TEXT PRIMARY KEY,
    folders   TEXT NOT NULL,      -- JSON list: inbox first, then the @-folders
    blackhole TEXT
);

CREATE TABLE IF NOT EXISTS folder_expiry (
    account TEXT NOT NULL,
    folder  TEXT NOT NULL,
    days    INTEGER NOT NULL,     -- mail older than this moves to the archive
    PRIMARY KEY (account, folder)
);

CREATE TABLE IF NOT EXISTS archive_exempt (
    account    TEXT NOT NULL,
    message_id TEXT NOT NULL,
    PRIMARY KEY (account, message_id)
);

CREATE TABLE IF NOT EXISTS contacts (
    account   TEXT NOT NULL,
    address   TEXT NOT NULL,       -- someone you have sent mail to
    last_seen TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (account, address)
);

CREATE TABLE IF NOT EXISTS settings (
    account TEXT NOT NULL,
    key     TEXT NOT NULL,
    value   TEXT NOT NULL,
    PRIMARY KEY (account, key)
);

CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY,
    account TEXT NOT NULL,
    ts      TEXT NOT NULL DEFAULT (datetime('now')),
    action  TEXT NOT NULL,
    sender  TEXT NOT NULL DEFAULT '',
    folder  TEXT NOT NULL DEFAULT '',
    detail  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS events_account_ts ON events (account, ts);

CREATE TABLE IF NOT EXISTS unsubscribes (
    id      INTEGER PRIMARY KEY,
    account TEXT NOT NULL,
    ts      TEXT NOT NULL DEFAULT (datetime('now')),
    sender  TEXT NOT NULL,
    method  TEXT NOT NULL,
    target  TEXT NOT NULL DEFAULT '',
    status  TEXT NOT NULL,
    detail  TEXT NOT NULL DEFAULT ''
);
"""

# Event actions
MOVED = "moved"            # filed out of the inbox by a rule
TRASHED = "trashed"        # sent to trash by a black-hole rule
LEARNED = "learned"        # rule learned from the user moving a message
MOVED_BACK = "moved_back"  # the user undid one of our moves
UNSUBSCRIBED = "unsubscribe"
AUTO_SORTED = "auto"       # an unknown sender filed by the strictness setting
ARCHIVED = "archived"      # expired out of an @-folder into the archive folder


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
            if str(path) != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA)
            try:  # added after the first release
                self._conn.execute("ALTER TABLE account_folders ADD COLUMN archive TEXT")
            except sqlite3.OperationalError:
                pass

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

    def list_rules(
        self, account: str | None = None, folder: str | None = None, search: str | None = None
    ) -> list[Rule]:
        where, args = [], []
        if account:
            where.append("account=?")
            args.append(account)
        if folder:
            where.append("folder=?")
            args.append(folder)
        if search:
            where.append("value LIKE ?")
            args.append(f"%{search.lower()}%")
        query = "SELECT * FROM rules"
        if where:
            query += " WHERE " + " AND ".join(where)
        query += " ORDER BY account, folder, kind, value"
        with self._lock:
            rows = self._conn.execute(query, args).fetchall()
        return [Rule(**dict(r)) for r in rows]

    def sender_rules_for_domain(self, account: str, domain: str) -> list[Rule]:
        with self._lock:
            rows = self._conn.execute(
                """SELECT * FROM rules WHERE account=? AND kind='sender'
                   AND substr(value, instr(value, '@') + 1) = ?""",
                (account, domain.lower()),
            ).fetchall()
        return [Rule(**dict(r)) for r in rows]

    def rule_counts(self, account: str) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT folder, COUNT(*) AS n FROM rules WHERE account=? GROUP BY folder ORDER BY n DESC",
                (account,),
            ).fetchall()
        return {r["folder"]: r["n"] for r in rows}

    # --- folders in use (written by the sorter, read by the web UI) ---------

    def set_account_folders(
        self, account: str, folders: list[str], blackhole: str | None, archive: str | None = None
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO account_folders (account, folders, blackhole, archive) VALUES (?, ?, ?, ?)
                   ON CONFLICT (account) DO UPDATE SET
                     folders=excluded.folders, blackhole=excluded.blackhole, archive=excluded.archive""",
                (account, json.dumps(folders), blackhole, archive),
            )

    def get_account_folders(self, account: str) -> tuple[list[str], str | None]:
        with self._lock:
            row = self._conn.execute(
                "SELECT folders, blackhole FROM account_folders WHERE account=?", (account,)
            ).fetchone()
        if not row:
            return [], None
        return json.loads(row["folders"]), row["blackhole"]

    def get_archive_folder(self, account: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT archive FROM account_folders WHERE account=?", (account,)
            ).fetchone()
        return row["archive"] if row else None

    # --- contacts and settings ------------------------------------------

    def add_contacts(self, account: str, addresses) -> int:
        rows = [(account, a.lower()) for a in addresses if a and "@" in a]
        with self._lock, self._conn:
            before = self._conn.total_changes
            self._conn.executemany(
                """INSERT INTO contacts (account, address) VALUES (?, ?)
                   ON CONFLICT (account, address) DO UPDATE SET last_seen=datetime('now')""",
                rows,
            )
            return self._conn.total_changes - before

    def is_contact(self, account: str, address: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM contacts WHERE account=? AND address=?", (account, address.lower())
            ).fetchone()
        return row is not None

    def contact_count(self, account: str) -> int:
        with self._lock:
            return self._conn.execute(
                "SELECT COUNT(*) FROM contacts WHERE account=?", (account,)
            ).fetchone()[0]

    def get_setting(self, account: str, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE account=? AND key=?", (account, key)
            ).fetchone()
        return row["value"] if row else None

    def set_setting(self, account: str, key: str, value: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO settings (account, key, value) VALUES (?, ?, ?)
                   ON CONFLICT (account, key) DO UPDATE SET value=excluded.value""",
                (account, key, value),
            )

    # --- expiry and archiving ---------------------------------------------

    def folder_expiry(self, account: str) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT folder, days FROM folder_expiry WHERE account=?", (account,)
            ).fetchall()
        return {r["folder"]: r["days"] for r in rows}

    def set_folder_expiry(self, account: str, folder: str, days: int | None) -> None:
        with self._lock, self._conn:
            if days is None:
                self._conn.execute(
                    "DELETE FROM folder_expiry WHERE account=? AND folder=?", (account, folder)
                )
            else:
                self._conn.execute(
                    """INSERT INTO folder_expiry (account, folder, days) VALUES (?, ?, ?)
                       ON CONFLICT (account, folder) DO UPDATE SET days=excluded.days""",
                    (account, folder, days),
                )

    def add_archive_exempt(self, account: str, message_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO archive_exempt (account, message_id) VALUES (?, ?)",
                (account, message_id),
            )

    def archive_exempt(self, account: str) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT message_id FROM archive_exempt WHERE account=?", (account,)
            ).fetchall()
        return {r["message_id"] for r in rows}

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

    # --- events and statistics ------------------------------------------

    def log_event(self, account: str, action: str, sender: str = "", folder: str = "", detail: str = "") -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO events (account, action, sender, folder, detail) VALUES (?, ?, ?, ?, ?)",
                (account, action, sender, folder, detail),
            )

    def recent_events(self, account: str, limit: int = 200) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE account=? ORDER BY id DESC LIMIT ?", (account, limit)
            ).fetchall()
        return [dict(r) for r in rows]

    def action_totals(self, account: str, days: int) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                """SELECT action, COUNT(*) AS n FROM events
                   WHERE account=? AND ts >= datetime('now', ?) GROUP BY action""",
                (account, f"-{days} days"),
            ).fetchall()
        return {r["action"]: r["n"] for r in rows}

    def daily_counts(self, account: str, days: int, actions: tuple[str, ...]) -> dict[str, int]:
        marks = ",".join("?" * len(actions))
        with self._lock:
            rows = self._conn.execute(
                f"""SELECT date(ts) AS day, COUNT(*) AS n FROM events
                    WHERE account=? AND action IN ({marks}) AND ts >= datetime('now', ?)
                    GROUP BY day""",
                (account, *actions, f"-{days} days"),
            ).fetchall()
        return {r["day"]: r["n"] for r in rows}

    def folder_counts(self, account: str, days: int, actions: tuple[str, ...]) -> list[tuple[str, int]]:
        marks = ",".join("?" * len(actions))
        with self._lock:
            rows = self._conn.execute(
                f"""SELECT folder, COUNT(*) AS n FROM events
                    WHERE account=? AND action IN ({marks}) AND ts >= datetime('now', ?)
                    GROUP BY folder ORDER BY n DESC""",
                (account, *actions, f"-{days} days"),
            ).fetchall()
        return [(r["folder"], r["n"]) for r in rows]

    def top_senders(self, account: str, days: int, actions: tuple[str, ...], limit: int = 15) -> list[dict]:
        marks = ",".join("?" * len(actions))
        with self._lock:
            rows = self._conn.execute(
                f"""SELECT sender, folder, COUNT(*) AS n FROM events
                    WHERE account=? AND action IN ({marks}) AND ts >= datetime('now', ?)
                    GROUP BY sender, folder ORDER BY n DESC LIMIT ?""",
                (account, *actions, f"-{days} days", limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def prune_events(self, days: int = 400) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM events WHERE ts < datetime('now', ?)", (f"-{days} days",))

    # --- unsubscribes ----------------------------------------------------

    def record_unsubscribe(
        self, account: str, sender: str, method: str, target: str, status: str, detail: str = ""
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO unsubscribes (account, sender, method, target, status, detail)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (account, sender, method, target, status, detail),
            )

    def has_unsubscribed(self, account: str, sender: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM unsubscribes WHERE account=? AND sender=? AND status='ok' LIMIT 1",
                (account, sender),
            ).fetchone()
        return row is not None

    def list_unsubscribes(self, account: str, limit: int = 500) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM unsubscribes WHERE account=? ORDER BY id DESC LIMIT ?", (account, limit)
            ).fetchall()
        return [dict(r) for r in rows]
