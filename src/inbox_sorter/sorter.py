"""The sorting and training logic, independent of the IMAP transport."""

from __future__ import annotations

import datetime as dt
import logging
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field

from . import db
from .config import AccountConfig
from .db import Store
from .mailbox import Mailbox, Message, is_archive_folder, is_at_folder, leaf_name
from .unsubscribe import Result

log = logging.getLogger(__name__)


# Senders at these domains are unrelated people, so they never get a domain rule.
PUBLIC_MAIL_DOMAINS = frozenset("""
gmail.com googlemail.com outlook.com hotmail.com hotmail.nl hotmail.co.uk live.com live.nl
live.co.uk msn.com yahoo.com yahoo.co.uk ymail.com icloud.com me.com mac.com aol.com
proton.me protonmail.com pm.me gmx.com gmx.net gmx.de web.de mail.com zoho.com
fastmail.com hey.com ziggo.nl kpnmail.nl kpnplanet.nl planet.nl xs4all.nl home.nl
chello.nl hetnet.nl telfort.nl upcmail.nl quicknet.nl casema.nl tiscali.nl online.nl
""".split())

ARCHIVE_BATCH_LOG = 5


ARCHIVE_NAME = "@SaneArchive"
LATER_NAME = "@SaneLater"
NEWS_NAME = "@SaneNews"


def is_bulk(msg: Message) -> bool:
    """Newsletters, mailing lists and other mail sent to many people at once."""
    return bool(
        msg.list_id
        or msg.list_unsubscribe
        or msg.precedence in ("bulk", "list", "junk")
        or msg.auto_submitted == "auto-generated"
    )


def domain_candidates(sender: str) -> list[str]:
    """news.mail.example.com -> [news.mail.example.com, mail.example.com, example.com]."""
    if "@" not in sender:
        return []
    parts = sender.rsplit("@", 1)[1].split(".")
    return [".".join(parts[i:]) for i in range(len(parts) - 1)]


@dataclass
class CycleReport:
    learned: int = 0
    moved: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    moved_back: int = 0
    unsubscribed: int = 0
    archived: int = 0

    @property
    def total_moved(self) -> int:
        return sum(self.moved.values())


