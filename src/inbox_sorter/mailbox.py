"""A small mailbox interface and its IMAP implementation."""

from __future__ import annotations

import datetime as dt
import logging
import re
import ssl as ssl_lib
from dataclasses import dataclass
from email.header import decode_header, make_header
from email.parser import BytesHeaderParser
from typing import Protocol

from imapclient import IMAPClient
from imapclient.exceptions import IMAPClientError, ProtocolError

from .config import AccountConfig

log = logging.getLogger(__name__)

FETCH_BATCH = 200
HEADER_FIELDS = (
    b"BODY.PEEK[HEADER.FIELDS (LIST-UNSUBSCRIBE LIST-UNSUBSCRIBE-POST LIST-ID PRECEDENCE "
    b"AUTO-SUBMITTED IN-REPLY-TO REFERENCES X-AUTOREPLY X-AUTORESPOND X-AUTORESPONSE-SUPPRESS)]"
)
TEXT_BATCH = 25
TEXT_BYTES = 65536
FULL_FETCH_MAX = 512 * 1024  # without partial fetch, skip the text of bigger messages
_NO_PARTIAL_FETCH: set[str] = set()  # hosts that mangle partial fetches
SENT_NAMES = ("Sent", "Sent Items", "Sent Messages", "Sent Mail", "Verzonden items", "Verzonden")


@dataclass(frozen=True)
class Message:
    uid: int
    sender: str  # lower-cased address, "" if unknown
    message_id: str  # "" if the message has none
    subject: str = ""
    list_unsubscribe: str = ""
    list_unsubscribe_post: str = ""
    date: dt.datetime | None = None  # when the server received it (INTERNALDATE)
    recipients: tuple[str, ...] = ()  # To, Cc and Bcc addresses, lower-cased
    list_id: str = ""
    precedence: str = ""
    auto_submitted: str = ""
    to: tuple[str, ...] = ()
    cc: tuple[str, ...] = ()
    in_reply_to: str = ""
    references: str = ""
    auto_reply_header: bool = False  # X-Autoreply, X-Autorespond and similar
    seen: bool = True
    size: int = 0  # RFC822.SIZE in bytes


AUTO_REPLY_SUBJECTS = (
    "out of office", "out of the office", "automatic reply", "auto reply", "autoreply",
    "auto-reply", "afwezig", "automatisch antwoord", "abwesenheit", "vacation reply",
)


def is_auto_reply(msg: "Message") -> bool:
    """Out-of-office and other automatic replies."""
    if msg.auto_submitted.startswith("auto-replied") or msg.auto_reply_header:
        return True
    subject = msg.subject.lower()
    return any(subject.startswith(p) or f": {p}" in subject[:40] for p in AUTO_REPLY_SUBJECTS)


def message_ids(text: str) -> list[str]:
    """All <...> message ids in an In-Reply-To or References header."""
    return re.findall(r"<[^<>\s]+>", text or "")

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

    def fetch_since(self, folder: str, since: dt.date) -> list[Message]:
        """Return messages the server received on or after the given date."""

    def fetch_from(self, folder: str, sender: str) -> list[Message]:
        """Return messages in a folder from exactly this sender address."""

    def fetch_text(self, folder: str, uids: list[int]) -> dict[int, str]:
        """Return the readable body text of messages, without marking them read."""

    def fetch_raw(self, folder: str, uids: list[int]) -> dict[int, bytes]:
        """Return whole messages as bytes, without marking them read."""

    def move(self, folder: str, uids: list[int], dest: str) -> None:
        """Move messages from one folder to another."""

    def copy(self, folder: str, uids: list[int], dest: str) -> None:
        """Copy messages to another folder."""

    def delete(self, folder: str, uids: list[int]) -> None:
        """Delete messages from a folder for good."""

    def mark_unseen(self, folder: str, uids: list[int]) -> None:
        """Mark messages as unread."""

    def mark_seen(self, folder: str, uids: list[int]) -> None:
        """Mark messages as read."""

    def append(self, folder: str, message: bytes, seen: bool = False, date: dt.datetime | None = None) -> None:
        """Add a new message to a folder (with its original received date, if given)."""

    def list_folders(self) -> list[tuple[str, str]]:
        """Return (name, hierarchy delimiter) for every selectable folder."""

    def find_sent_folder(self) -> str | None:
        """The folder that holds sent mail, if there is one."""

    def find_trash_folder(self) -> str | None:
        """The folder the server marks as Trash, if there is one."""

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


