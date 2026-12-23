"""Save large attachments to Google Drive or OneDrive and put a link in the email.

The original message stays untouched until every large attachment has been
uploaded. Then a copy without those attachments (each replaced by a short note
with a link) goes into the folder, and the original moves to the Trash (or is
deleted when there is no Trash folder).
"""

from __future__ import annotations

import datetime as dt
import email
import email.policy
import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field

from . import cloud, secretbox, subjects

log = logging.getLogger(__name__)

APP_ACCOUNT = ""  # the cloud app settings are shared by all accounts (admin only)

LEVELS = {
    "sender": "Sender address",
    "sender_domain": "Sender domain",
    "subject": "Subject",
    "year": "Year (2026)",
    "month": "Year and month (2026-12)",
    "date": "Date (2026-12-23)",
}
DEFAULTS = {
    "enabled": False,
    "provider": cloud.GOOGLE,
    "min_mb": 5,
    "root": "Mail attachments",
    "levels": ["sender", "month"],
}
UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
SKIP_TYPES = ("multipart/signed", "multipart/encrypted", "application/pkcs7-mime", "application/x-pkcs7-mime")


def clean(name: str, limit: int = 80) -> str:
    """A safe folder or file name: no slashes or other characters Drive/OneDrive dislike."""
    name = unicodedata.normalize("NFC", name or "")
    name = UNSAFE.sub(" ", name).strip().strip(".")
    name = re.sub(r"\s+", " ", name)
    return name[:limit].rstrip() or "untitled"


def folder_path(root: str, levels: list[str], sender: str, subject: str, when: dt.datetime | None) -> list[str]:
    when = when or dt.datetime.now()
    parts = [clean(root)] if root.strip() else []
    for level in levels:
        if level == "sender":
            parts.append(clean(sender or "unknown sender"))
        elif level == "sender_domain":
            parts.append(clean(sender.rsplit("@", 1)[-1] if "@" in sender else "unknown sender"))
        elif level == "subject":
            parts.append(clean(subjects.strip_prefixes(subject) or "no subject", 60))
        elif level == "year":
            parts.append(when.strftime("%Y"))
        elif level == "month":
            parts.append(when.strftime("%Y-%m"))
        elif level == "date":
            parts.append(when.strftime("%Y-%m-%d"))
    return parts


def human_size(n: int) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "bytes" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} bytes"


@dataclass
class Found:
    part: email.message.EmailMessage
    filename: str
    data: bytes
    mime: str


def large_attachments(raw: bytes, min_bytes: int) -> tuple[email.message.EmailMessage, list[Found]]:
    """Parse a message and list its attachments of at least min_bytes (not signed or encrypted mail)."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    if msg.get_content_type() in SKIP_TYPES:
        return msg, []
    found = []
    for part in msg.walk():
        if part.is_multipart() or part.get_content_type() in SKIP_TYPES:
            continue
        filename = part.get_filename()
        disposition = part.get_content_disposition()
        if not filename or (disposition == "inline" and part.get("Content-ID")):
            continue  # body text, or an image shown inside the message
        if part.get_content_type() == "message/rfc822":
            continue
        try:
            data = part.get_payload(decode=True) or b""
        except Exception:  # noqa: BLE001 - broken encoding: leave it alone
            continue
        if len(data) >= min_bytes:
            found.append(Found(part, filename, data, part.get_content_type()))
    return msg, found


def replace_with_links(msg: email.message.EmailMessage, saved: list[tuple[Found, str, str]], provider_name: str) -> bytes:
    """saved: (attachment, link, folder path text). Returns the rewritten message."""
    for found, link, where in saved:
        note = (
            f"The attachment \"{found.filename}\" ({human_size(len(found.data))}) was removed from this email "
            f"and saved to {provider_name}, in {where}:\n{link}\n"
        )
        found.part.clear()
        found.part.set_content(note, disposition="inline", filename=f"{found.filename} - link.txt")
    msg["X-Inbox-Sorter-Attachments"] = f"{len(saved)} saved to {provider_name}"
    return msg.as_bytes(policy=email.policy.SMTP)


@dataclass
class Options:
    enabled: bool = False
    provider: str = cloud.GOOGLE
    min_mb: float = 5
    root: str = "Mail attachments"
    levels: list[str] = field(default_factory=lambda: ["sender", "month"])

    @property
    def min_bytes(self) -> int:
        return int(self.min_mb * 1024 * 1024)


class Settings:
    """Reads and writes the attachment options, app credentials and tokens in the store."""

    def __init__(self, store, key: bytes):
        self.store = store
        self.key = key

    # options per mail account
    def options(self, account: str) -> Options:
        raw = self.store.get_setting(account, "attachments")
        data = {**DEFAULTS, **(json.loads(raw) if raw else {})}
        levels = [lv for lv in data.get("levels", []) if lv in LEVELS][:3]
        return Options(bool(data["enabled"]), data["provider"], float(data["min_mb"]), str(data["root"]), levels)

    def save_options(self, account: str, opts: Options) -> None:
        self.store.set_setting(account, "attachments", json.dumps({
            "enabled": opts.enabled, "provider": opts.provider, "min_mb": opts.min_mb,
            "root": opts.root, "levels": opts.levels}))

    # cloud app credentials (shared)
    def app(self) -> dict:
        raw = self.store.get_setting(APP_ACCOUNT, "cloud_app")
        if not raw:
            return {}
        try:
            return json.loads(secretbox.decrypt(self.key, raw))
        except (secretbox.SecretError, ValueError):
            return {}

    def effective_app(self) -> dict:
        return cloud.effective_app(self.app())

    def save_app(self, app: dict) -> None:
        self.store.set_setting(APP_ACCOUNT, "cloud_app", secretbox.encrypt(self.key, json.dumps(app)))

    # sign-in per mail account and provider
    def tokens(self, account: str, provider: str) -> dict:
        raw = self.store.get_setting(account, f"cloud_tokens_{provider}")
        if not raw:
            return {}
        try:
            return json.loads(secretbox.decrypt(self.key, raw))
        except (secretbox.SecretError, ValueError):
            return {}

    def save_tokens(self, account: str, provider: str, tokens: dict | None) -> None:
        value = secretbox.encrypt(self.key, json.dumps(tokens)) if tokens else ""
        self.store.set_setting(account, f"cloud_tokens_{provider}", value)

    def connected(self, account: str, provider: str) -> bool:
        return bool(self.tokens(account, provider).get("refresh_token"))

    def pending(self, account: str) -> dict | None:
        raw = self.store.get_setting(account, "cloud_signin")
        return json.loads(raw) if raw else None

    def set_pending(self, account: str, flow: dict | None) -> None:
        self.store.set_setting(account, "cloud_signin", json.dumps(flow) if flow else "")

    def drive(self, account: str, provider: str) -> cloud.Drive:
        tokens = self.tokens(account, provider)
        if not tokens.get("refresh_token"):
            raise cloud.CloudError(f"{cloud.PROVIDERS[provider]} is not connected")
        cache_raw = self.store.get_setting(account, f"cloud_folders_{provider}")
        cache = json.loads(cache_raw) if cache_raw else {}
        drive = cloud.client(provider, self.effective_app(), tokens, lambda t: self.save_tokens(account, provider, t), cache)
        drive.save_cache = lambda: self.store.set_setting(  # type: ignore[attr-defined]
            account, f"cloud_folders_{provider}", json.dumps(dict(list(drive.folders.items())[-2000:])))
        return drive
