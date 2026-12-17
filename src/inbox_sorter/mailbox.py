"""A small mailbox interface and its IMAP implementation."""

from __future__ import annotations

import datetime as dt
import logging
import ssl as ssl_lib
from dataclasses import dataclass
from email.header import decode_header, make_header
from email.parser import BytesHeaderParser
from typing import Protocol

from imapclient import IMAPClient
from imapclient.exceptions import IMAPClientError

from .config import AccountConfig

log = logging.getLogger(__name__)

FETCH_BATCH = 200
UNSUB_FIELDS = b"BODY.PEEK[HEADER.FIELDS (LIST-UNSUBSCRIBE LIST-UNSUBSCRIBE-POST)]"


@dataclass(frozen=True)
class Message:
    uid: int
    sender: str  # lower-cased address, "" if unknown
    message_id: str  # "" if the message has none
    subject: str = ""
    list_unsubscribe: str = ""
    list_unsubscribe_post: str = ""
    date: dt.datetime | None = None  # when the server received it (INTERNALDATE)


def leaf_name(name: str, delimiter: str) -> str:
    """'INBOX.@SaneLater' with '.' -> '@SaneLater'."""
    return name.rsplit(delimiter, 1)[-1] if delimiter else name


def is_at_folder(name: str, delimiter: str) -> bool:
    return leaf_name(name, delimiter).startswith("@")


ARCHIVE_PREFIX = "@SaneArchive"


def is_archive_folder(name: str, delimiter: str) -> bool:
    return leaf_name(name, delimiter).lower().startswith(ARCHIVE_PREFIX.lower())


class Reconnect(Exception):
    """The connection is in an unknown state; reconnect without backing off."""


class Mailbox(Protocol):
    def folder_status(self, folder: str) -> tuple[int, int]:
        """Return (uidvalidity, uidnext) for a folder."""

    def fetch_after(self, folder: str, after_uid: int, limit: int | None = None) -> list[Message]:
        """Return messages with UID > after_uid, oldest first.

        With a limit, return only the newest `limit` of them.
        """

    def fetch_before(self, folder: str, before: dt.date) -> list[Message]:
        """Return messages the server received before the given date, oldest first."""

    def move(self, folder: str, uids: list[int], dest: str) -> None:
        """Move messages from one folder to another."""

    def list_folders(self) -> list[tuple[str, str]]:
        """Return (name, hierarchy delimiter) for every selectable folder."""

    def wait_for_changes(self, folder: str, timeout: int) -> None:
        """Block until the folder changes or the timeout passes."""

    def close(self) -> None: ...


def _decode(value: bytes | None) -> str:
    if not value:
        return ""
    text = value.decode("utf-8", errors="replace")
    try:
        return str(make_header(decode_header(text)))
    except Exception:
        return text


def _sender(envelope) -> str:
    addrs = envelope.from_ or envelope.sender or ()
    for addr in addrs:
        if addr.mailbox and addr.host:
            return f"{_decode(addr.mailbox)}@{_decode(addr.host)}".lower()
    return ""


def _unsub_headers(item: dict) -> tuple[str, str]:
    raw = next((v for k, v in item.items() if k.startswith(b"BODY[")), None)
    if not raw:
        return "", ""
    headers = BytesHeaderParser().parsebytes(raw)

    def get(name: str) -> str:
        value = headers.get(name, "")
        return " ".join(str(value).split())

    return get("List-Unsubscribe"), get("List-Unsubscribe-Post")


class ImapMailbox:
    def __init__(self, account: AccountConfig, timeout: int = 60):
        self.account = account
        context = ssl_lib.create_default_context()
        self.client = IMAPClient(
            account.host,
            port=account.port,
            ssl=account.ssl,
            ssl_context=context if account.ssl else None,
            timeout=timeout,
        )
        if account.starttls and not account.ssl:
            self.client.starttls(context)
        self.client.login(account.username, account.password)
        self._has_move = b"MOVE" in self.client.capabilities()
        self._has_idle = self.client.has_capability("IDLE")
        self._selected: str | None = None

    def _select(self, folder: str, readonly: bool = True) -> dict:
        info = self.client.select_folder(folder, readonly=readonly)
        self._selected = folder
        return info

    def folder_status(self, folder: str) -> tuple[int, int]:
        status = self.client.folder_status(folder, [b"UIDVALIDITY", b"UIDNEXT"])
        return int(status[b"UIDVALIDITY"]), int(status[b"UIDNEXT"])

    def fetch_after(self, folder: str, after_uid: int, limit: int | None = None) -> list[Message]:
        self._select(folder, readonly=True)
        # "n:*" always matches the newest message, even when its UID is below n.
        uids = sorted(u for u in self.client.search(["UID", f"{after_uid + 1}:*"]) if u > after_uid)
        if limit is not None:
            uids = uids[-limit:]
        return self._fetch(uids)

    def fetch_before(self, folder: str, before: dt.date) -> list[Message]:
        self._select(folder, readonly=True)
        return self._fetch(sorted(self.client.search(["BEFORE", before])))

    def _fetch(self, uids: list[int]) -> list[Message]:
        messages: list[Message] = []
        for start in range(0, len(uids), FETCH_BATCH):
            batch = uids[start : start + FETCH_BATCH]
            data = self.client.fetch(batch, [b"ENVELOPE", b"INTERNALDATE", UNSUB_FIELDS])
            for uid in batch:
                item = data.get(uid, {})
                env = item.get(b"ENVELOPE")
                if env is None:
                    continue
                unsub, unsub_post = _unsub_headers(item)
                messages.append(
                    Message(
                        uid=uid,
                        sender=_sender(env),
                        message_id=_decode(env.message_id).strip(),
                        subject=_decode(env.subject),
                        list_unsubscribe=unsub,
                        list_unsubscribe_post=unsub_post,
                        date=item.get(b"INTERNALDATE"),
                    )
                )
        return messages

    def move(self, folder: str, uids: list[int], dest: str) -> None:
        if not uids:
            return
        self._select(folder, readonly=False)
        if self._has_move:
            for start in range(0, len(uids), 500):
                self.client.move(uids[start : start + 500], dest)
        else:
            self.client.copy(uids, dest)
            self.client.delete_messages(uids)
            if self.client.has_capability("UIDPLUS"):
                self.client.uid_expunge(uids)
            else:
                self.client.expunge()

    def list_folders(self) -> list[tuple[str, str]]:
        result = []
        for flags, delim, name in self.client.list_folders():
            if b"\\Noselect" in flags or b"\\NonExistent" in flags:
                continue
            if isinstance(delim, bytes):
                delim = delim.decode()
            result.append((name, delim or ""))
        return result

    def wait_for_changes(self, folder: str, timeout: int) -> None:
        if not self._has_idle:
            import time

            time.sleep(timeout)
            return
        self._select(folder, readonly=True)
        self.client.noop()  # drain pending untagged responses before IDLE
        try:
            self.client.idle()
        except IMAPClientError as exc:
            # Some servers send an update (e.g. "* 3 EXISTS") before accepting
            # IDLE. Something changed anyway, so start over on a clean connection.
            raise Reconnect(str(exc)) from exc
        try:
            self.client.idle_check(timeout=timeout)
        finally:
            self.client.idle_done()

    def close(self) -> None:
        try:
            self.client.logout()
        except Exception:
            log.debug("Logout failed", exc_info=True)
