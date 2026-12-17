from __future__ import annotations

import datetime as dt

import pytest

from inbox_sorter.config import AccountConfig, ManualRule
from inbox_sorter.db import Store
from inbox_sorter.mailbox import Message
from inbox_sorter.sorter import Sorter, domain_candidates
from inbox_sorter.unsubscribe import Result


class FakeMailbox:
    """An in-memory IMAP server: folders of messages with increasing UIDs."""

    def __init__(self, folders):
        self.uidvalidity = {f: 1 for f in folders}
        self.uidnext = {f: 1 for f in folders}
        self.folders = {f: {} for f in folders}
        self.moves = []
        self._n = 0

    def deliver(self, folder, sender, message_id=None, unsub="", unsub_post="", date=None):
        self._n += 1
        mid = message_id or f"<m{self._n}@test>"
        uid = self.uidnext[folder]
        self.uidnext[folder] += 1
        date = date or dt.datetime(2026, 12, 17, 12, 0)
        self.folders[folder][uid] = Message(uid, sender, mid, f"subject {self._n}", unsub, unsub_post, date)
        return uid

    def user_move(self, folder, uid, dest):
        msg = self.folders[folder].pop(uid)
        return self.deliver(dest, msg.sender, msg.message_id, msg.list_unsubscribe, msg.list_unsubscribe_post, msg.date)

    def fetch_before(self, folder, before):
        return sorted((m for m in self.folders[folder].values() if m.date.date() < before), key=lambda m: m.uid)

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
        return [(f, "/") for f in self.folders]

    def find_sent_folder(self):
        return "Sent" if "Sent" in self.folders else None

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


BLACKHOLE = "@SaneBlackHole"
TRASH = "Trash"


def make(store, mailbox=None, dry_run=False, rules=(), unsubscriber=None, trash=TRASH, unknown="off"):
    mailbox = mailbox or FakeMailbox(["INBOX", LATER, NEWS, BLACKHOLE, TRASH])
    account = AccountConfig(
        name="test", host="imap.test", username="me@home.nl", password="p",
        bootstrap_limit=100, rules=list(rules),
        blackhole_folder=BLACKHOLE, trash_folder=trash, unknown_senders=unknown,
    )
    return Sorter(account, mailbox, store, dry_run, unsubscriber), mailbox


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
    sorter, mb = make(store, FakeMailbox(["INBOX", LATER, BLACKHOLE, TRASH]))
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


def test_two_senders_from_one_domain_become_a_domain_rule(store):
    sorter, mb = make(store)
    sorter.run_cycle()
    for sender in ("news@shop.com", "deals@shop.com"):
        uid = mb.deliver("INBOX", sender)
        sorter.run_cycle()
        mb.user_move("INBOX", uid, LATER)
        sorter.run_cycle()
    assert store.get_rule("test", "domain", "shop.com").folder == LATER
    assert store.sender_rules_for_domain("test", "shop.com") == []

    # A third sender from that domain is filed without any training.
    mb.deliver("INBOX", "orders@shop.com")
    sorter.run_cycle()
    assert mb.find(LATER, "orders@shop.com")

    # Moving one back to the inbox makes an exception for just that sender.
    msg = mb.find(LATER, "orders@shop.com")[0]
    mb.user_move(LATER, msg.uid, "INBOX")
    sorter.run_cycle()
    assert sorter.folder_for("orders@shop.com") == "INBOX"
    assert sorter.folder_for("other@shop.com") == LATER


def test_no_domain_rule_for_public_providers_or_split_folders(store):
    sorter, mb = make(store)
    mb.deliver(LATER, "anna@gmail.com")
    mb.deliver(LATER, "piet@gmail.com")
    mb.deliver(LATER, "a@split.com")
    mb.deliver(NEWS, "b@split.com")
    sorter.run_cycle()
    assert store.get_rule("test", "domain", "gmail.com") is None
    assert store.get_rule("test", "domain", "split.com") is None


def test_bootstrap_promotes_domains(store):
    sorter, mb = make(store)
    mb.deliver(NEWS, "a@paper.nl")
    mb.deliver(NEWS, "b@paper.nl")
    mb.deliver(NEWS, "c@paper.nl")
    sorter.run_cycle()
    assert store.get_rule("test", "domain", "paper.nl").folder == NEWS
    assert store.sender_rules_for_domain("test", "paper.nl") == []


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


