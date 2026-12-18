"""Unsubscribing using the List-Unsubscribe header (RFC 2369 and RFC 8058)."""

from __future__ import annotations

import logging
import re
import smtplib
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass
from email.message import EmailMessage
from urllib.parse import parse_qs, unquote, urlsplit

from .config import SmtpConfig
from .mailbox import Message

log = logging.getLogger(__name__)

HTTP_TIMEOUT = 20
USER_AGENT = "inbox-sorter/0.1 (List-Unsubscribe)"

# Statuses
OK = "ok"              # the request was accepted
FAILED = "failed"      # we tried and it failed
MANUAL = "manual"      # only a web page is offered; the user has to open it
NONE = "none"          # the message offers no way to unsubscribe
SKIPPED = "skipped"    # dry run, or no SMTP server configured for a mailto


@dataclass(frozen=True)
class Result:
    method: str  # "one-click", "mailto", "web" or ""
    target: str
    status: str
    detail: str = ""


def parse_targets(header: str) -> list[str]:
    """'<mailto:a@b>, <https://x>' -> ['mailto:a@b', 'https://x']."""
    targets = re.findall(r"<([^>]+)>", header)
    return [t.strip() for t in targets if t.strip()]


def _is_one_click(post_header: str) -> bool:
    return "list-unsubscribe=one-click" in post_header.replace(" ", "").lower()


def _https(targets: list[str]) -> str | None:
    return next((t for t in targets if t.lower().startswith("https://")), None)


def _mailto(targets: list[str]) -> str | None:
    return next((t for t in targets if t.lower().startswith("mailto:")), None)


def one_click_post(url: str) -> Result:
    request = urllib.request.Request(
        url,
        data=b"List-Unsubscribe=One-Click",
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as resp:
            return Result("one-click", url, OK, f"HTTP {resp.status}")
    except urllib.error.HTTPError as exc:
        return Result("one-click", url, FAILED, f"HTTP {exc.code}")
    except Exception as exc:
        return Result("one-click", url, FAILED, f"{type(exc).__name__}: {exc}")


def smtp_send(smtp: SmtpConfig, msg: EmailMessage) -> None:
    """Send one message; raises on any failure."""
    context = ssl.create_default_context()
    if smtp.ssl:
        server = smtplib.SMTP_SSL(smtp.host, smtp.port, context=context, timeout=HTTP_TIMEOUT)
    else:
        server = smtplib.SMTP(smtp.host, smtp.port, timeout=HTTP_TIMEOUT)
        if smtp.starttls:
            server.starttls(context=context)
    with server:
        if smtp.auth and smtp.username and smtp.password:
            server.login(smtp.username, smtp.password)
        server.send_message(msg)


def send_mailto(target: str, smtp: SmtpConfig, from_addr: str) -> Result:
    parts = urlsplit(target)
    to_addr = unquote(parts.path)
    query = {k.lower(): v[0] for k, v in parse_qs(parts.query).items()}
    msg = EmailMessage()
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg["Subject"] = query.get("subject", "unsubscribe")
    msg.set_content(query.get("body", "unsubscribe"))
    try:
        smtp_send(smtp, msg)
        return Result("mailto", to_addr, OK, "sent")
    except Exception as exc:
        return Result("mailto", to_addr, FAILED, f"{type(exc).__name__}: {exc}")


class Unsubscriber:
    def __init__(self, smtp: SmtpConfig | None, from_addr: str, dry_run: bool):
        self.smtp = smtp
        self.from_addr = from_addr
        self.dry_run = dry_run

    def plan(self, msg: Message) -> Result:
        """Decide how to unsubscribe, without doing anything."""
        targets = parse_targets(msg.list_unsubscribe)
        url, mailto = _https(targets), _mailto(targets)
        if url and _is_one_click(msg.list_unsubscribe_post):
            return Result("one-click", url, "")
        if mailto and self.smtp:
            return Result("mailto", mailto, "")
        if url:
            return Result("web", url, MANUAL, "open the link to finish unsubscribing")
        if mailto:
            return Result("mailto", mailto, SKIPPED, "no smtp server configured")
        return Result("", "", NONE, "no List-Unsubscribe header")

    def __call__(self, msg: Message) -> Result:
        plan = self.plan(msg)
        if plan.status:
            return plan
        if self.dry_run:
            return Result(plan.method, plan.target, SKIPPED, "dry run")
        if plan.method == "one-click":
            return one_click_post(plan.target)
        return send_mailto(plan.target, self.smtp, self.from_addr)
