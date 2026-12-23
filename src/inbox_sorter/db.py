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
    kind       TEXT NOT NULL CHECK (kind IN ('sender', 'domain', 'subject', 'sender_subject')),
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

CREATE TABLE IF NOT EXISTS folder_delete (
    account TEXT NOT NULL,
    folder  TEXT NOT NULL,
    days    INTEGER NOT NULL,     -- mail older than this is deleted (moved to the trash)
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

CREATE TABLE IF NOT EXISTS snoozed (
    account    TEXT NOT NULL,
    message_id TEXT NOT NULL,
    folder     TEXT NOT NULL,
    due_at     TEXT NOT NULL,      -- ISO time (UTC) when it goes back to the inbox
    sender     TEXT NOT NULL DEFAULT '',
    subject    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (account, message_id)
);

CREATE TABLE IF NOT EXISTS digest_items (
    id      INTEGER PRIMARY KEY,
    account TEXT NOT NULL,
    ts      TEXT NOT NULL DEFAULT (datetime('now')),
    folder  TEXT NOT NULL,
    sender  TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT '',
    reason  TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS sent_tracking (
    account    TEXT NOT NULL,
    message_id TEXT NOT NULL,
    sent_at    TEXT NOT NULL,      -- ISO time (UTC)
    recipients TEXT NOT NULL DEFAULT '',
    subject    TEXT NOT NULL DEFAULT '',
    replied    INTEGER NOT NULL DEFAULT 0,
    in_folder  INTEGER NOT NULL DEFAULT 0,  -- 0 no, 1 copied to @SaneNoReplies, 2 removed again
    sent_uid   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (account, message_id)
);

CREATE TABLE IF NOT EXISTS reply_refs (
    account    TEXT NOT NULL,
    message_id TEXT NOT NULL,      -- an id that some incoming mail replied to
    PRIMARY KEY (account, message_id)
);

CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY,
    account     TEXT NOT NULL,
    kind        TEXT NOT NULL,
    payload     TEXT NOT NULL DEFAULT '{}',
    status      TEXT NOT NULL DEFAULT 'queued',
    result      TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS ai_samples (
    account    TEXT NOT NULL,
    message_id TEXT NOT NULL,
    folder     TEXT NOT NULL,
    tokens     TEXT NOT NULL,      -- space-separated features
    source     TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (account, message_id)
);

CREATE TABLE IF NOT EXISTS accounts (
    name       TEXT PRIMARY KEY,
    owner      TEXT NOT NULL,
    data       TEXT NOT NULL,      -- JSON with the account settings
    password   TEXT NOT NULL,      -- encrypted, see secretbox.py
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS users (
    username   TEXT PRIMARY KEY,   -- lower case
    password   TEXT NOT NULL,      -- scrypt hash
    is_admin   INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS assp_reports (
    account    TEXT NOT NULL,
    message_id TEXT NOT NULL,
    kind       TEXT NOT NULL,      -- spam or ham
    status     TEXT NOT NULL,      -- sent or failed
    attempts   INTEGER NOT NULL DEFAULT 0,
    detail     TEXT NOT NULL DEFAULT '',
    report_id  TEXT NOT NULL DEFAULT '',  -- Message-ID of the report we sent
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (account, message_id, kind)
);

CREATE TABLE IF NOT EXISTS deepclean (
    account TEXT NOT NULL,
    sender  TEXT NOT NULL,
    count   INTEGER NOT NULL,
    unread  INTEGER NOT NULL DEFAULT 0,
    latest  TEXT NOT NULL DEFAULT '',
    bulk    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (account, sender)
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

CREATE TABLE IF NOT EXISTS attachment_uploads (
    id         INTEGER PRIMARY KEY,
    account    TEXT NOT NULL,
    ts         TEXT NOT NULL DEFAULT (datetime('now')),
    message_id TEXT NOT NULL DEFAULT '',
    sender     TEXT NOT NULL DEFAULT '',
    subject    TEXT NOT NULL DEFAULT '',
    filename   TEXT NOT NULL,
    size       INTEGER NOT NULL DEFAULT 0,
    provider   TEXT NOT NULL,
    path       TEXT NOT NULL DEFAULT '',
    link       TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS log_lines (
    id      INTEGER PRIMARY KEY,
    account TEXT NOT NULL DEFAULT '',   -- '' for lines not about one account
    ts      TEXT NOT NULL,
    level   TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS log_lines_account ON log_lines (account, id);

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
CC_SORTED = "cc"            # you were only on CC
AUTO_REPLY = "autoreply"   # an out-of-office or other automatic reply
SNOOZE_RETURNED = "snoozed"  # came back from a snooze folder
AUTO_SORTED = "auto"       # an unknown sender filed by the strictness setting
AI_SORTED = "ai"           # filed by the local model
AI_GUESS = "ai_guess"      # what the model would have done (suggest mode)
ASSP_SPAM = "assp_spam"    # reported to ASSP as spam
ASSP_HAM = "assp_ham"      # reported to ASSP as not spam
ASSP_REPLY = "assp_reply"  # a reply from ASSP to a report
ASSP_FAILED = "assp_failed"
ARCHIVED = "archived"      # expired out of an @-folder into the archive folder
ATTACHMENT = "attachment"          # a large attachment saved to the cloud
ATTACHMENT_FAILED = "attachment_failed"
DELETED = "deleted"        # older than its folder's delete-after days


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
            try:  # added later: the subject of the message an event is about
                self._conn.execute("ALTER TABLE events ADD COLUMN subject TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError:
                pass
            self._migrate_rules_kinds()

    def _migrate_rules_kinds(self) -> None:
        """Older databases allowed fewer rule kinds; widen the CHECK constraint."""
        row = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='rules'"
        ).fetchone()
        if row and "'sender_subject'" not in row[0]:
            self._conn.executescript("""
                ALTER TABLE rules RENAME TO rules_old;
                CREATE TABLE rules (
                    account    TEXT NOT NULL,
                    kind       TEXT NOT NULL CHECK (kind IN ('sender', 'domain', 'subject', 'sender_subject')),
                    value      TEXT NOT NULL,
                    folder     TEXT NOT NULL,
                    source     TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                    PRIMARY KEY (account, kind, value)
                );
                INSERT INTO rules SELECT * FROM rules_old;
                DROP TABLE rules_old;
            """)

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

    def folder_delete(self, account: str) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT folder, days FROM folder_delete WHERE account=?", (account,)
            ).fetchall()
        return {r["folder"]: r["days"] for r in rows}

    def set_folder_delete(self, account: str, folder: str, days: int | None) -> None:
        with self._lock, self._conn:
            if days is None:
                self._conn.execute(
                    "DELETE FROM folder_delete WHERE account=? AND folder=?", (account, folder)
                )
            else:
                self._conn.execute(
                    """INSERT INTO folder_delete (account, folder, days) VALUES (?, ?, ?)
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

    def log_event(
        self, account: str, action: str, sender: str = "", folder: str = "", detail: str = "", subject: str = ""
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO events (account, action, sender, folder, detail, subject) VALUES (?, ?, ?, ?, ?, ?)",
                (account, action, sender, folder, detail, (subject or "")[:200]),
            )

    def recent_events(
        self, account: str, limit: int = 200, action: str = "", search: str = ""
    ) -> list[dict]:
        query, args = "SELECT * FROM events WHERE account=?", [account]
        if action:
            query += " AND action=?"
            args.append(action)
        if search:
            query += " AND (sender LIKE ? OR folder LIKE ? OR detail LIKE ? OR subject LIKE ?)"
            args += [f"%{search}%"] * 4
        query += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            rows = self._conn.execute(query, args).fetchall()
        return [dict(r) for r in rows]

    def event_actions(self, account: str) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT action FROM events WHERE account=? ORDER BY action", (account,)
            ).fetchall()
        return [r["action"] for r in rows]

    # --- attachments saved to the cloud ----------------------------------

    def record_attachment(self, account: str, message_id: str, sender: str, subject: str, filename: str,
                          size: int, provider: str, path: str, link: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO attachment_uploads
                   (account, message_id, sender, subject, filename, size, provider, path, link)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (account, message_id, sender, subject[:200], filename, size, provider, path, link),
            )

    def recent_attachments(self, account: str, limit: int = 100) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM attachment_uploads WHERE account=? ORDER BY id DESC LIMIT ?", (account, limit)
            ).fetchall()
        return [dict(r) for r in rows]

    # --- sorter log (what you'd see with docker logs) ----------------------

    def add_log_lines(self, rows: list[tuple[str, str, str, str]], keep: int = 5000) -> None:
        """rows: (account, ts, level, message). Keeps the newest `keep` lines per account."""
        if not rows:
            return
        with self._lock, self._conn:
            self._conn.executemany(
                "INSERT INTO log_lines (account, ts, level, message) VALUES (?, ?, ?, ?)", rows
            )
            for account in {r[0] for r in rows}:
                self._conn.execute(
                    """DELETE FROM log_lines WHERE account=? AND id <= (
                         SELECT id FROM log_lines WHERE account=? ORDER BY id DESC LIMIT 1 OFFSET ?)""",
                    (account, account, keep),
                )

    def log_lines(
        self, accounts: list[str], after: int = 0, limit: int = 500, min_level: str = "", search: str = ""
    ) -> list[dict]:
        """Newest lines for these accounts, returned oldest first."""
        if not accounts:
            return []
        marks = ",".join("?" * len(accounts))
        query, args = f"SELECT * FROM log_lines WHERE account IN ({marks}) AND id > ?", [*accounts, after]
        if min_level == "WARNING":
            query += " AND level IN ('WARNING', 'ERROR', 'CRITICAL')"
        elif min_level == "ERROR":
            query += " AND level IN ('ERROR', 'CRITICAL')"
        if search:
            query += " AND message LIKE ?"
            args.append(f"%{search}%")
        query += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            rows = self._conn.execute(query, args).fetchall()
        return [dict(r) for r in reversed(rows)]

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

    # --- subject rules ----------------------------------------------------

    def subject_rules(self, account: str) -> list[Rule]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM rules WHERE account=? AND kind='subject' ORDER BY length(value) DESC",
                (account,),
            ).fetchall()
        return [Rule(**dict(r)) for r in rows]

    def sender_subject_rules(self, account: str, sender: str) -> list[Rule]:
        """Subject rules that only apply to one sender (value "sender|pattern")."""
        prefix = sender.lower() + "|"
        with self._lock:
            rows = self._conn.execute(
                """SELECT * FROM rules WHERE account=? AND kind='sender_subject'
                   AND substr(value, 1, ?) = ? ORDER BY length(value) DESC""",
                (account, len(prefix), prefix),
            ).fetchall()
        return [Rule(**dict(r)) for r in rows]

    # --- snooze ------------------------------------------------------------

    def snooze(self, account: str, message_id: str, folder: str, due_at: str, sender: str, subject: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO snoozed (account, message_id, folder, due_at, sender, subject)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT (account, message_id) DO UPDATE SET
                     folder=excluded.folder, due_at=excluded.due_at""",
                (account, message_id, folder, due_at, sender, subject),
            )

    def due_snoozes(self, account: str, now_iso: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM snoozed WHERE account=? AND due_at <= ? ORDER BY due_at", (account, now_iso)
            ).fetchall()
        return [dict(r) for r in rows]

    def list_snoozed(self, account: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM snoozed WHERE account=? ORDER BY due_at", (account,)
            ).fetchall()
        return [dict(r) for r in rows]

    def unsnooze(self, account: str, message_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM snoozed WHERE account=? AND message_id=?", (account, message_id)
            )

    # --- digest ------------------------------------------------------------

    def add_digest_item(self, account: str, folder: str, sender: str, subject: str, reason: str = "") -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO digest_items (account, folder, sender, subject, reason) VALUES (?, ?, ?, ?, ?)",
                (account, folder, sender, subject, reason),
            )

    def take_digest_items(self, account: str) -> list[dict]:
        """Return and remove everything collected since the last digest."""
        with self._lock, self._conn:
            rows = self._conn.execute(
                "SELECT * FROM digest_items WHERE account=? ORDER BY folder, id", (account,)
            ).fetchall()
            self._conn.execute("DELETE FROM digest_items WHERE account=?", (account,))
        return [dict(r) for r in rows]

    # --- sent mail without replies -------------------------------------------

    def track_sent(
        self, account: str, message_id: str, sent_at: str, recipients: str, subject: str, sent_uid: int = 0
    ) -> None:
        with self._lock, self._conn:
            replied = self._conn.execute(
                "SELECT 1 FROM reply_refs WHERE account=? AND message_id=?", (account, message_id)
            ).fetchone()
            self._conn.execute(
                """INSERT OR IGNORE INTO sent_tracking
                   (account, message_id, sent_at, recipients, subject, replied, sent_uid)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (account, message_id, sent_at, recipients, subject, 1 if replied else 0, sent_uid),
            )

    def mark_replied(self, account: str, message_ids) -> None:
        rows = [(account, m) for m in message_ids if m]
        if not rows:
            return
        with self._lock, self._conn:
            self._conn.executemany(
                "INSERT OR IGNORE INTO reply_refs (account, message_id) VALUES (?, ?)", rows
            )
            self._conn.executemany(
                "UPDATE sent_tracking SET replied=1 WHERE account=? AND message_id=?", rows
            )

    def awaiting_reply(self, account: str, older_than: str, newer_than: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                """SELECT * FROM sent_tracking WHERE account=? AND replied=0
                   AND sent_at <= ? AND sent_at >= ? ORDER BY sent_at DESC""",
                (account, older_than, newer_than),
            ).fetchall()
        return [dict(r) for r in rows]

    def no_reply_folder_cleanup(self, account: str, newer_than: str) -> list[str]:
        """Copies in @SaneNoReplies that got a reply or grew too old."""
        with self._lock:
            rows = self._conn.execute(
                """SELECT message_id FROM sent_tracking WHERE account=? AND in_folder=1
                   AND (replied=1 OR sent_at < ?)""",
                (account, newer_than),
            ).fetchall()
        return [r["message_id"] for r in rows]

    def set_in_folder(self, account: str, message_ids, value: int) -> None:
        with self._lock, self._conn:
            self._conn.executemany(
                "UPDATE sent_tracking SET in_folder=? WHERE account=? AND message_id=?",
                [(value, account, m) for m in message_ids],
            )

    def prune_sent_tracking(self, account: str, older_than: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM sent_tracking WHERE account=? AND sent_at < ? AND in_folder != 1",
                (account, older_than),
            )

    # --- jobs queued by the web UI -----------------------------------------

    def queue_job(self, account: str, kind: str, payload: dict) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO jobs (account, kind, payload) VALUES (?, ?, ?)",
                (account, kind, json.dumps(payload)),
            )
            return cur.lastrowid

    def pending_jobs(self, account: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs WHERE account=? AND status='queued' ORDER BY id", (account,)
            ).fetchall()
        return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]

    def finish_job(self, job_id: int, status: str, result: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE jobs SET status=?, result=?, finished_at=datetime('now') WHERE id=?",
                (status, result, job_id),
            )

    def recent_jobs(self, account: str, limit: int = 10) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs WHERE account=? ORDER BY id DESC LIMIT ?", (account, limit)
            ).fetchall()
        return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]

    # --- deep clean ----------------------------------------------------------

    def set_deepclean(self, account: str, rows: list[dict]) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM deepclean WHERE account=?", (account,))
            self._conn.executemany(
                """INSERT INTO deepclean (account, sender, count, unread, latest, bulk)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [(account, r["sender"], r["count"], r["unread"], r["latest"], r["bulk"]) for r in rows],
            )

    def deepclean(self, account: str, limit: int = 200) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM deepclean WHERE account=? ORDER BY count DESC LIMIT ?", (account, limit)
            ).fetchall()
        return [dict(r) for r in rows]

    def remove_deepclean_sender(self, account: str, sender: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM deepclean WHERE account=? AND sender=?", (account, sender))

    # --- local AI model ------------------------------------------------------

    def add_ai_sample(self, account: str, message_id: str, folder: str, tokens: list[str], source: str,
                      keep: int = 400) -> None:
        if not message_id or not tokens:
            return
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO ai_samples (account, message_id, folder, tokens, source) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT (account, message_id) DO UPDATE SET folder=excluded.folder,
                   tokens=excluded.tokens, source=excluded.source, created_at=datetime('now')""",
                (account, message_id, folder, " ".join(tokens), source),
            )
            # Keep the newest examples per folder, so the model follows your habits as they change.
            self._conn.execute(
                """DELETE FROM ai_samples WHERE account=? AND folder=? AND message_id NOT IN (
                       SELECT message_id FROM ai_samples WHERE account=? AND folder=?
                       ORDER BY created_at DESC, rowid DESC LIMIT ?)""",
                (account, folder, account, folder, keep),
            )

    def relabel_ai_sample(self, account: str, message_id: str, folder: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE ai_samples SET folder=?, source='corrected' WHERE account=? AND message_id=?",
                (folder, account, message_id),
            )
            return cur.rowcount > 0

    def ai_samples(self, account: str) -> list[tuple[str, list[str]]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT folder, tokens FROM ai_samples WHERE account=?", (account,)
            ).fetchall()
        return [(r["folder"], r["tokens"].split()) for r in rows]

    def ai_sample_counts(self, account: str) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT folder, COUNT(*) AS n FROM ai_samples WHERE account=? GROUP BY folder ORDER BY n DESC",
                (account,),
            ).fetchall()
        return {r["folder"]: r["n"] for r in rows}

    def delete_ai_samples(self, account: str, folder: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM ai_samples WHERE account=? AND folder=?", (account, folder))

    def clear_ai_samples(self, account: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM ai_samples WHERE account=?", (account,))
            self._conn.execute("DELETE FROM settings WHERE account=? AND key LIKE 'ai_seeded:%'", (account,))

    # --- accounts added in the web UI ----------------------------------------

    def save_account(self, name: str, owner: str, data: dict, password: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO accounts (name, owner, data, password) VALUES (?, ?, ?, ?)
                   ON CONFLICT (name) DO UPDATE SET owner=excluded.owner, data=excluded.data,
                   password=excluded.password, updated_at=datetime('now')""",
                (name, owner, json.dumps(data), password),
            )

    def stored_accounts(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM accounts ORDER BY created_at, name").fetchall()
        return [{**dict(r), "data": json.loads(r["data"])} for r in rows]

    def delete_account(self, name: str) -> None:
        """Remove an account and everything learned for it."""
        with self._lock, self._conn:
            tables = [r[0] for r in self._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            for table in tables:
                cols = [c[1] for c in self._conn.execute(f"PRAGMA table_info({table})")]
                if table == "accounts":
                    self._conn.execute("DELETE FROM accounts WHERE name=?", (name,))
                elif "account" in cols:
                    self._conn.execute(f"DELETE FROM {table} WHERE account=?", (name,))

    # --- users ---------------------------------------------------------------

    def save_user(self, username: str, password_hash: str, is_admin: bool = False) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO users (username, password, is_admin) VALUES (?, ?, ?)
                   ON CONFLICT (username) DO UPDATE SET password=excluded.password, is_admin=excluded.is_admin""",
                (username.lower(), password_hash, int(is_admin)),
            )

    def get_user(self, username: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM users WHERE username=?", (username.lower(),)).fetchone()
        return dict(row) if row else None

    def list_users(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM users ORDER BY username").fetchall()
        return [dict(r) for r in rows]

    def delete_user(self, username: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM users WHERE username=?", (username.lower(),))

    # --- ASSP reports ----------------------------------------------------------

    def assp_report(self, account: str, message_id: str, kind: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT *, strftime('%s', updated_at) AS ts FROM assp_reports WHERE account=? AND message_id=? AND kind=?",
                (account, message_id, kind),
            ).fetchone()
        return dict(row) if row else None

    def record_assp_report(self, account: str, message_id: str, kind: str, ok: bool, detail: str, report_id: str = "") -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO assp_reports (account, message_id, kind, status, attempts, detail, report_id)
                   VALUES (?, ?, ?, ?, 1, ?, ?)
                   ON CONFLICT (account, message_id, kind) DO UPDATE SET status=excluded.status,
                   attempts=attempts + 1, detail=excluded.detail,
                   report_id=CASE WHEN excluded.report_id != '' THEN excluded.report_id ELSE report_id END,
                   updated_at=datetime('now')""",
                (account, message_id, kind, "sent" if ok else "failed", detail, report_id),
            )

    def is_assp_report_id(self, account: str, ids) -> bool:
        ids = [i for i in ids if i]
        if not ids:
            return False
        with self._lock:
            row = self._conn.execute(
                f"SELECT 1 FROM assp_reports WHERE account=? AND report_id IN ({','.join('?' * len(ids))}) LIMIT 1",
                (account, *ids),
            ).fetchone()
        return row is not None