class RecordingUnsubscriber:
    def __init__(self, status="ok"):
        self.calls = []
        self.status = status

    def __call__(self, msg):
        self.calls.append(msg.sender)
        return Result("one-click", "https://x/unsub", self.status, "HTTP 200")


def test_blackhole_unsubscribes_trashes_and_blocks_future_mail(store):
    unsub = RecordingUnsubscriber()
    sorter, mb = make(store, unsubscriber=unsub)
    sorter.run_cycle()
    uid = mb.deliver("INBOX", "spam@junk.com", unsub="<https://x/unsub>", unsub_post="List-Unsubscribe=One-Click")
    sorter.run_cycle()

    mb.user_move("INBOX", uid, BLACKHOLE)
    report = sorter.run_cycle()
    assert unsub.calls == ["spam@junk.com"]
    assert report.unsubscribed == 1
    assert mb.find(TRASH, "spam@junk.com") and not mb.find(BLACKHOLE, "spam@junk.com")
    assert store.list_unsubscribes("test")[0]["status"] == "ok"

    mb.deliver("INBOX", "spam@junk.com")
    sorter.run_cycle()
    assert len(mb.find(TRASH, "spam@junk.com")) == 2
    assert unsub.calls == ["spam@junk.com"]  # not unsubscribed twice


def test_blackhole_without_trash_keeps_mail_in_blackhole(store):
    sorter, mb = make(store, unsubscriber=RecordingUnsubscriber(), trash=None)
    sorter.run_cycle()
    uid = mb.deliver("INBOX", "spam@junk.com")
    sorter.run_cycle()
    mb.user_move("INBOX", uid, BLACKHOLE)
    sorter.run_cycle()
    mb.deliver("INBOX", "spam@junk.com")
    report = sorter.run_cycle()
    assert len(mb.find(BLACKHOLE, "spam@junk.com")) == 2
    assert report.learned == 0  # our own move is not counted as training


def test_restoring_from_trash_retrains(store):
    sorter, mb = make(store, unsubscriber=RecordingUnsubscriber())
    sorter.run_cycle()
    uid = mb.deliver("INBOX", "oops@friend.com")
    sorter.run_cycle()
    mb.user_move("INBOX", uid, BLACKHOLE)
    sorter.run_cycle()
    (msg,) = mb.find(TRASH, "oops@friend.com")
    mb.user_move(TRASH, msg.uid, "INBOX")
    sorter.run_cycle()
    assert sorter.folder_for("oops@friend.com") == "INBOX"


def test_mail_blocked_by_rule_does_not_retrigger_unsubscribe(store):
    unsub = RecordingUnsubscriber(status="failed")
    sorter, mb = make(store, unsubscriber=unsub, trash=None)
    sorter.run_cycle()
    for _ in range(2):
        uid = mb.deliver("INBOX", "spam@junk.com")
        sorter.run_cycle()
        # in this test the sender is already black-holed after the first round,
        # so the second message lands in the black hole by rule, not by the user
        if mb.folders["INBOX"].get(uid):
            mb.user_move("INBOX", uid, BLACKHOLE)
        sorter.run_cycle()
    assert unsub.calls == ["spam@junk.com"]


def test_blackhole_bootstrap_does_not_unsubscribe(store):
    unsub = RecordingUnsubscriber()
    sorter, mb = make(store, unsubscriber=unsub)
    mb.deliver(BLACKHOLE, "old@spam.com")
    sorter.run_cycle()
    assert unsub.calls == []
    assert sorter.folder_for("old@spam.com") == BLACKHOLE


def test_stats_events_are_logged(store):
    sorter, mb = make(store)
    mb.deliver(LATER, "promo@shop.com")
    sorter.run_cycle()
    mb.deliver("INBOX", "promo@shop.com")
    sorter.run_cycle()
    totals = store.action_totals("test", 7)
    assert totals["moved"] == 1 and totals["learned"] == 1
    assert store.folder_counts("test", 7, ("moved",)) == [(LATER, 1)]


