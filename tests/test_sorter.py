from __future__ import annotations

import pytest

from inbox_sorter.config import AccountConfig, ManualRule
from inbox_sorter.db import Store
from inbox_sorter.mailbox import Message
from inbox_sorter.sorter import Sorter, domain_candidates


class FakeMailbox:
    """An in-memory IMAP server: folders of messages with increasing UIDs."""

    def __init__(self, folders):
        self.uidvalidity = {f: 1 for f in folders}
        self.uidnext = {f: 1 for f in folders}
        self.folders = {f: {} for f in folders}
        self.moves = []
        self._n = 0

    def deliver(self, folder, sender, message_id=None):
        self._n += 1
        mid = message_id or f"<m{self._n}@test>"
        uid = self.uidnext[folder]
        self.uidnext[folder] += 1
        self.folders[folder][uid] = Message(uid, sender, mid, f"subject {self._n}")
        return uid

    def user_move(self, folder, uid, dest):
        msg = self.folders[folder].pop(uid)
        return self.deliver(dest, msg.sender, msg.message_id)

    def find(self, folder, sender):
        return [m for m in self.folders[folder].values() if m.sender == sender]

    # Mailbox protocol
    def folder_status(self, folder):
        return self.uidvalidity[folder], self.uidnext[folder]

    def fetch_after(self, folder, after_uid, limit=None):
        msgs = sorted((m for u, m in self.folders[folder].items() if u > after_uid), key=lambda m: m.uid)
        return msgs[-limit:] if limit else msgs

    def move(self, folder, uids, dest):
        self.moves.append((folder, list(uids), dest))
        for uid in uids:
            self.user_move(folder, uid, dest)

    def list_folders(self):
        return list(self.folders)

    def wait_for_changes(self, folder, timeout):
        pass

    def close(self):
        pass


LATER = "@SaneLater"
NEWS = "@SaneNews"


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


def make(store, mailbox=None, dry_run=False, rules=()):
    mailbox = mailbox or FakeMailbox(["INBOX", LATER, NEWS])
    account = AccountConfig(
        name="test", host="imap.test", username="u", password="p",
        training_folders=[LATER, NEWS], bootstrap_limit=100, rules=list(rules),
    )
    return Sorter(account, mailbox, store, dry_run), mailbox


def test_domain_candidates():
    assert domain_candidates("a@news.mail.example.com") == [
        "news.mail.example.com", "mail.example.com", "example.com",
    ]
    assert domain_candidates("") == []


def test_bootstrap_seeds_rules_from_existing_folders_and_leaves_inbox_alone(store):
    sorter, mb = make(store)
    mb.deliver(LATER, "promo@shop.com")
    mb.deliver(NEWS, "letter@news.com")
    mb.deliver("INBOX", "promo@shop.com")  # existing inbox mail is not touched

    report = sorter.run_cycle()

    assert report.learned == 2
    assert sorter.folder_for("promo@shop.com") == LATER
    assert sorter.folder_for("letter@news.com") == NEWS
    assert mb.moves == []


def test_bootstrap_newest_placement_wins(store):
    sorter, mb = make(store, FakeMailbox(["INBOX", LATER]))
    sorter.account.training_folders = [LATER]
    mb.deliver(LATER, "x@a.com")
    mb.deliver(LATER, "x@a.com")
    sorter.run_cycle()
    assert store.get_rule("test", "sender", "x@a.com").source == "bootstrap"


def test_new_mail_from_known_sender_is_moved(store):
    sorter, mb = make(store)
    mb.deliver(LATER, "promo@shop.com")
    sorter.run_cycle()

    mb.deliver("INBOX", "promo@shop.com")
    mb.deliver("INBOX", "friend@home.org")
    report = sorter.run_cycle()

    assert report.moved == {LATER: 1}
    assert mb.find(LATER, "promo@shop.com") and not mb.find("INBOX", "promo@shop.com")
    assert mb.find("INBOX", "friend@home.org")


def test_training_by_moving_into_a_folder(store):
    sorter, mb = make(store)
    sorter.run_cycle()  # initialise state
    uid = mb.deliver("INBOX", "noisy@list.org")
    sorter.run_cycle()
    assert mb.find("INBOX", "noisy@list.org")  # unknown sender stays

    mb.user_move("INBOX", uid, NEWS)
    report = sorter.run_cycle()
    assert report.learned == 1

    mb.deliver("INBOX", "noisy@list.org")
    sorter.run_cycle()
    assert len(mb.find(NEWS, "noisy@list.org")) == 2


def test_moving_back_to_inbox_retrains(store):
    sorter, mb = make(store)
    mb.deliver(LATER, "boss@work.com")
    sorter.run_cycle()
    mb.deliver("INBOX", "boss@work.com")
    sorter.run_cycle()
    (msg,) = mb.find(LATER, "boss@work.com")[-1:]

    mb.user_move(LATER, msg.uid, "INBOX")
    report = sorter.run_cycle()
    assert report.moved_back == 1
    assert sorter.folder_for("boss@work.com") == "INBOX"

    mb.deliver("INBOX", "boss@work.com")
    sorter.run_cycle()
    assert len(mb.find("INBOX", "boss@work.com")) == 2


def test_own_moves_do_not_count_as_training(store):
    sorter, mb = make(store)
    store.set_rule("test", "domain", "shop.com", LATER, "manual")
    sorter.run_cycle()
    mb.deliver("INBOX", "a@shop.com")
    sorter.run_cycle()  # moves it via the domain rule
    report = sorter.run_cycle()  # sees it arrive in @SaneLater
    assert report.learned == 0
    assert store.get_rule("test", "sender", "a@shop.com") is None


def test_moving_between_training_folders_retrains(store):
    sorter, mb = make(store)
    mb.deliver(LATER, "n@paper.com")
    sorter.run_cycle()
    mb.deliver("INBOX", "n@paper.com")
    sorter.run_cycle()
    msg = mb.find(LATER, "n@paper.com")[-1]
    mb.user_move(LATER, msg.uid, NEWS)
    sorter.run_cycle()
    assert sorter.folder_for("n@paper.com") == NEWS


def test_sender_rule_beats_domain_rule(store):
    sorter, mb = make(store)
    store.set_rule("test", "domain", "bank.com", LATER, "manual")
    store.set_rule("test", "sender", "alerts@bank.com", "INBOX", "manual")
    assert sorter.folder_for("alerts@bank.com") == "INBOX"
    assert sorter.folder_for("offers@mail.bank.com") == LATER


def test_dry_run_moves_nothing_but_still_learns(store):
    sorter, mb = make(store, dry_run=True)
    mb.deliver(LATER, "promo@shop.com")
    sorter.run_cycle()
    mb.deliver("INBOX", "promo@shop.com")
    report = sorter.run_cycle()
    assert mb.moves == [] and report.total_moved == 0
    assert sorter.folder_for("promo@shop.com") == LATER


def test_config_rules_are_applied(store):
    sorter, _ = make(store, rules=[ManualRule(folder=NEWS, domain="substack.com")])
    sorter.apply_config_rules()
    assert sorter.folder_for("writer@substack.com") == NEWS


def test_uidvalidity_change_resyncs_without_reprocessing(store):
    sorter, mb = make(store)
    sorter.run_cycle()
    mb.deliver("INBOX", "x@y.com")
    mb.uidvalidity["INBOX"] = 2
    store.set_rule("test", "sender", "x@y.com", LATER, "manual")
    report = sorter.run_cycle()
    assert report.total_moved == 0  # existing mail after a resync is left alone
