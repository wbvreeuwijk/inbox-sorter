"""The sorting and training logic, independent of the IMAP transport."""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field

from . import db
from .config import AccountConfig
from .db import Store
from .mailbox import Mailbox, Message, is_at_folder, leaf_name
from .unsubscribe import Result

log = logging.getLogger(__name__)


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
        self._warned: set[str] = set()

    # --- folders ---------------------------------------------------------

    def refresh_folders(self) -> None:
        """Find the @-folders on the server. Nothing else is learned from or filed into."""
        found = [(n, d) for n, d in self.mailbox.list_folders() if is_at_folder(n, d)]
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
        self.folders, self.blackhole = selected, blackhole
        self.store.set_account_folders(self.name, [self.account.inbox] + selected, blackhole)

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
        if not msg.sender:
            return False
        if not overwrite and self.store.get_rule(self.name, "sender", msg.sender):
            return False
        changed = self.store.set_rule(self.name, "sender", msg.sender, folder, source)
        if changed:
            log.info("[%s] Learned (%s): %s -> %s", self.name, source, msg.sender, folder)
            self.store.log_event(self.name, db.LEARNED, msg.sender, folder, source)
        return changed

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
                if msg.message_id and self.store.get_filed_folder(self.name, msg.message_id) == folder:
                    continue  # we put it there ourselves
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
        for msg in messages:
            filed_to = self.store.get_filed_folder(self.name, msg.message_id) if msg.message_id else None
            if filed_to and filed_to != inbox:
                # The user moved something we filed back to the inbox: retrain.
                log.info("[%s] %s moved back to the inbox from %s", self.name, msg.sender, filed_to)
                self._learn(msg, inbox, "trained")
                self.store.forget_filed(self.name, msg.message_id)
                self.store.log_event(self.name, db.MOVED_BACK, msg.sender, filed_to)
                report.moved_back += 1
                continue
            rule_folder = self.folder_for(msg.sender)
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
                    "[%s] %s %s -> %s: %s",
                    self.name, "Would move" if self.dry_run else "Moving",
                    msg.sender, dest, msg.subject[:80],
                )
            if self.dry_run:
                continue
            self.mailbox.move(inbox, [m.uid for m in batch], dest)
            for msg in batch:
                if msg.message_id:
                    self.store.record_filed(self.name, msg.message_id, msg.sender, dest)
                self.store.log_event(self.name, action, msg.sender, rule_folder)
            report.moved[rule_folder] += len(batch)
        self._commit(inbox, messages)

    def run_cycle(self) -> CycleReport:
        report = CycleReport()
        self.refresh_folders()
        self.scan_training_folders(report)
        self.sort_inbox(report)
        if report.learned or report.total_moved or report.moved_back or report.unsubscribed:
            log.info(
                "[%s] Cycle: learned %d, moved %d, moved back %d, unsubscribed %d",
                self.name, report.learned, report.total_moved, report.moved_back, report.unsubscribed,
            )
        return report