class Sorter:
    def __init__(
        self,
        account: AccountConfig,
        mailbox: Mailbox,
        store: Store,
        dry_run: bool,
        unsubscriber: Callable[[Message], Result] | None = None,
    ):
        self.account = account
        self.mailbox = mailbox
        self.store = store
        self.dry_run = dry_run
        self.unsubscriber = unsubscriber
        self.name = account.name
        self.folders: list[str] = []  # the @-folders in use
        self.blackhole: str | None = None
        self.archive: str | None = None  # where expired mail goes
        self.sent: str | None = None
        self._sent_checked = False
        self._warned: set[str] = set()
        self.own_address = account.username.lower() if "@" in account.username else ""
        own = account.username.rsplit("@", 1)[-1].lower() if "@" in account.username else ""
        self.no_domain_rules = PUBLIC_MAIL_DOMAINS | set(account.no_domain_rules) | {own}

    # --- folders ---------------------------------------------------------

    def refresh_folders(self) -> None:
        """Find the @-folders on the server. Nothing else is learned from or filed into."""
        listed = self.mailbox.list_folders()
        archives = sorted(
            (n for n, d in listed if is_archive_folder(n, d)),
            key=lambda n: (leaf_name(n, dict(listed)[n]) != ARCHIVE_NAME, n),
        )
        # The archive is filled by expiry only, never by rules or training.
        found = [(n, d) for n, d in listed if is_at_folder(n, d) and not is_archive_folder(n, d)]
        wanted = self.account.training_folders
        if wanted:
            selected = [n for n, d in found if n in wanted or leaf_name(n, d) in wanted]
            for name in wanted:
                if not any(name in (n, leaf_name(n, d)) for n, d in found):
                    self._warn_once(f"Ignoring training folder {name!r}: no such folder starting with '@'")
        else:
            selected = [n for n, _ in found]
        blackhole = None
        if self.account.blackhole_folder:
            blackhole = next(
                (n for n, d in found if self.account.blackhole_folder in (n, leaf_name(n, d))), None
            )
            if blackhole and blackhole not in selected:
                selected.append(blackhole)
        if selected != self.folders or blackhole != self.blackhole:
            log.info("[%s] Using folders: %s", self.name, ", ".join(selected) or "(none)")
            if blackhole:
                log.info("[%s] Black hole: %s", self.name, blackhole)
        archive = archives[0] if archives else None
        if archive != self.archive and archive:
            log.info("[%s] Archive: %s", self.name, archive)
        self.folders, self.blackhole, self.archive = selected, blackhole, archive
        self.store.set_account_folders(self.name, [self.account.inbox] + selected, blackhole, archive)

    def _leaf_folder(self, leaf: str) -> str | None:
        for name in self.folders:
            if name == leaf or name.endswith(("." + leaf, "/" + leaf)):
                return name
        return None

    def allowed(self, folder: str) -> bool:
        return folder == self.account.inbox or folder in self.folders

    def _warn_once(self, message: str) -> None:
        if message not in self._warned:
            self._warned.add(message)
            log.warning("[%s] %s", self.name, message)

    # --- rules -----------------------------------------------------------

    def apply_config_rules(self) -> None:
        if not self.folders:
            self.refresh_folders()
        for rule in self.account.rules:
            kind, value = ("sender", rule.sender) if rule.sender else ("domain", rule.domain)
            if not self.allowed(rule.folder):
                self._warn_once(f"Ignoring config rule for {value}: {rule.folder!r} is not an @-folder")
                continue
            if self.store.set_rule(self.name, kind, value, rule.folder, "config"):
                log.info("[%s] Config rule: %s %s -> %s", self.name, kind, value, rule.folder)

    def folder_for(self, sender: str) -> str | None:
        if not sender:
            return None
        rule = self.store.get_rule(self.name, "sender", sender)
        if rule:
            return rule.folder
        return self._domain_folder(sender)

    def _domain_folder(self, sender: str) -> str | None:
        for domain in domain_candidates(sender):
            rule = self.store.get_rule(self.name, "domain", domain)
            if rule:
                return rule.folder
        return None

    def destination(self, rule_folder: str) -> str:
        """Black-holed mail goes to the trash when a trash folder is set."""
        acct = self.account
        if rule_folder == self.blackhole and acct.trash_folder:
            return acct.trash_folder
        return rule_folder

    def _learn(self, msg: Message, folder: str, source: str, overwrite: bool = True) -> bool:
        sender = msg.sender
        if not sender or "@" not in sender:
            return False
        existing = self.store.get_rule(self.name, "sender", sender)
        if existing and not overwrite:
            return False
        if self._domain_folder(sender) == folder:
            # A domain rule already covers this; drop any exception for the sender.
            if existing:
                self.store.delete_rule(self.name, "sender", sender)
                log.info("[%s] Learned (%s): %s -> %s (domain rule)", self.name, source, sender, folder)
                return True
            return False
        changed = self.store.set_rule(self.name, "sender", sender, folder, source)
        if changed:
            log.info("[%s] Learned (%s): %s -> %s", self.name, source, sender, folder)
            self.store.log_event(self.name, db.LEARNED, sender, folder, source)
        if folder != self.account.inbox:
            changed = self._promote_domain(sender.rsplit("@", 1)[1], folder, source) or changed
        return changed

    def _promote_domain(self, domain: str, folder: str, source: str) -> bool:
        """Replace two or more sender rules for one domain and folder with a domain rule."""
        if domain in self.no_domain_rules:
            return False
        current = self.store.get_rule(self.name, "domain", domain)
        if current and current.folder != folder:
            return False  # the senders are exceptions to a different domain rule
        senders = [r for r in self.store.sender_rules_for_domain(self.name, domain) if r.folder == folder]
        if len(senders) < 2:
            return False
        self.store.set_rule(self.name, "domain", domain, folder, source)
        for rule in senders:
            self.store.delete_rule(self.name, "sender", rule.value)
        log.info(
            "[%s] Learned (%s): domain %s -> %s (from %d senders)",
            self.name, source, domain, folder, len(senders),
        )
        self.store.log_event(self.name, db.LEARNED, f"@{domain}", folder, f"{source}, domain")
        return True

    # --- folder state ----------------------------------------------------

    def _new_messages(self, folder: str, bootstrap_limit: int | None) -> tuple[list[Message], bool]:
        """Return (new messages, is_bootstrap) and advance the folder's stored state.

        On first sight of a folder (or after its UIDVALIDITY changes) nothing is
        "new". With a bootstrap_limit the newest existing messages are returned
        for seeding instead.
        """
        uidvalidity, uidnext = self.mailbox.folder_status(folder)
        state = self.store.get_folder_state(self.name, folder)
        if state is None or state[0] != uidvalidity:
            if state is not None:
                log.warning("[%s] UIDVALIDITY of %s changed; resyncing", self.name, folder)
            messages: list[Message] = []
            if state is None and bootstrap_limit:
                messages = self.mailbox.fetch_after(folder, 0, limit=bootstrap_limit)
            last = max([uidnext - 1] + [m.uid for m in messages])
            self.store.set_folder_state(self.name, folder, uidvalidity, last)
            return messages, state is None
        last_uid = state[1]
        if uidnext - 1 <= last_uid:
            return [], False
        return self.mailbox.fetch_after(folder, last_uid), False

    def _commit(self, folder: str, messages: list[Message]) -> None:
        if not messages:
            return
        uidvalidity, _ = self.mailbox.folder_status(folder)
        self.store.set_folder_state(self.name, folder, uidvalidity, max(m.uid for m in messages))

    # --- one cycle -------------------------------------------------------

    def scan_training_folders(self, report: CycleReport) -> None:
        for folder in self.folders:
            messages, bootstrap = self._new_messages(folder, self.account.bootstrap_limit)
            if bootstrap:
                log.info(
                    "[%s] Seeding rules from %d existing messages in %s",
                    self.name, len(messages), folder,
                )
                # Newest first, so the most recent placement of a sender wins.
                for msg in reversed(messages):
                    if self._learn(msg, folder, "bootstrap", overwrite=False):
                        report.learned += 1
                continue
            user_moved = []
            for msg in messages:
                filed_to = self.store.get_filed_folder(self.name, msg.message_id) if msg.message_id else None
                if filed_to == folder:
                    continue  # we put it there ourselves
                if filed_to and filed_to == self.archive:
                    # Taken back out of the archive: don't expire it again.
                    self.store.add_archive_exempt(self.name, msg.message_id)
                if self._learn(msg, folder, "trained"):
                    report.learned += 1
                if msg.message_id:
                    self.store.forget_filed(self.name, msg.message_id)
                user_moved.append(msg)
            if folder == self.blackhole and user_moved:
                self._handle_blackhole(folder, user_moved, report)
            self._commit(folder, messages)

    def _handle_blackhole(self, folder: str, messages: list[Message], report: CycleReport) -> None:
        """Unsubscribe from each newly black-holed sender, then trash the messages."""
        if self.account.unsubscribe and self.unsubscriber:
            done: set[str] = set()
            for msg in messages:
                if not msg.sender or msg.sender in done:
                    continue
                done.add(msg.sender)
                if self.store.has_unsubscribed(self.name, msg.sender):
                    continue
                result = self.unsubscriber(msg)
                log.info(
                    "[%s] Unsubscribe %s via %s: %s %s",
                    self.name, msg.sender, result.method or "-", result.status, result.detail,
                )
                self.store.record_unsubscribe(
                    self.name, msg.sender, result.method, result.target, result.status, result.detail
                )
                self.store.log_event(
                    self.name, db.UNSUBSCRIBED, msg.sender, folder, f"{result.method} {result.status}"
                )
                if result.status == "ok":
                    report.unsubscribed += 1

        trash = self.account.trash_folder
        if trash and not self.dry_run:
            self.mailbox.move(folder, [m.uid for m in messages], trash)
            for msg in messages:
                if msg.message_id:
                    self.store.record_filed(self.name, msg.message_id, msg.sender, trash)

    def sort_inbox(self, report: CycleReport) -> None:
        inbox = self.account.inbox
        messages, _ = self._new_messages(inbox, bootstrap_limit=None)
        to_move: dict[str, list[Message]] = defaultdict(list)
        auto: dict[int, str] = {}  # uid -> why an unknown sender was filed
        for msg in messages:
            filed_to = self.store.get_filed_folder(self.name, msg.message_id) if msg.message_id else None
            if filed_to and filed_to == self.archive:
                # Taken back out of the archive: don't treat it as a correction.
                self.store.add_archive_exempt(self.name, msg.message_id)
                self.store.forget_filed(self.name, msg.message_id)
                log.info("[%s] %s moved back to the inbox from %s", self.name, msg.sender, filed_to)
                continue
            if filed_to and filed_to != inbox:
                # The user moved something we filed back to the inbox: retrain.
                log.info("[%s] %s moved back to the inbox from %s", self.name, msg.sender, filed_to)
                self._learn(msg, inbox, "trained")
                self.store.forget_filed(self.name, msg.message_id)
                self.store.log_event(self.name, db.MOVED_BACK, msg.sender, filed_to)
                report.moved_back += 1
                continue
            rule_folder = self.folder_for(msg.sender)
            if rule_folder is None:
                rule_folder, reason = self.classify_unknown(msg)
                if rule_folder:
                    auto[msg.uid] = reason
            if not rule_folder or rule_folder == inbox:
                continue
            if not self.allowed(rule_folder):
                self._warn_once(f"Not filing into {rule_folder!r}: it is not an @-folder on the server")
                continue
            to_move[rule_folder].append(msg)

        for rule_folder, batch in to_move.items():
            dest = self.destination(rule_folder)
            action = db.TRASHED if rule_folder == self.blackhole else db.MOVED
            for msg in batch:
                log.info(
                    "[%s] %s %s -> %s%s: %s",
                    self.name, "Would move" if self.dry_run else "Moving",
                    msg.sender, dest, f" ({auto[msg.uid]})" if msg.uid in auto else "", msg.subject[:80],
                )
            if self.dry_run:
                continue
            self.mailbox.move(inbox, [m.uid for m in batch], dest)
            for msg in batch:
                if msg.message_id:
                    self.store.record_filed(self.name, msg.message_id, msg.sender, dest)
                if msg.uid in auto:
                    self.store.log_event(self.name, db.AUTO_SORTED, msg.sender, rule_folder, auto[msg.uid])
                else:
                    self.store.log_event(self.name, action, msg.sender, rule_folder)
            report.moved[rule_folder] += len(batch)
        self._commit(inbox, messages)

    def expire_folders(self, report: CycleReport, today: dt.date | None = None) -> None:
        """Move mail older than each @-folder's expiry into the archive folder."""
        expiry = self.store.folder_expiry(self.name)
        if not expiry:
            return
        if not self.archive:
            self._warn_once(f"Expiry is set, but there is no {ARCHIVE_NAME} folder; create one to start archiving")
            return
        today = today or dt.date.today()
        exempt = self.store.archive_exempt(self.name)
        for folder in self.folders:
            days = expiry.get(folder)
            if not days:
                continue
            cutoff = today - dt.timedelta(days=days)
            batch = [
                m for m in self.mailbox.fetch_before(folder, cutoff)
                if not (m.message_id and m.message_id in exempt)
            ]
            if not batch:
                continue
            verb = "Would archive" if self.dry_run else "Archiving"
            log.info(
                "[%s] %s %d message(s) older than %d days from %s to %s",
                self.name, verb, len(batch), days, folder, self.archive,
            )
            for msg in batch[:ARCHIVE_BATCH_LOG]:
                when = msg.date.date() if msg.date else "?"
                log.info("[%s]   %s %s: %s", self.name, when, msg.sender, msg.subject[:60])
            if self.dry_run:
                continue
            self.mailbox.move(folder, [m.uid for m in batch], self.archive)
            for msg in batch:
                if msg.message_id:
                    self.store.record_filed(self.name, msg.message_id, msg.sender, self.archive)
                self.store.log_event(self.name, db.ARCHIVED, msg.sender, self.archive, f"expired from {folder}")
            report.archived += len(batch)

    # --- unknown senders -------------------------------------------------

    def unknown_mode(self) -> str:
        return self.store.get_setting(self.name, "unknown_senders") or self.account.unknown_senders

    def classify_unknown(self, msg: Message) -> tuple[str | None, str]:
        """Pick a folder for mail from a sender without any rule, like Sanebox does."""
        mode = self.unknown_mode()
        sender = msg.sender
        if mode == "off" or not sender or sender == self.own_address:
            return None, ""
        if self.store.is_contact(self.name, sender):
            return None, ""  # someone you've written to
        if is_bulk(msg):
            folder = self._leaf_folder(NEWS_NAME) or self._leaf_folder(LATER_NAME)
            return folder, "bulk mail"
        if mode == "strict":
            return self._leaf_folder(LATER_NAME), "unknown sender"
        return None, ""

    def scan_sent(self) -> None:
        """Everyone you send mail to becomes a contact whose mail stays in the inbox."""
        if not self._sent_checked:
            self._sent_checked = True
            self.sent = self.account.sent_folder or self.mailbox.find_sent_folder()
            if self.sent:
                log.info("[%s] Learning contacts from %s", self.name, self.sent)
            else:
                self._warn_once("No Sent folder found; set sent_folder in the config to learn your contacts")
        if not self.sent:
            return
        messages, bootstrap = self._new_messages(self.sent, self.account.contacts_bootstrap_limit)
        addresses = {a for m in messages for a in m.recipients}
        added = self.store.add_contacts(self.name, addresses)
        if bootstrap:
            log.info(
                "[%s] Learned %d contacts from %d sent messages",
                self.name, self.store.contact_count(self.name), len(messages),
            )
        else:
            self._commit(self.sent, messages)
            if added:
                log.debug("[%s] %d contacts updated from sent mail", self.name, added)

    def run_cycle(self) -> CycleReport:
        report = CycleReport()
        self.refresh_folders()
        self.scan_sent()
        self.scan_training_folders(report)
        self.sort_inbox(report)
        self.expire_folders(report)
        if report.learned or report.total_moved or report.moved_back or report.unsubscribed or report.archived:
            log.info(
                "[%s] Cycle: learned %d, moved %d, moved back %d, unsubscribed %d, archived %d",
                self.name, report.learned, report.total_moved, report.moved_back,
                report.unsubscribed, report.archived,
            )
        return report