def test_only_at_folders_are_learned_from_or_filed_into(store):
    sorter, mb = make(store, FakeMailbox(["INBOX", LATER, "Archive", "Work/@Clients", TRASH]))
    mb.deliver("Archive", "old@archive.com")
    sorter.run_cycle()
    assert sorter.folders == [LATER, "Work/@Clients"]
    assert sorter.folder_for("old@archive.com") is None  # Archive is never learned from

    uid = mb.deliver("INBOX", "client@acme.com")
    sorter.run_cycle()
    mb.user_move("INBOX", uid, "Work/@Clients")
    uid2 = mb.deliver("INBOX", "boss@work.com")
    sorter.run_cycle()
    mb.user_move("INBOX", uid2, "Archive")
    sorter.run_cycle()
    assert sorter.folder_for("client@acme.com") == "Work/@Clients"
    assert store.get_rule("test", "sender", "boss@work.com") is None

    # A rule pointing at a non-@ folder (e.g. added by hand) is never applied.
    store.set_rule("test", "sender", "x@y.com", "Archive", "manual")
    mb.deliver("INBOX", "x@y.com")
    sorter.run_cycle()
    assert mb.find("INBOX", "x@y.com") and not mb.find("Archive", "x@y.com")


def test_config_rules_for_non_at_folders_are_ignored(store):
    sorter, _ = make(store, rules=[ManualRule(folder="Archive", domain="a.com")])
    sorter.apply_config_rules()
    assert sorter.folder_for("x@a.com") is None


def test_training_folders_setting_limits_the_at_folders(store):
    sorter, mb = make(store)
    sorter.account.training_folders = [LATER]
    sorter.refresh_folders()
    assert sorter.folders == [LATER, BLACKHOLE]  # the black hole is always watched
    assert store.get_account_folders("test") == (["INBOX", LATER, BLACKHOLE], BLACKHOLE)


ARCHIVE = "@SaneArchive"


def test_archive_folder_is_not_a_training_folder(store):
    sorter, mb = make(store, FakeMailbox(["INBOX", LATER, "@SaneArchive2023", ARCHIVE, BLACKHOLE]))
    mb.deliver(ARCHIVE, "a@b.com")
    sorter.run_cycle()
    assert sorter.archive == ARCHIVE  # the exact name wins
    assert ARCHIVE not in sorter.folders and "@SaneArchive2023" not in sorter.folders
    assert sorter.folder_for("a@b.com") is None


def test_expired_mail_moves_to_the_archive(store):
    sorter, mb = make(store, FakeMailbox(["INBOX", LATER, NEWS, ARCHIVE, BLACKHOLE]))
    today = dt.date.today()
    old = dt.datetime.combine(today - dt.timedelta(days=40), dt.time())
    new = dt.datetime.combine(today - dt.timedelta(days=5), dt.time())
    mb.deliver(LATER, "old@a.com", date=old)
    mb.deliver(LATER, "new@a.com", date=new)
    mb.deliver(NEWS, "old@n.com", date=old)
    mb.deliver("INBOX", "old@i.com", date=old)
    sorter.run_cycle()
    assert not mb.folders[ARCHIVE]  # nothing expires until set

    store.set_folder_expiry("test", LATER, 30)
    report = sorter.run_cycle()
    assert report.archived == 1
    assert mb.find(ARCHIVE, "old@a.com")
    assert mb.find(LATER, "new@a.com")
    assert mb.find(NEWS, "old@n.com")  # no expiry on @SaneNews
    assert mb.find("INBOX", "old@i.com")  # the inbox never expires
    assert store.action_totals("test", 7)["archived"] == 1
    # Our own move into the archive is not training.
    assert sorter.folder_for("old@a.com") == LATER


def test_mail_taken_out_of_the_archive_stays(store):
    sorter, mb = make(store, FakeMailbox(["INBOX", LATER, ARCHIVE, BLACKHOLE]))
    sorter.run_cycle()
    store.set_folder_expiry("test", LATER, 30)
    mb.deliver(LATER, "x@old.com", date=dt.datetime(2020, 1, 1))
    sorter.run_cycle()
    (msg,) = mb.find(ARCHIVE, "x@old.com")
    mb.user_move(ARCHIVE, msg.uid, LATER)
    sorter.run_cycle()
    sorter.run_cycle()
    assert mb.find(LATER, "x@old.com")


