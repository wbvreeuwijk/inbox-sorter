"""The sorting and training logic, independent of the IMAP transport."""

from __future__ import annotations

import datetime as dt
import html
import logging
import re
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field

from . import assp as assp_mod, attachments as attach_mod, classifier, cloud, db, subjects
from .config import AccountConfig
from .db import Store
from . import settings
from .mailbox import (
    Mailbox, Message, is_archive_folder, is_at_folder, is_auto_reply, leaf_name, message_ids,
)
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
AI_SEED_PER_FOLDER = 150  # examples read from each folder when the model starts
SUBJECT_FLIP = 3  # this many subject rules sending a sender to one folder: move the sender itself


ARCHIVE_NAME = "@SaneArchive"
LATER_NAME = "@SaneLater"
NEWS_NAME = "@SaneNews"
BULK_NAME = "@SaneBulk"  # receipts and invoices
CC_NAME = "@SaneCC"
NOREPLIES_NAME = "@SaneNoReplies"
TOMORROW_NAME = "@SaneTomorrow"
NEXTWEEK_NAME = "@SaneNextWeek"
CUSTOM_SNOOZE = re.compile(r"^@SaneSnooze(\d+)([hdw])$", re.IGNORECASE)
NO_REPLY_WINDOW_DAYS = 28


def is_snooze_folder(leaf: str) -> bool:
    return leaf in (TOMORROW_NAME, NEXTWEEK_NAME) or bool(CUSTOM_SNOOZE.match(leaf))


def snooze_until(leaf: str, now: dt.datetime, morning_hour: int) -> dt.datetime | None:
    """When mail moved into a snooze folder now should come back (in now's time zone)."""
    def morning(day: dt.date) -> dt.datetime:
        return dt.datetime.combine(day, dt.time(morning_hour), tzinfo=now.tzinfo)

    if leaf == TOMORROW_NAME:
        return morning(now.date() + dt.timedelta(days=1))
    if leaf == NEXTWEEK_NAME:
        return morning(now.date() + dt.timedelta(days=7 - now.weekday()))  # next Monday
    match = CUSTOM_SNOOZE.match(leaf)
    if not match:
        return None
    amount, unit = int(match.group(1)), match.group(2).lower()
    if unit == "h":
        return now + dt.timedelta(hours=amount)
    days = amount * (7 if unit == "w" else 1)
    return morning(now.date() + dt.timedelta(days=days))


