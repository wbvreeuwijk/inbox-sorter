"""Report spam and not-spam to an ASSP spam filter through its email interface."""

from __future__ import annotations

from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

SPAM, HAM = "spam", "ham"
DEFAULT_REPLY_FROM = "spammaster"  # ASSP's EmailFrom account


def build_report(raw: bytes, from_addr: str, to_addr: str, kind: str) -> tuple[EmailMessage, str]:
    """A short message with the original attached as message/rfc822 (.eml), like "forward as attachment"."""
    report = EmailMessage()
    report["From"] = from_addr
    report["To"] = to_addr
    report["Subject"] = "Spam report" if kind == SPAM else "Not-spam report"
    report["Date"] = formatdate(localtime=True)
    domain = from_addr.rsplit("@", 1)[-1] if "@" in from_addr else "inbox-sorter.local"
    report_id = make_msgid(idstring="assp-report", domain=domain)
    report["Message-ID"] = report_id
    report["Auto-Submitted"] = "auto-generated"
    report.set_content(
        f"This message {'is spam' if kind == SPAM else 'is not spam'}; reported by inbox-sorter.\n"
    )
    original = message_from_bytes(raw, policy=policy.compat32)
    report.add_attachment(original, filename="spam.eml" if kind == SPAM else "notspam.eml")
    return report, report_id