def _headers(item: dict) -> dict[str, str]:
    raw = next((v for k, v in item.items() if k.startswith(b"BODY[")), None)
    if not raw:
        return {}
    headers = BytesHeaderParser().parsebytes(raw)
    return {k.lower(): " ".join(str(v).split()) for k, v in headers.items()}


def _addresses(*groups) -> tuple[str, ...]:
    result = []
    for group in groups:
        for addr in group or ():
            if addr.mailbox and addr.host:
                result.append(f"{_decode(addr.mailbox)}@{_decode(addr.host)}".lower())
    return tuple(result)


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

    def fetch_since(self, folder: str, since: dt.date) -> list[Message]:
        self._select(folder, readonly=True)
        return self._fetch(sorted(self.client.search(["SINCE", since])))

    def fetch_from(self, folder: str, sender: str) -> list[Message]:
        self._select(folder, readonly=True)
        uids = sorted(self.client.search(["FROM", sender]))
        return [m for m in self._fetch(uids) if m.sender == sender.lower()]

    def fetch_text(self, folder: str, uids: list[int]) -> dict[int, str]:
        from .classifier import body_text

        if not uids:
            return {}
        self._select(folder, readonly=True)
        texts: dict[int, str] = {}
        partial = self.account.host not in _NO_PARTIAL_FETCH
        for start in range(0, len(uids), TEXT_BATCH):
            batch = uids[start : start + TEXT_BATCH]
            if partial:
                # Only the start of each message: enough text, and big attachments aren't downloaded.
                try:
                    data = self.client.fetch(batch, [f"BODY.PEEK[]<0.{TEXT_BYTES}>".encode()])
                except ProtocolError as exc:
                    # A few servers answer partial fetches in a way the IMAP library can't
                    # read. Use whole (small) messages for this server from now on.
                    _NO_PARTIAL_FETCH.add(self.account.host)
                    raise Reconnect(f"partial fetch not supported: {exc}") from exc
            else:
                sizes = self.client.fetch(batch, [b"RFC822.SIZE"])
                small = [u for u in batch if sizes.get(u, {}).get(b"RFC822.SIZE", 0) <= FULL_FETCH_MAX]
                data = self.client.fetch(small, [b"BODY.PEEK[]"]) if small else {}
            for uid, item in data.items():
                raw = next((v for k, v in item.items() if k.startswith(b"BODY[")), None)
                if raw:
                    texts[uid] = body_text(raw)
        return texts

    def fetch_raw(self, folder: str, uids: list[int]) -> dict[int, bytes]:
        if not uids:
            return {}
        self._select(folder, readonly=True)
        out: dict[int, bytes] = {}
        for start in range(0, len(uids), TEXT_BATCH):
            data = self.client.fetch(uids[start : start + TEXT_BATCH], [b"BODY.PEEK[]"])
            for uid, item in data.items():
                raw = next((v for k, v in item.items() if k.startswith(b"BODY[")), None)
                if raw:
                    out[uid] = raw
        return out

    def copy(self, folder: str, uids: list[int], dest: str) -> None:
        if uids:
            self._select(folder, readonly=True)
            self.client.copy(uids, dest)

    def delete(self, folder: str, uids: list[int]) -> None:
        if not uids:
            return
        self._select(folder, readonly=False)
        self.client.delete_messages(uids)
        if self.client.has_capability("UIDPLUS"):
            self.client.uid_expunge(uids)
        else:
            self.client.expunge()

    def mark_unseen(self, folder: str, uids: list[int]) -> None:
        if uids:
            self._select(folder, readonly=False)
            self.client.remove_flags(uids, [b"\\Seen"])

    def mark_seen(self, folder: str, uids: list[int]) -> None:
        if uids:
            self._select(folder, readonly=False)
            self.client.add_flags(uids, [b"\\Seen"])

    def append(self, folder: str, message: bytes, seen: bool = False, date: dt.datetime | None = None) -> None:
        self.client.append(folder, message, flags=[b"\\Seen"] if seen else [], msg_time=date)

    def _fetch(self, uids: list[int]) -> list[Message]:
        messages: list[Message] = []
        for start in range(0, len(uids), FETCH_BATCH):
            batch = uids[start : start + FETCH_BATCH]
            data = self.client.fetch(batch, [b"ENVELOPE", b"INTERNALDATE", b"FLAGS", b"RFC822.SIZE", HEADER_FIELDS])
            for uid in batch:
                item = data.get(uid, {})
                env = item.get(b"ENVELOPE")
                if env is None:
                    continue
                headers = _headers(item)
                messages.append(
                    Message(
                        uid=uid,
                        sender=_sender(env),
                        message_id=_decode(env.message_id).strip(),
                        subject=_decode(env.subject),
                        list_unsubscribe=headers.get("list-unsubscribe", ""),
                        list_unsubscribe_post=headers.get("list-unsubscribe-post", ""),
                        date=item.get(b"INTERNALDATE"),
                        recipients=_addresses(env.to, env.cc, env.bcc),
                        list_id=headers.get("list-id", ""),
                        precedence=headers.get("precedence", "").lower(),
                        auto_submitted=headers.get("auto-submitted", "").lower(),
                        to=_addresses(env.to),
                        cc=_addresses(env.cc),
                        in_reply_to=_decode(env.in_reply_to) or headers.get("in-reply-to", ""),
                        references=headers.get("references", ""),
                        auto_reply_header=bool(headers.get("x-autoreply") or headers.get("x-autorespond")),
                        seen=b"\\Seen" in (item.get(b"FLAGS") or ()),
                        size=int(item.get(b"RFC822.SIZE") or 0),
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

    def find_sent_folder(self) -> str | None:
        """The folder the server marks as Sent, or one with a usual name."""
        listing = self.client.list_folders()
        for flags, _delim, name in listing:
            if b"\\Sent" in flags:
                return name
        names = {name.lower(): name for _f, _d, name in listing}
        for candidate in SENT_NAMES:
            for prefix in ("", "inbox.", "inbox/"):
                if prefix + candidate.lower() in names:
                    return names[prefix + candidate.lower()]
        return None

    def find_trash_folder(self) -> str | None:
        listing = self.client.list_folders()
        for flags, _delim, name in listing:
            if b"\\Trash" in flags:
                return name
        names = {name.lower(): name for _f, _d, name in listing}
        for candidate in ("Trash", "Deleted Items", "Deleted Messages", "Prullenbak", "Verwijderde items"):
            for prefix in ("", "inbox.", "inbox/"):
                if prefix + candidate.lower() in names:
                    return names[prefix + candidate.lower()]
        return None

    def wait_for_changes(self, folder: str, timeout: int) -> bool:
        if not self._has_idle:
            import time

            time.sleep(timeout)
            return False
        self._select(folder, readonly=True)
        self.client.noop()  # drain pending untagged responses before IDLE
        try:
            self.client.idle()
        except IMAPClientError as exc:
            # Some servers send an update (e.g. "* 3 EXISTS") before accepting
            # IDLE. Something changed anyway, so start over on a clean connection.
            raise Reconnect(str(exc)) from exc
        try:
            return bool(self.client.idle_check(timeout=timeout))
        finally:
            self.client.idle_done()

    def close(self) -> None:
        try:
            self.client.logout()
        except Exception:
            log.debug("Logout failed", exc_info=True)