def utc_iso(when: dt.datetime) -> str:
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    return when.astimezone(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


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
    deleted: int = 0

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
        web_url: str = "",
        clock: Callable[[], dt.datetime] = settings.now_local,
        llm=None,
        mailer: Callable | None = None,
        attachments: attach_mod.Settings | None = None,
    ):
        self.account = account
        self.mailbox = mailbox
        self.store = store
        self.dry_run = dry_run
        self.unsubscriber = unsubscriber
        self.web_url = web_url
        self.clock = clock
        self.llm = llm  # an ollama.Ollama, or None
        self.mailer = mailer  # sends an EmailMessage; defaults to the account's SMTP server
        self.attachments = attachments  # cloud storage for large attachments, if set up
        self.spam_folder: str | None = None
        self.ham_folder: str | None = None
        self._ai_model: classifier.Model | None = None
        self._ai_size = -1
        self.name = account.name
        self.cc_folder: str | None = None
        self.noreplies: str | None = None
        self.snooze_folders: dict[str, str] = {}  # folder -> leaf name
        self.folders: list[str] = []  # the @-folders in use
        self.blackhole: str | None = None
        self.archive: str | None = None  # where expired mail goes
        self.sent: str | None = None
        self._sent_checked = False
        self._trash: str | None = None
        self._trash_checked = False
        self._refile: dict[str, str] = {}  # sender -> folder they were just trained into
        self._warned: set[str] = set()
        self.own_address = account.username.lower() if "@" in account.username else ""
        self.own_addresses = {a for a in [self.own_address, *account.addresses] if a}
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
        # Special folders (archive, snooze, @SaneCC, @SaneNoReplies) are never
        # used for training; the sorter fills them itself.
        cc = noreplies = spam = ham = None
        snooze: dict[str, str] = {}
        found = []
        for n, d in listed:
            if not is_at_folder(n, d) or is_archive_folder(n, d):
                continue
            leaf = leaf_name(n, d)
            if leaf == CC_NAME:
                cc = n
            elif leaf == NOREPLIES_NAME:
                noreplies = n
            elif is_snooze_folder(leaf):
                snooze[n] = leaf
            elif self.account.assp and leaf in (self.account.assp.spam_folder, self.account.assp.ham_folder):
                if leaf == self.account.assp.spam_folder:
                    spam = n
                else:
                    ham = n
            else:
                found.append((n, d))
        if snooze != self.snooze_folders and snooze:
            log.info("[%s] Snooze folders: %s", self.name, ", ".join(snooze))
        self.cc_folder, self.noreplies, self.snooze_folders = cc, noreplies, snooze
        if self.account.assp and (spam, ham) != (self.spam_folder, self.ham_folder):
            log.info("[%s] ASSP reports: spam from %s, not-spam from %s", self.name, spam or "(missing)", ham or "(missing)")
        self.spam_folder, self.ham_folder = spam, ham
        special = ",".join(sorted(leaf for leaf in [*snooze.values(), cc and CC_NAME, noreplies and NOREPLIES_NAME] if leaf))
        if self.store.get_setting(self.name, "special_folders") != special:
            self.store.set_setting(self.name, "special_folders", special)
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
            if rule.sender and rule.subject:
                kind, value = "sender_subject", f"{rule.sender}|{rule.subject}"
            elif rule.sender:
                kind, value = "sender", rule.sender
            elif rule.subject:
                kind, value = "subject", rule.subject
            else:
                kind, value = "domain", rule.domain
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

    def subject_rule(self, subject: str):
        """The best matching subject rule; exact text wins over a fuzzy match."""
        return self._best_subject(self.store.subject_rules(self.name), subject, lambda r: r.value)

    def sender_subject_rule(self, sender: str, subject: str):
        """A subject rule learned for this one sender, if the subject matches one."""
        if not sender:
            return None
        rules = self.store.sender_subject_rules(self.name, sender)
        return self._best_subject(rules, subject, lambda r: r.value.split("|", 1)[1])

    def _best_subject(self, rules, subject: str, text_of):
        threshold = self.setting("subject_similarity")
        best, best_score = None, 0.0
        for rule in rules:
            text = text_of(rule)
            if not subjects.matches(text, subject, threshold):
                continue
            score = subjects.similarity(text, subject)
            if score > best_score:
                best, best_score = rule, score
                if score >= 1.0:
                    break
        return best

    def setting(self, key: str):
        return settings.get(self.store, self.name, key)

    def destination(self, rule_folder: str) -> str:
        """Black-holed mail goes straight to the trash only without a grace period."""
        if rule_folder == self.blackhole and self.trash and self.setting("blackhole_grace_days") == 0:
            return self.trash
        return rule_folder

    @property
    def trash(self) -> str | None:
        """Where black-holed mail ends up, if anywhere. "auto" asks the server."""
        if self.account.trash_folder != "auto":
            return self.account.trash_folder
        if not self._trash_checked:
            self._trash_checked = True
            finder = getattr(self.mailbox, "find_trash_folder", None)
            self._trash = finder() if finder else None
            if self._trash:
                log.info("[%s] Trash: %s", self.name, self._trash)
            else:
                self._warn_once("No Trash folder found; black-holed mail stays in the black hole")
        return self._trash

    @property
    def later(self) -> str | None:
        """The fallback folder: mail that nothing else could classify. Never learned from."""
        return self._leaf_folder(LATER_NAME)

    def _learn(self, msg: Message, folder: str, source: str, overwrite: bool = True) -> bool:
        sender = msg.sender
        if not sender or "@" not in sender:
            return False
        if folder == self.later:
            return self._unlearn(sender, folder, source, bootstrap=not overwrite)
        if overwrite:
            handled = self._learn_subject(msg, folder, source)
            if handled is not None:
                return handled
        existing = self.store.get_rule(self.name, "sender", sender)
        if existing and not overwrite:
            return False
        if self._domain_folder(sender) == folder:
            # A domain rule already covers this; drop any exception for the sender.
            if existing:
                self.store.delete_rule(self.name, "sender", sender)
                log.info("[%s] Learned (%s): %s -> %s (domain rule)", self.name, source, sender, folder)
                if source == "trained":
                    self._refile[sender] = folder
                return True
            return False
        changed = self.store.set_rule(self.name, "sender", sender, folder, source)
        if changed:
            log.info("[%s] Learned (%s): %s -> %s", self.name, source, sender, folder)
            self.store.log_event(self.name, db.LEARNED, sender, folder, source, subject=msg.subject)
            if source == "trained":
                self._refile[sender] = folder
        if folder != self.account.inbox:
            changed = self._promote_domain(sender.rsplit("@", 1)[1], folder, source) or changed
        return changed

    def _learn_subject(self, msg: Message, folder: str, source: str) -> bool | None:
        """One sender, two folders: learn the subject instead of moving the whole sender.

        Returns None when an ordinary sender rule should be learned instead.
        """
        sender = msg.sender
        current = self.sender_subject_rule(sender, msg.subject)
        default = self.folder_for(sender)
        if current:
            if current.folder == folder:
                return False
            if folder == default:
                self.store.delete_rule(self.name, current.kind, current.value)
                log.info("[%s] Learned (%s): %s back to its usual %s", self.name, source, current.value, folder)
                self.store.log_event(self.name, db.LEARNED, sender, folder, f"{source}, subject rule removed", subject=msg.subject)
                return True
            self.store.set_rule(self.name, current.kind, current.value, folder, source)
            log.info("[%s] Learned (%s): %s -> %s", self.name, source, current.value, folder)
            self.store.log_event(self.name, db.LEARNED, sender, folder, f'{source}, subject "{current.value.split("|", 1)[1]}"', subject=msg.subject)
            return True
        if not default or default == folder or default in (self.blackhole, self.trash):
            return None
        text = subjects.pattern(msg.subject)
        if not text or not self._still_has_mail_from(default, sender):
            return None  # nothing of theirs is left in the old folder: move the sender
        same = [r for r in self.store.sender_subject_rules(self.name, sender) if r.folder == folder]
        if len(same) + 1 >= SUBJECT_FLIP:
            # Most of this sender's mail goes to the new folder now: move the sender instead.
            for rule in same:
                self.store.delete_rule(self.name, rule.kind, rule.value)
            log.info("[%s] %s now usually goes to %s; replacing its subject rules", self.name, sender, folder)
            return None
        value = f"{sender}|{text}"
        self.store.set_rule(self.name, "sender_subject", value, folder, source)
        log.info("[%s] Learned (%s): %s with subject like \"%s\" -> %s (others stay in %s)",
                 self.name, source, sender, text, folder, default)
        self.store.log_event(self.name, db.LEARNED, sender, folder, f'{source}, subject "{text}"', subject=msg.subject)
        return True

    def _still_has_mail_from(self, folder: str, sender: str) -> bool:
        return bool(self.mailbox.fetch_from(folder, sender))

    def _unlearn(self, sender: str, later: str, source: str, bootstrap: bool) -> bool:
        """Moving mail into the fallback folder means "no rule": drop the sender's rule."""
        if bootstrap:
            return False
        changed = self.store.delete_rule(self.name, "sender", sender)
        domain_folder = self._domain_folder(sender)
        if domain_folder and domain_folder != later:
            # A domain rule would still file it elsewhere; only an exception can stop that.
            changed = self.store.set_rule(self.name, "sender", sender, later, source) or changed
        if changed:
            log.info("[%s] Moved to %s: %s no longer has a rule of its own", self.name, later, sender)
            self.store.log_event(self.name, db.LEARNED, sender, later, f"{source}, rule removed")
        return changed

    def forget_learned_later_rules(self) -> None:
        """Once: remove rules that earlier versions learned from the fallback folder."""
        later = self.later
        if not later or self.store.get_setting(self.name, "later_rules_cleaned"):
            return
        removed = 0
        for rule in self.store.list_rules(self.name, later):
            if rule.source in ("bootstrap", "trained") or rule.source.startswith(("bootstrap,", "trained,")):
                removed += self.store.delete_rule(self.name, rule.kind, rule.value)
        self.store.delete_ai_samples(self.name, later)
        self.store.set_setting(self.name, "later_rules_cleaned", utc_iso(self.clock()))
        if removed:
            log.info("[%s] Removed %d learned rule(s) for %s: it is the fallback folder now", self.name, removed, later)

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
            self._note_replies(messages)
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
            self._ai_learn(folder, user_moved, "trained")
            if folder == self.blackhole and user_moved:
                self._handle_blackhole(folder, user_moved, report)
            self._commit(folder, messages)

    def _mark_read(self, folder: str, messages: list[Message]) -> None:
        """Black-holed mail is marked as read, so it never shows up as unread."""
        unread = [m.uid for m in messages if not m.seen]
        if unread and not self.dry_run:
            self.mailbox.mark_seen(folder, unread)

    def _handle_blackhole(self, folder: str, messages: list[Message], report: CycleReport) -> None:
        """Mark the messages read, unsubscribe from each newly black-holed sender, then trash them."""
        self._mark_read(folder, messages)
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

        trash = self.trash
        if trash and not self.dry_run and self.setting("blackhole_grace_days") == 0:
            self.mailbox.move(folder, [m.uid for m in messages], trash)
            for msg in messages:
                if msg.message_id:
                    self.store.record_filed(self.name, msg.message_id, msg.sender, trash)

    def decide(self, msg: Message, text: str = "") -> tuple[str | None, str, str]:
        """Where a new inbox message should go: (folder or None, reason, event action)."""
        inbox = self.account.inbox
        rule = self.sender_subject_rule(msg.sender, msg.subject)
        if rule:
            text = rule.value.split("|", 1)[1]
            if rule.folder == inbox:
                return None, f'subject like "{text}"', ""
            return rule.folder, f'subject like "{text}"', db.TRASHED if rule.folder == self.blackhole else db.MOVED
        rule = self.subject_rule(msg.subject)
        if rule:
            if rule.folder == inbox:
                return None, f'subject has "{rule.value}"', ""
            return rule.folder, f'subject has "{rule.value}"', db.MOVED
        rule_folder = self.folder_for(msg.sender)
        if rule_folder and rule_folder != inbox:
            return rule_folder, "", db.TRASHED if rule_folder == self.blackhole else db.MOVED
        if self.setting("auto_replies") and is_auto_reply(msg):
            later = self._leaf_folder(LATER_NAME)
            if later:
                return later, "automatic reply", db.AUTO_REPLY
        if (
            self.cc_folder and self.setting("cc_folder")
            and self.own_addresses & set(msg.cc) and not self.own_addresses & set(msg.to)
        ):
            return self.cc_folder, "you were on CC", db.CC_SORTED
        if rule_folder == inbox:
            return None, "", ""
        if self.setting("content_categories") and self._stranger(msg):
            if classifier.is_receipt(msg.subject, text) and self._leaf_folder(BULK_NAME):
                return self._leaf_folder(BULK_NAME), "receipt or invoice", db.AUTO_SORTED
            if self._leaf_folder(NEWS_NAME) and classifier.is_newsletter(
                msg.subject, text, msg.list_unsubscribe, msg.list_id, msg.precedence
            ):
                return self._leaf_folder(NEWS_NAME), "newsletter", db.AUTO_SORTED
        if self._ai_applies(msg):
            pred = self.ai_predict(msg, text)
            if pred:
                pct = min(99, round(pred.confidence * 100))
                who = "LLM" if pred.source == "ollama" else "AI"
                if self.ai_mode() == "on" and pct >= self.setting("ai_confidence"):
                    if pred.folder == inbox:
                        return None, f"{who} {pct}% sure it belongs in the inbox", ""
                    return pred.folder, f"{who} {pct}% sure", db.AI_SORTED
                if self.ai_mode() == "suggest":
                    self.store.log_event(
                        self.name, db.AI_GUESS, msg.sender, pred.folder,
                        f"{who} {pct}% sure" + ("" if pct >= self.setting("ai_confidence") else ", below the threshold"),
                        subject=msg.subject,
                    )
        folder, reason = self.classify_unknown(msg)
        return folder, reason, db.AUTO_SORTED

    def allowed_target(self, folder: str) -> bool:
        return self.allowed(folder) or folder == self.cc_folder

    def sort_inbox(self, report: CycleReport) -> None:
        inbox = self.account.inbox
        messages, _ = self._new_messages(inbox, bootstrap_limit=None)
        self._note_replies(messages)
        texts: dict[int, str] = {}
        if messages and (self.ai_mode() != "off" or self.setting("content_categories")):
            texts = self.mailbox.fetch_text(inbox, [m.uid for m in messages])
        to_move: dict[str, list[tuple[Message, str, str]]] = defaultdict(list)
        replies = [m for m in messages if self._is_assp_reply(m)]
        if replies:
            self._handle_assp_replies(inbox, replies)
        attach_opts = self.attachments.options(self.name) if self.attachments else None
        if attach_opts and not attach_opts.enabled:
            attach_opts = None
        for msg in messages:
            if msg in replies:
                continue
            filed_to = self.store.get_filed_folder(self.name, msg.message_id) if msg.message_id else None
            if filed_to == inbox:
                # Put here by us (back from snooze, or the Digest): leave it alone.
                self.store.forget_filed(self.name, msg.message_id)
                continue
            if filed_to and filed_to == self.archive:
                # Taken back out of the archive: don't treat it as a correction.
                self.store.add_archive_exempt(self.name, msg.message_id)
                self.store.forget_filed(self.name, msg.message_id)
                log.info("[%s] %s moved back to the inbox from %s", self.name, msg.sender, filed_to)
                continue
            if filed_to:
                # The user moved something we filed back to the inbox: retrain.
                log.info("[%s] %s moved back to the inbox from %s", self.name, msg.sender, filed_to)
                self._learn(msg, inbox, "trained")
                self._ai_learn(inbox, [msg], "trained")
                self.store.forget_filed(self.name, msg.message_id)
                self.store.log_event(self.name, db.MOVED_BACK, msg.sender, filed_to, subject=msg.subject)
                report.moved_back += 1
                continue
            if attach_opts and msg.size >= attach_opts.min_bytes and self._save_attachments(inbox, msg, attach_opts):
                continue  # replaced by a copy with links; that copy is sorted next cycle
            text = texts.get(msg.uid, "")
            folder, reason, action = self.decide(msg, text)
            if self.ai_mode() != "off" and msg.uid in texts:
                self._ai_observe(msg, text, folder, action)
            if not folder or folder == inbox:
                continue
            if not self.allowed_target(folder):
                self._warn_once(f"Not filing into {folder!r}: it is not an @-folder on the server")
                continue
            to_move[folder].append((msg, reason, action))

        for folder, batch in to_move.items():
            dest = self.destination(folder)
            for msg, reason, _ in batch:
                log.info(
                    "[%s] %s %s -> %s%s: %s",
                    self.name, "Would move" if self.dry_run else "Moving",
                    msg.sender, dest, f" ({reason})" if reason else "", msg.subject[:80],
                )
            if self.dry_run:
                continue
            if folder == self.blackhole:
                self._mark_read(inbox, [m for m, _, _ in batch])
            self.mailbox.move(inbox, [m.uid for m, _, _ in batch], dest)
            for msg, reason, action in batch:
                if msg.message_id:
                    self.store.record_filed(self.name, msg.message_id, msg.sender, dest)
                self.store.log_event(self.name, action, msg.sender, folder, reason, subject=msg.subject)
                if action != db.TRASHED:
                    self.store.add_digest_item(self.name, folder, msg.sender, msg.subject, reason)
            report.moved[folder] += len(batch)
        self._commit(inbox, messages)

    def _save_attachments(self, folder: str, msg: Message, opts) -> bool:
        """Upload large attachments and swap the message for a copy with links. True if swapped."""
        raw = self.mailbox.fetch_raw(folder, [msg.uid]).get(msg.uid)
        if not raw:
            return False
        parsed, found = attach_mod.large_attachments(raw, opts.min_bytes)
        if not found:
            return False
        provider_name = cloud.PROVIDERS.get(opts.provider, opts.provider)
        path = attach_mod.folder_path(opts.root, opts.levels, msg.sender, msg.subject, msg.date)
        where = "/".join(path)
        names = ", ".join(f.filename for f in found)
        if self.dry_run:
            log.info("[%s] Would save %s from %s to %s: %s", self.name, names, msg.sender, provider_name, where)
            return False
        saved = []
        try:
            drive = self.attachments.drive(self.name, opts.provider)
            for found_one in found:
                _, link = drive.upload(path, attach_mod.clean(found_one.filename, 120), found_one.data, found_one.mime)
                saved.append((found_one, link, where))
            drive.save_cache()
        except cloud.CloudError as exc:
            log.warning("[%s] Could not save attachments of %s to %s: %s", self.name, msg.sender, provider_name, exc)
            self.store.log_event(self.name, db.ATTACHMENT_FAILED, msg.sender, provider_name, str(exc)[:300],
                                 subject=msg.subject)
            if saved:
                log.warning("[%s] %d of %d attachment(s) were uploaded; the email is left as it was",
                            self.name, len(saved), len(found))
            return False
        new = attach_mod.replace_with_links(parsed, saved, provider_name)
        self.mailbox.append(folder, new, seen=msg.seen, date=msg.date)
        # Keep the original in the server's Trash, even when the black hole doesn't use it.
        finder = getattr(self.mailbox, "find_trash_folder", None)
        trash = self.trash or (finder() if finder else None)
        if trash and trash != folder:
            self.mailbox.move(folder, [msg.uid], trash)
        else:
            self.mailbox.delete(folder, [msg.uid])
        for found_one, link, _ in saved:
            self.store.record_attachment(self.name, msg.message_id, msg.sender, msg.subject, found_one.filename,
                                         len(found_one.data), opts.provider, where, link)
            self.store.log_event(self.name, db.ATTACHMENT, msg.sender, provider_name,
                                 f"{found_one.filename} ({attach_mod.human_size(len(found_one.data))}) in {where}: {link}",
                                 subject=msg.subject)
        log.info("[%s] Saved %s from %s to %s (%s); the email now links to it",
                 self.name, names, msg.sender, provider_name, where)
        return True

    def refile_trained(self, report: CycleReport) -> None:
        """After you train a sender, move their other mail into the new folder too.

        Looks in the inbox and the @-folders the sorter uses (not the black hole,
        the archive or special folders). Mail that another rule (a subject rule)
        sends somewhere else stays where it is.
        """
        pending, self._refile = self._refile, {}
        if not pending or not self.setting("refile_on_training"):
            return
        inbox = self.account.inbox
        for sender, folder in pending.items():
            if self.folder_for(sender) != folder or not self.allowed(folder):
                continue  # retrained again since, or the folder is gone
            for source in [inbox] + self.folders:
                if source in (folder, self.blackhole):
                    continue
                batch = []
                for msg in self.mailbox.fetch_from(source, sender):
                    rule = self.sender_subject_rule(sender, msg.subject) or self.subject_rule(msg.subject)
                    if rule and rule.folder != folder:
                        continue  # follows another rule
                    batch.append(msg)
                if not batch:
                    continue
                dest = self.destination(folder)
                log.info(
                    "[%s] %s %d other message(s) from %s from %s to %s (just trained)",
                    self.name, "Would move" if self.dry_run else "Moving", len(batch), sender, source, dest,
                )
                if self.dry_run:
                    continue
                if folder == self.blackhole:
                    self._mark_read(source, batch)
                self.mailbox.move(source, [m.uid for m in batch], dest)
                for msg in batch:
                    if msg.message_id:
                        self.store.record_filed(self.name, msg.message_id, sender, dest)
                    self.store.log_event(self.name, db.MOVED, sender, folder, f"trained, moved from {source}", subject=msg.subject)
                report.moved[folder] += len(batch)

    def delete_old_mail(self, report: CycleReport, today: dt.date | None = None) -> None:
        """Delete mail older than each @-folder's delete-after days (to the trash when there is one)."""
        limits = self.store.folder_delete(self.name)
        if not limits:
            return
        today = today or dt.date.today()
        trash = self.trash
        for folder in self.folders + ([self.archive] if self.archive and self.archive not in self.folders else []):
            days = limits.get(folder)
            if not days or folder == trash:
                continue
            batch = self.mailbox.fetch_before(folder, today - dt.timedelta(days=days))
            if not batch:
                continue
            where = f"to {trash}" if trash else "for good"
            log.info(
                "[%s] %s %d message(s) older than %d days from %s %s",
                self.name, "Would delete" if self.dry_run else "Deleting", len(batch), days, folder, where,
            )
            for msg in batch[:ARCHIVE_BATCH_LOG]:
                when = msg.date.date() if msg.date else "?"
                log.info("[%s]   %s %s: %s", self.name, when, msg.sender, msg.subject[:60])
            if self.dry_run:
                continue
            uids = [m.uid for m in batch]
            if trash:
                self.mailbox.move(folder, uids, trash)
            else:
                self.mailbox.delete(folder, uids)
            for msg in batch:
                if msg.message_id:
                    if trash:
                        self.store.record_filed(self.name, msg.message_id, msg.sender, trash)
                    else:
                        self.store.forget_filed(self.name, msg.message_id)
                self.store.log_event(self.name, db.DELETED, msg.sender, folder, f"older than {days} days", subject=msg.subject)
            report.deleted += len(batch)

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
        deleting = self.store.folder_delete(self.name)
        for folder in self.folders:
            days = expiry.get(folder)
            if not days or folder in deleting:
                continue  # a folder either archives or deletes old mail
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
                self.store.log_event(self.name, db.ARCHIVED, msg.sender, self.archive, f"expired from {folder}", subject=msg.subject)
            report.archived += len(batch)

    # --- local AI model --------------------------------------------------

    def ai_mode(self) -> str:
        return self.setting("ai_mode")

    def ai_classes(self) -> list[str]:
        """Folders the model may learn and pick: the inbox and the ordinary @-folders."""
        return [self.account.inbox] + [f for f in self.folders if f not in (self.blackhole, self.later)]

    def _stranger(self, msg: Message) -> bool:
        """Not you and not someone you've written to (their mail stays in the inbox)."""
        if not msg.sender or msg.sender in self.own_addresses:
            return False
        return not self.store.is_contact(self.name, msg.sender)

    def _ai_applies(self, msg: Message) -> bool:
        return self.ai_mode() != "off" and self._stranger(msg)

    def _tokens(self, msg: Message, text: str) -> list[str]:
        return classifier.features(msg.subject, text, msg.sender, is_bulk(msg))

    def ai_model(self) -> classifier.Model:
        size = sum(self.store.ai_sample_counts(self.name).values())
        if self._ai_model is None or size != self._ai_size:
            self._ai_model = classifier.Model(self.store.ai_samples(self.name))
            self._ai_size = size
        return self._ai_model

    def ai_predict(self, msg: Message, text: str) -> classifier.Prediction | None:
        classes = self.ai_classes()
        model = self.ai_model()
        pred = model.predict(self._tokens(msg, text))
        if pred and pred.folder not in classes:
            pred = None
        sure = pred and pred.confidence * 100 >= self.setting("ai_confidence")
        if not sure and self.llm and self.setting("ollama"):
            hints = {c: model.top_words(c) for c in classes}
            second = self.llm.classify(classes, msg.sender, msg.subject, text, hints)
            if second and (not pred or second.confidence > pred.confidence):
                return second
        return pred

    def _ai_learn(self, folder: str, messages: list[Message], source: str) -> None:
        """Remember the text of messages you filed yourself, as examples for the model."""
        if self.ai_mode() == "off" or not messages or folder not in self.ai_classes():
            return
        todo = [m for m in messages if m.message_id and not self.store.relabel_ai_sample(self.name, m.message_id, folder)]
        if not todo:
            return
        try:
            texts = self.mailbox.fetch_text(folder, [m.uid for m in todo])
        except Exception as exc:
            log.warning("[%s] Could not read message text in %s: %s", self.name, folder, exc)
            return
        for msg in todo:
            self.store.add_ai_sample(self.name, msg.message_id, folder, self._tokens(msg, texts.get(msg.uid, "")), source)

    def _ai_observe(self, msg: Message, text: str, folder: str | None, action: str) -> None:
        """Sender rules you trained and contacts' mail are good examples too."""
        inbox = self.account.inbox
        if action == db.MOVED and folder and folder != self.blackhole:
            label, source = folder, "rule"
        elif folder is None and self.store.is_contact(self.name, msg.sender):
            label, source = inbox, "contact"
        elif folder is None and self.folder_for(msg.sender) == inbox:
            label, source = inbox, "rule"
        else:
            return
        if label in self.ai_classes():
            self.store.add_ai_sample(self.name, msg.message_id, label, self._tokens(msg, text), source)

    def seed_ai(self) -> None:
        """Read examples from one folder per cycle until every folder has been seen."""
        if self.ai_mode() == "off":
            return
        for folder in self.ai_classes():
            key = f"ai_seeded:{folder}"
            if self.store.get_setting(self.name, key):
                continue
            messages = self.mailbox.fetch_after(folder, 0, limit=AI_SEED_PER_FOLDER)
            texts = self.mailbox.fetch_text(folder, [m.uid for m in messages])
            for msg in messages:
                self.store.add_ai_sample(self.name, msg.message_id, folder, self._tokens(msg, texts.get(msg.uid, "")), "seed")
            self.store.set_setting(self.name, key, utc_iso(self.clock()))
            log.info("[%s] AI model: read %d examples from %s", self.name, len(messages), folder)
            return

    # --- ASSP spam reports -------------------------------------------------

    ASSP_RETRY_SECONDS = 600
    ASSP_MAX_ATTEMPTS = 20

    def _send(self, message) -> None:
        if self.mailer:
            self.mailer(message)
            return
        if not self.account.smtp:
            raise RuntimeError("no SMTP server set for this account")
        from .unsubscribe import smtp_send
        smtp_send(self.account.smtp, message)

    def report_to_assp(self, report: CycleReport) -> None:
        """Report what you moved into the spam folders, then clean up."""
        cfg = self.account.assp
        if not cfg:
            return
        for kind, folder in ((assp_mod.SPAM, self.spam_folder), (assp_mod.HAM, self.ham_folder)):
            if not folder:
                continue
            messages = self.mailbox.fetch_after(folder, 0)
            if not messages:
                continue
            now = dt.datetime.now(dt.timezone.utc).timestamp()
            todo = []
            for msg in messages:
                key = msg.message_id or f"<uid-{msg.uid}@{folder}>"
                prev = self.store.assp_report(self.name, key, kind)
                if prev and prev["status"] == "sent":
                    todo.append((msg, key, True))  # reported earlier, cleanup didn't happen yet
                elif prev and (prev["attempts"] >= self.ASSP_MAX_ATTEMPTS
                               or now - int(prev["ts"] or 0) < self.ASSP_RETRY_SECONDS * min(prev["attempts"], 6)):
                    continue
                else:
                    todo.append((msg, key, False))
            if not todo:
                continue
            if self.dry_run:
                for msg, _, _ in todo:
                    log.info("[%s] Would report %s to ASSP as %s", self.name, msg.sender, kind)
                continue
            raw = self.mailbox.fetch_raw(folder, [m.uid for m, _, done in todo if not done])
            reported = []
            for msg, key, done in todo:
                if not done:
                    to_addr = cfg.spam_address if kind == assp_mod.SPAM else cfg.ham_address
                    if msg.uid not in raw:
                        continue
                    try:
                        message, report_id = assp_mod.build_report(raw[msg.uid], self.own_address or self.account.username,
                                                                   to_addr, kind)
                        self._send(message)
                    except Exception as exc:
                        detail = f"{type(exc).__name__}: {exc}"
                        self.store.record_assp_report(self.name, key, kind, False, detail)
                        self.store.log_event(self.name, db.ASSP_FAILED, msg.sender, folder, detail[:200], subject=msg.subject)
                        log.warning("[%s] Could not report %s to ASSP: %s", self.name, msg.sender, detail)
                        continue
                    self.store.record_assp_report(self.name, key, kind, True, f"sent to {to_addr}", report_id)
                    self.store.log_event(self.name, db.ASSP_SPAM if kind == assp_mod.SPAM else db.ASSP_HAM,
                                         msg.sender, folder, "", subject=msg.subject)
                    log.info("[%s] Reported %s to ASSP as %s: %s", self.name, msg.sender, kind, msg.subject[:60])
                reported.append(msg)
            if not reported:
                continue
            if kind == assp_mod.SPAM:
                self.mailbox.delete(folder, [m.uid for m in reported])
            else:
                self._file_not_spam(folder, reported, report)

    def _file_not_spam(self, folder: str, messages: list[Message], report: CycleReport) -> None:
        """Not spam after all: file it the way new inbox mail would be."""
        inbox = self.account.inbox
        texts = self.mailbox.fetch_text(folder, [m.uid for m in messages])
        by_dest: dict[str, list[Message]] = defaultdict(list)
        for msg in messages:
            dest, reason, _ = self.decide(msg, texts.get(msg.uid, ""))
            if not dest or not (self.allowed_target(dest) or dest == inbox):
                dest = inbox
            by_dest[self.destination(dest)].append(msg)
        for dest, batch in by_dest.items():
            self.mailbox.move(folder, [m.uid for m in batch], dest)
            for msg in batch:
                if msg.message_id:
                    self.store.record_filed(self.name, msg.message_id, msg.sender, dest)
                log.info("[%s] Not spam, filed %s -> %s", self.name, msg.sender, dest)
            report.moved[dest] += len(batch)

    def _is_assp_reply(self, msg: Message) -> bool:
        cfg = self.account.assp
        if not cfg or not msg.sender:
            return False
        # ASSP answers from its EmailFrom address, "spammaster" at your domain by default.
        # A full address must match exactly; a bare name matches that account at any domain.
        expected = (cfg.reply_from or assp_mod.DEFAULT_REPLY_FROM).lower()
        if msg.sender == expected or ("@" not in expected and msg.sender.split("@", 1)[0] == expected):
            return True
        domains = {a.rsplit("@", 1)[-1].lower() for a in (cfg.spam_address, cfg.ham_address)}
        if msg.sender.rsplit("@", 1)[-1] in domains:
            return True
        return self.store.is_assp_report_id(self.name, [msg.in_reply_to, *message_ids(msg.references)])

    def _handle_assp_replies(self, inbox: str, replies: list[Message]) -> None:
        texts = self.mailbox.fetch_text(inbox, [m.uid for m in replies])
        for msg in replies:
            text = " ".join(texts.get(msg.uid, "").split())
            log.info("[%s] ASSP replied: %s | %s", self.name, msg.subject[:80], text[:200])
            self.store.log_event(self.name, db.ASSP_REPLY, msg.sender, inbox, text[:300], subject=msg.subject)
        if self.account.assp.remove_replies and not self.dry_run:
            self.mailbox.delete(inbox, [m.uid for m in replies])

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
            # Newsletters only reach @SaneNews through a rule; without one they wait in @SaneLater.
            return self.later, "bulk mail"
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
        self._track_sent(messages)
        if bootstrap:
            self._seed_replies()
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

    # --- black hole grace period ------------------------------------------

    def expire_blackhole(self) -> None:
        trash, grace = self.trash, self.setting("blackhole_grace_days")
        if not (self.blackhole and trash and grace):
            return
        cutoff = self.clock().date() - dt.timedelta(days=grace)
        batch = self.mailbox.fetch_before(self.blackhole, cutoff)
        if not batch:
            return
        log.info(
            "[%s] %s %d black-holed message(s) older than %d days to %s",
            self.name, "Would move" if self.dry_run else "Moving", len(batch), grace, trash,
        )
        if self.dry_run:
            return
        self.mailbox.move(self.blackhole, [m.uid for m in batch], trash)
        for msg in batch:
            if msg.message_id:
                self.store.record_filed(self.name, msg.message_id, msg.sender, trash)

    # --- snooze --------------------------------------------------------------

    def scan_snooze_folders(self) -> None:
        now = self.clock()
        for folder, leaf in self.snooze_folders.items():
            messages, bootstrap = self._new_messages(folder, bootstrap_limit=1000)
            for msg in messages:
                if not msg.message_id:
                    continue
                due = snooze_until(leaf, now, self.setting("morning_hour"))
                self.store.snooze(self.name, msg.message_id, folder, utc_iso(due), msg.sender, msg.subject)
                log.info("[%s] Snoozed until %s: %s %s", self.name, due.strftime("%a %d %b %H:%M"), msg.sender, msg.subject[:60])
            if not bootstrap:
                self._commit(folder, messages)

    def wake_snoozed(self, report: CycleReport) -> None:
        due = self.store.due_snoozes(self.name, utc_iso(self.clock()))
        by_folder: dict[str, list[dict]] = defaultdict(list)
        for item in due:
            by_folder[item["folder"]].append(item)
        inbox = self.account.inbox
        for folder, items in by_folder.items():
            try:
                present = {m.message_id: m for m in self.mailbox.fetch_after(folder, 0)}
            except Exception as exc:  # the folder may have been deleted
                log.warning("[%s] Can't read snooze folder %s: %s", self.name, folder, exc)
                present = {}
            back = [present[i["message_id"]] for i in items if i["message_id"] in present]
            for msg in back:
                log.info(
                    "[%s] %s from %s to the inbox: %s %s", self.name,
                    "Would bring back" if self.dry_run else "Bringing back", folder, msg.sender, msg.subject[:60],
                )
            if back and not self.dry_run:
                uids = [m.uid for m in back]
                self.mailbox.mark_unseen(folder, uids)
                self.mailbox.move(folder, uids, inbox)
                for msg in back:
                    self.store.record_filed(self.name, msg.message_id, msg.sender, inbox)
                    self.store.log_event(self.name, db.SNOOZE_RETURNED, msg.sender, folder, subject=msg.subject)
                report.moved[inbox] += len(back)
            for item in items:
                self.store.unsnooze(self.name, item["message_id"])

    # --- sent mail without a reply -----------------------------------------------

    def _note_replies(self, messages: list[Message]) -> None:
        ids = set()
        for msg in messages:
            ids.update(message_ids(msg.in_reply_to))
            ids.update(message_ids(msg.references))
        if ids:
            self.store.mark_replied(self.name, ids)

    def _track_sent(self, messages: list[Message]) -> None:
        window = self.clock() - dt.timedelta(days=NO_REPLY_WINDOW_DAYS)
        for msg in messages:
            others = [a for a in msg.to + msg.cc if a not in self.own_addresses]
            if not msg.message_id or not others or not msg.date:
                continue
            sent = msg.date if msg.date.tzinfo else msg.date.replace(tzinfo=dt.timezone.utc)
            if sent < window:
                continue
            self.store.track_sent(self.name, msg.message_id, utc_iso(sent), ", ".join(others), msg.subject, msg.uid)

    def _seed_replies(self) -> None:
        """On first start, look for replies already received in the last weeks."""
        since = (self.clock() - dt.timedelta(days=NO_REPLY_WINDOW_DAYS)).date()
        for folder in [self.account.inbox, *self.folders]:
            try:
                self._note_replies(self.mailbox.fetch_since(folder, since))
            except Exception as exc:
                log.debug("[%s] Couldn't scan %s for replies: %s", self.name, folder, exc)

    def update_no_replies(self) -> None:
        now = self.clock()
        older = utc_iso(now - dt.timedelta(days=self.setting("no_reply_days")))
        newer = utc_iso(now - dt.timedelta(days=NO_REPLY_WINDOW_DAYS))
        self.store.prune_sent_tracking(self.name, utc_iso(now - dt.timedelta(days=60)))
        if not (self.noreplies and self.sent) or self.dry_run:
            return
        waiting = [i for i in self.store.awaiting_reply(self.name, older, newer) if i["in_folder"] == 0]
        if waiting:
            self.mailbox.copy(self.sent, [i["sent_uid"] for i in waiting if i["sent_uid"]], self.noreplies)
            self.store.set_in_folder(self.name, [i["message_id"] for i in waiting], 1)
            log.info("[%s] %d sent message(s) without a reply copied to %s", self.name, len(waiting), self.noreplies)
        done = self.store.no_reply_folder_cleanup(self.name, newer)
        if done:
            present = {m.message_id: m.uid for m in self.mailbox.fetch_after(self.noreplies, 0)}
            self.mailbox.delete(self.noreplies, [present[i] for i in done if i in present])
            self.store.set_in_folder(self.name, done, 2)

    # --- Daily Digest ------------------------------------------------------

    def maybe_send_digest(self) -> None:
        if self.dry_run or not self.setting("digest_enabled"):
            return
        now = self.clock()
        if now.hour < self.setting("digest_hour"):
            return
        today = now.date().isoformat()
        if self.store.get_setting(self.name, "digest_last_date") == today:
            return
        self.store.set_setting(self.name, "digest_last_date", today)
        items = self.store.take_digest_items(self.name)
        if not items:
            return
        message, message_id = build_digest(items, self.own_address or "inbox-sorter@localhost", now, self.web_url)
        self.mailbox.append(self.account.inbox, message, seen=False)
        self.store.record_filed(self.name, message_id, self.own_address, self.account.inbox)
        log.info("[%s] Digest with %d message(s) put in the inbox", self.name, len(items))

    # --- jobs from the web UI (Deep Clean) -----------------------------------

    def run_jobs(self) -> None:
        for job in self.store.pending_jobs(self.name):
            try:
                result = self._run_job(job["kind"], job["payload"])
                self.store.finish_job(job["id"], "done", result)
                log.info("[%s] %s: %s", self.name, job["kind"], result)
            except Exception as exc:
                self.store.finish_job(job["id"], "failed", f"{type(exc).__name__}: {exc}")
                log.exception("[%s] Job %s failed", self.name, job["kind"])

    def _run_job(self, kind: str, payload: dict) -> str:
        inbox = self.account.inbox
        if kind == "deepclean_scan":
            messages = self.mailbox.fetch_after(inbox, 0)
            stats: dict[str, dict] = {}
            for msg in messages:
                if not msg.sender:
                    continue
                row = stats.setdefault(msg.sender, {"sender": msg.sender, "count": 0, "unread": 0, "latest": "", "bulk": 0})
                row["count"] += 1
                row["unread"] += 0 if msg.seen else 1
                if msg.date and msg.date.isoformat() > row["latest"]:
                    row["latest"] = msg.date.isoformat()
                row["bulk"] |= int(is_bulk(msg))
            self.store.set_deepclean(self.name, list(stats.values()))
            self.store.set_setting(self.name, "deepclean_at", utc_iso(self.clock()))
            return f"{len(messages)} messages from {len(stats)} senders in the inbox"
        if kind == "deepclean_move":
            sender, folder = payload["sender"].lower(), payload["folder"]
            if not self.allowed(folder):
                return f"{folder} is not an @-folder"
            messages = self.mailbox.fetch_from(inbox, sender)
            if payload.get("rule"):
                self.store.set_rule(self.name, "sender", sender, folder, "manual")
                if folder == self.blackhole and messages and self.unsubscriber and self.account.unsubscribe:
                    if not self.store.has_unsubscribed(self.name, sender):
                        res = self.unsubscriber(messages[-1])
                        self.store.record_unsubscribe(self.name, sender, res.method, res.target, res.status, res.detail)
            if self.dry_run:
                return f"would move {len(messages)} messages from {sender} to {folder} (dry run)"
            dest = self.destination(folder)
            if folder == self.blackhole:
                self._mark_read(inbox, messages)
            self.mailbox.move(inbox, [m.uid for m in messages], dest)
            for msg in messages:
                if msg.message_id:
                    self.store.record_filed(self.name, msg.message_id, sender, dest)
                self.store.log_event(self.name, db.MOVED, sender, folder, "deep clean", subject=msg.subject)
            self.store.remove_deepclean_sender(self.name, sender)
            return f"moved {len(messages)} messages from {sender} to {dest}"
        return f"unknown job {kind}"

    def run_cycle(self) -> CycleReport:
        report = CycleReport()
        self.refresh_folders()
        self.forget_learned_later_rules()
        self.scan_sent()
        self.scan_training_folders(report)
        self.seed_ai()
        self.report_to_assp(report)
        self.scan_snooze_folders()
        self.wake_snoozed(report)
        self.sort_inbox(report)
        self.refile_trained(report)
        self.delete_old_mail(report)
        self.expire_folders(report)
        self.expire_blackhole()
        self.update_no_replies()
        self.run_jobs()
        self.maybe_send_digest()
        if (report.learned or report.total_moved or report.moved_back or report.unsubscribed
                or report.archived or report.deleted):
            log.info(
                "[%s] Cycle: learned %d, moved %d, moved back %d, unsubscribed %d, archived %d, deleted %d",
                self.name, report.learned, report.total_moved, report.moved_back,
                report.unsubscribed, report.archived, report.deleted,
            )
        return report