def test_expiry_without_archive_folder_and_dry_run(store):
    sorter, mb = make(store, FakeMailbox(["INBOX", LATER, BLACKHOLE]), dry_run=True)
    store.set_folder_expiry("test", LATER, 1)
    mb.deliver(LATER, "x@old.com", date=dt.datetime(2020, 1, 1))
    sorter.run_cycle()  # no archive folder: warns, does nothing
    assert mb.find(LATER, "x@old.com")


def deliver_full(mb, folder, sender, **fields):
    uid = mb.deliver(folder, sender)
    msg = mb.folders[folder][uid]
    import dataclasses
    mb.folders[folder][uid] = dataclasses.replace(msg, **fields)
    return uid


def test_contacts_are_learned_from_sent_mail(store):
    sorter, mb = make(store, FakeMailbox(["INBOX", "Sent", LATER, NEWS, BLACKHOLE]), unknown="strict")
    deliver_full(mb, "Sent", "me@home.nl", recipients=("Friend@Home.org", "colleague@work.com"))
    sorter.run_cycle()
    assert store.is_contact("test", "friend@home.org")
    deliver_full(mb, "Sent", "me@home.nl", recipients=("new@pal.com",))
    sorter.run_cycle()
    assert store.contact_count("test") == 3


def test_strict_mode_files_strangers_and_bulk_mail(store):
    sorter, mb = make(store, FakeMailbox(["INBOX", "Sent", LATER, NEWS, BLACKHOLE]), unknown="strict")
    deliver_full(mb, "Sent", "me@home.nl", recipients=("friend@home.org",))
    sorter.run_cycle()
    mb.deliver("INBOX", "friend@home.org")
    mb.deliver("INBOX", "stranger@corp.com")
    deliver_full(mb, "INBOX", "news@paper.com", list_unsubscribe="<https://paper.com/u>")
    deliver_full(mb, "INBOX", "alerts@service.com", precedence="bulk")
    mb.deliver("INBOX", "me@home.nl")  # mail from yourself stays
    report = sorter.run_cycle()
    assert mb.find("INBOX", "friend@home.org") and mb.find("INBOX", "me@home.nl")
    assert mb.find(LATER, "stranger@corp.com")
    assert mb.find(NEWS, "news@paper.com") and mb.find(NEWS, "alerts@service.com")
    assert report.total_moved == 3
    assert store.action_totals("test", 7)["auto"] == 3
    # No rule is stored for auto-sorted senders, so writing to them later keeps their mail in.
    assert store.get_rule("test", "sender", "stranger@corp.com") is None


def test_bulk_mode_only_moves_bulk_mail(store):
    sorter, mb = make(store, FakeMailbox(["INBOX", LATER, BLACKHOLE]), unknown="bulk")
    sorter.run_cycle()
    mb.deliver("INBOX", "stranger@corp.com")
    deliver_full(mb, "INBOX", "news@paper.com", list_id="<paper.list>")
    sorter.run_cycle()
    assert mb.find("INBOX", "stranger@corp.com")
    assert mb.find(LATER, "news@paper.com")  # no @SaneNews folder, so @SaneLater


def test_moving_an_auto_sorted_message_back_trains_the_inbox(store):
    sorter, mb = make(store, FakeMailbox(["INBOX", LATER, BLACKHOLE]), unknown="strict")
    sorter.run_cycle()
    mb.deliver("INBOX", "recruiter@corp.com")
    sorter.run_cycle()
    (msg,) = mb.find(LATER, "recruiter@corp.com")
    mb.user_move(LATER, msg.uid, "INBOX")
    sorter.run_cycle()
    mb.deliver("INBOX", "recruiter@corp.com")
    sorter.run_cycle()
    assert len(mb.find("INBOX", "recruiter@corp.com")) == 2


def test_rules_beat_contacts_and_setting_can_change(store):
    sorter, mb = make(store, FakeMailbox(["INBOX", "Sent", LATER, NEWS, BLACKHOLE]), unknown="strict")
    deliver_full(mb, "Sent", "me@home.nl", recipients=("shop@store.com",))
    sorter.run_cycle()
    store.set_rule("test", "sender", "shop@store.com", NEWS, "manual")
    mb.deliver("INBOX", "shop@store.com")
    sorter.run_cycle()
    assert mb.find(NEWS, "shop@store.com")
    store.set_setting("test", "unknown_senders", "off")
    mb.deliver("INBOX", "stranger@corp.com")
    sorter.run_cycle()
    assert mb.find("INBOX", "stranger@corp.com")
