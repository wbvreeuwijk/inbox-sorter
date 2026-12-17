"""The sorting and training logic, independent of the IMAP transport."""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field

from .config import AccountConfig
from .db import Store
from .mailbox import Mailbox, Message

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

    @property
    def total_moved(self) -> int:
        return sum(self.moved.values())


class Sorter:
    def __init__(self, account: AccountConfig, mailbox: Mailbox, store: Store, dry_run: bool):
        self.account = account
        self.mailbox = mailbox
        self.store = store
        self.dry_run = dry_run
        self.name = account.name

    # --- rules -----------------------------------------------------------

    def apply_config_rules(self) -> None:
        for rule in self.account.rules:
            kind, value = ("sender", rule.sender) if rule.sender else ("domain", rule.domain)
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

    def _learn(self, msg: Message, folder: str, source: str, overwrite: bool = True) -> bool:
        if not msg.sender:
            return False
        if not overwrite and self.store.get_rule(self.name, "sender", msg.sender):
            return False
        changed = self.store.set_rule(self.name, "sender", msg.sender, folder, source)
        if changed:
            log.info("[%s] Learned (%s): %s -> %s", self.name, source, msg.sender, folder)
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
        messages = self.mailbox.fetch_after(folder, last_uid)
        return messages, False

    def _commit(self, folder: str, messages: list[Message]) -> None:
        if not messages:
            return
        uidvalidity, _ = self.mailbox.folder_status(folder)
        self.store.set_folder_state(self.name, folder, uidvalidity, max(m.uid for m in messages))

    # --- one cycle -------------------------------------------------------

    def scan_training_folders(self, report: CycleReport) -> None:
        for folder in self.account.training_folders:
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
            for msg in messages:
                if msg.message_id and self.store.get_filed_folder(self.name, msg.message_id) == folder:
                    continue  # we put it there ourselves
                if self._learn(msg, folder, "trained"):
                    report.learned += 1
                if msg.message_id:
                    self.store.forget_filed(self.name, msg.message_id)
            self._commit(folder, messages)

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
                report.moved_back += 1
                continue
            dest = self.folder_for(msg.sender)
            if dest and dest != inbox:
                to_move[dest].append(msg)

        for dest, batch in to_move.items():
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
            report.moved[dest] += len(batch)
        self._commit(inbox, messages)

    def run_cycle(self) -> CycleReport:
        report = CycleReport()
        self.scan_training_folders(report)
        self.sort_inbox(report)
        if report.learned or report.total_moved or report.moved_back:
            log.info(
                "[%s] Cycle: learned %d, moved %d, moved back %d",
                self.name, report.learned, report.total_moved, report.moved_back,
            )
        return report