def build_digest(items: list[dict], address: str, now: dt.datetime, web_url: str = "") -> tuple[bytes, str]:
    """A Digest email listing what was filed out of the inbox, grouped by folder."""
    from email.message import EmailMessage
    from email.utils import format_datetime, make_msgid

    by_folder: dict[str, list[dict]] = defaultdict(list)
    for item in items:
        by_folder[item["folder"]].append(item)
    counts = Counter({f: len(v) for f, v in by_folder.items()})

    lines = [f"{len(items)} message(s) were filed out of your inbox since the last Digest.", ""]
    parts = [
        '<div style="font-family:system-ui,-apple-system,Segoe UI,sans-serif;font-size:14px;color:#191919">',
        f"<p>{len(items)} message(s) were filed out of your inbox since the last Digest.</p>",
    ]
    for folder, _ in counts.most_common():
        rows = by_folder[folder]
        lines.append(f"{folder} ({len(rows)})")
        parts.append(f'<h3 style="margin:16px 0 4px">{html.escape(folder)} ({len(rows)})</h3>')
        parts.append('<table style="border-collapse:collapse;width:100%">')
        for row in rows:
            reason = f" ({row['reason']})" if row["reason"] else ""
            lines.append(f"  {row['sender']}: {row['subject']}{reason}")
            parts.append(
                '<tr><td style="padding:2px 12px 2px 0;color:#666;white-space:nowrap">'
                f"{html.escape(row['sender'])}</td><td style=\"padding:2px 0\">{html.escape(row['subject'] or '(no subject)')}"
                f'<span style="color:#999">{html.escape(reason)}</span></td></tr>'
            )
        parts.append("</table>")
        lines.append("")
    if web_url:
        lines.append(f"Rules and settings: {web_url}")
        parts.append(f'<p style="margin-top:16px"><a href="{html.escape(web_url)}">Open inbox-sorter</a> to change rules.</p>')
    lines.append("Move a message back to your inbox to keep that sender there.")
    parts.append('<p style="color:#666">Move a message back to your inbox to keep that sender there.</p></div>')

    msg = EmailMessage()
    message_id = make_msgid(domain="inbox-sorter.local")
    msg["From"] = f"inbox-sorter <{address}>"
    msg["To"] = address
    msg["Subject"] = f"Digest: {len(items)} message(s) filed out of your inbox"
    msg["Date"] = format_datetime(now)
    msg["Message-ID"] = message_id
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content("\n".join(lines))
    msg.add_alternative("".join(parts), subtype="html")
    return bytes(msg), message_id
