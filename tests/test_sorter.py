from __future__ import annotations

import dataclasses
import datetime as dt

import pytest

from inbox_sorter.config import AccountConfig, ManualRule
from inbox_sorter.db import Store
from inbox_sorter.mailbox import Message
from inbox_sorter import db
from inbox_sorter.sorter import CycleReport, Sorter, domain_candidates
from inbox_sorter.unsubscribe import Result


class FakeMailbox:
    """An in-memory IMAP server: folders of messages with increasing UIDs."""

    def __init__(self, folders):
        self.uidvalidity = {f: 1 for f in folders}
        self.uidnext = {f: 1 for f in folders}
        self.folders = {f: {} for f in folders}
        self.moves = []
        self.appended = []
        self.bodies = {}  # message_id -> body text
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
        new = self.uidnext[dest]
        self.uidnext[dest] += 1
        self.folders[dest][new] = dataclasses.replace(msg, uid=new)
        return new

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

    def fetch_since(self, folder, since):
        return sorted((m for m in self.folders[folder].values() if m.date.date() >= since), key=lambda m: m.uid)

    def fetch_from(self, folder, sender):
        return sorted((m for m in self.folders[folder].values() if m.sender == sender), key=lambda m: m.uid)

    def copy(self, folder, uids, dest):
        for uid in uids:
            msg = self.folders[folder][uid]
            new = self.uidnext[dest]
            self.uidnext[dest] += 1
            self.folders[dest][new] = dataclasses.replace(msg, uid=new)

    def delete(self, folder, uids):
        for uid in uids:
            self.folders[folder].pop(uid, None)

    def fetch_text(self, folder, uids):
        return {u: self.bodies.get(self.folders[folder][u].message_id, "") for u in uids if u in self.folders[folder]}

    def fetch_raw(self, folder, uids):
        out = {}
        for u in uids:
            m = self.folders[folder].get(u)
            if m:
                out[u] = (f"From: {m.sender}\r\nSubject: {m.subject}\r\nMessage-ID: {m.message_id}\r\n\r\n"
                          f"{self.bodies.get(m.message_id, 'body')}\r\n").encode()
        return out

    def mark_seen(self, folder, uids):
        for uid in uids:
            self.folders[folder][uid] = dataclasses.replace(self.folders[folder][uid], seen=True)

    def mark_unseen(self, folder, uids):
        for uid in uids:
            self.folders[folder][uid] = dataclasses.replace(self.folders[folder][uid], seen=False)

    def append(self, folder, message, seen=False, date=None):
        import email
        import email.policy
        parsed = email.message_from_bytes(message, policy=email.policy.default)
        self.appended.append(parsed)
        self.deliver(folder, parsed["From"].split("<")[-1].rstrip(">"), parsed["Message-ID"])

    def wait_for_changes(self, folder, timeout):
        pass

    def close(self):
        pass


LATER = "@SaneBills"  # an ordinary training folder
FALLBACK = "@SaneLater"  # where unclassified mail goes; never learned from
NEWS = "@SaneNews"


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


BLACKHOLE = "@SaneBlackHole"
TRASH = "Trash"


EARLY = dt.datetime(2026, 12, 17, 5, 0, tzinfo=dt.timezone.utc)  # before the Digest hour


def make(store, mailbox=None, dry_run=False, rules=(), unsubscriber=None, trash=TRASH, unknown="off",
         clock=lambda: EARLY, grace=0):
    store.set_setting("test", "blackhole_grace_days", str(grace))
    mailbox = mailbox or FakeMailbox(["INBOX", LATER, NEWS, FALLBACK, BLACKHOLE, TRASH])
    account = AccountConfig(
        name="test", host="imap.test", username="me@home.nl", password="p",
        bootstrap_limit=100, rules=list(rules),
        blackhole_folder=BLACKHOLE, trash_folder=trash, unknown_senders=unknown,
    )
    return Sorter(account, mailbox, store, dry_run, unsubscriber, clock=clock), mailbox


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
    store.set_rule("test", "sender", "boss@work.com", LATER, "manual")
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
    store.set_rule("test", "sender", "n@paper.com", LATER, "manual")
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
    sorter, mb = make(store, FakeMailbox(["INBOX", "Sent", FALLBACK, NEWS, BLACKHOLE]), unknown="strict")
    deliver_full(mb, "Sent", "me@home.nl", recipients=("friend@home.org",))
    sorter.run_cycle()
    mb.deliver("INBOX", "friend@home.org")
    mb.deliver("INBOX", "stranger@corp.com")
    deliver_full(mb, "INBOX", "news@paper.com", list_unsubscribe="<https://paper.com/u>")
    deliver_full(mb, "INBOX", "alerts@service.com", precedence="bulk")
    mb.deliver("INBOX", "me@home.nl")  # mail from yourself stays
    report = sorter.run_cycle()
    assert mb.find("INBOX", "friend@home.org") and mb.find("INBOX", "me@home.nl")
    assert mb.find(FALLBACK, "stranger@corp.com")
    # Without a rule, newsletters wait in @SaneLater too, even with an @SaneNews folder.
    assert mb.find(FALLBACK, "news@paper.com") and mb.find(FALLBACK, "alerts@service.com")
    assert report.total_moved == 3
    assert store.action_totals("test", 7)["auto"] == 3
    # No rule is stored for auto-sorted senders, so writing to them later keeps their mail in.
    assert store.get_rule("test", "sender", "stranger@corp.com") is None


def test_bulk_mode_only_moves_bulk_mail(store):
    sorter, mb = make(store, FakeMailbox(["INBOX", FALLBACK, BLACKHOLE]), unknown="bulk")
    sorter.run_cycle()
    mb.deliver("INBOX", "stranger@corp.com")
    deliver_full(mb, "INBOX", "news@paper.com", list_id="<paper.list>")
    sorter.run_cycle()
    assert mb.find("INBOX", "stranger@corp.com")
    assert mb.find(FALLBACK, "news@paper.com")  # no @SaneNews folder, so @SaneLater


def test_moving_an_auto_sorted_message_back_trains_the_inbox(store):
    sorter, mb = make(store, FakeMailbox(["INBOX", FALLBACK, BLACKHOLE]), unknown="strict")
    sorter.run_cycle()
    mb.deliver("INBOX", "recruiter@corp.com")
    sorter.run_cycle()
    (msg,) = mb.find(FALLBACK, "recruiter@corp.com")
    mb.user_move(FALLBACK, msg.uid, "INBOX")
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


# --- Sanebox parity features ------------------------------------------------

CC = "@SaneCC"


def test_cc_and_auto_replies(store):
    sorter, mb = make(store, FakeMailbox(["INBOX", FALLBACK, CC, BLACKHOLE]))
    sorter.run_cycle()
    assert CC not in sorter.folders  # not a training folder
    deliver_full(mb, "INBOX", "team@work.com", to=("boss@work.com",), cc=("me@home.nl",))
    deliver_full(mb, "INBOX", "direct@work.com", to=("me@home.nl",), cc=("x@work.com",))
    deliver_full(mb, "INBOX", "away@work.com", to=("me@home.nl",), subject="Automatic reply: Meeting")
    deliver_full(mb, "INBOX", "ooo@corp.com", to=("me@home.nl",), auto_submitted="auto-replied")
    sorter.run_cycle()
    assert mb.find(CC, "team@work.com")
    assert mb.find("INBOX", "direct@work.com")
    assert mb.find(FALLBACK, "away@work.com") and mb.find(FALLBACK, "ooo@corp.com")
    assert store.action_totals("test", 7) == {"cc": 1, "autoreply": 2}
    # Moving a CC'd message into @SaneCC by hand doesn't create a rule.
    assert store.get_rule("test", "sender", "team@work.com") is None
    # Settings can turn both off.
    store.set_setting("test", "cc_folder", "0")
    store.set_setting("test", "auto_replies", "0")
    deliver_full(mb, "INBOX", "team2@work.com", to=("boss@work.com",), cc=("me@home.nl",))
    deliver_full(mb, "INBOX", "away2@work.com", subject="Out of office")
    sorter.run_cycle()
    assert mb.find("INBOX", "team2@work.com") and mb.find("INBOX", "away2@work.com")


def test_subject_rules_win(store):
    sorter, mb = make(store)
    sorter.run_cycle()
    store.set_rule("test", "subject", "invoice", NEWS, "manual")
    store.set_rule("test", "sender", "billing@shop.com", LATER, "manual")
    deliver_full(mb, "INBOX", "billing@shop.com", subject="Your INVOICE for May")
    deliver_full(mb, "INBOX", "billing@shop.com", subject="Order shipped")
    sorter.run_cycle()
    assert "Your INVOICE for May" in [m.subject for m in mb.find(NEWS, "billing@shop.com")]
    assert [m.subject for m in mb.find(LATER, "billing@shop.com")] == ["Order shipped"]


def test_old_database_gets_subject_rules(tmp_path):
    import sqlite3
    path = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE rules (account TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('sender', 'domain')),
        value TEXT NOT NULL, folder TEXT NOT NULL, source TEXT NOT NULL,
        updated_at TEXT NOT NULL DEFAULT (datetime('now')), PRIMARY KEY (account, kind, value))""")
    conn.execute("INSERT INTO rules (account, kind, value, folder, source) VALUES ('a', 'sender', 'x@y.com', '@L', 't')")
    conn.commit()
    conn.close()
    s = Store(path)
    s.set_rule("a", "subject", "invoice", "@L", "manual")
    assert {r.kind for r in s.list_rules("a")} == {"sender", "subject"}


def test_snooze_folders(store):
    clock = {"now": dt.datetime(2026, 12, 17, 15, 0, tzinfo=dt.timezone.utc)}  # a Thursday
    folders = ["INBOX", LATER, "@SaneTomorrow", "@SaneNextWeek", "@SaneSnooze3h", BLACKHOLE]
    sorter, mb = make(store, FakeMailbox(folders), clock=lambda: clock["now"])
    store.set_setting("test", "digest_enabled", "0")
    sorter.run_cycle()
    assert set(sorter.snooze_folders) == {"@SaneTomorrow", "@SaneNextWeek", "@SaneSnooze3h"}
    assert "@SaneTomorrow" not in sorter.folders
    for folder in ("@SaneTomorrow", "@SaneNextWeek", "@SaneSnooze3h"):
        uid = mb.deliver("INBOX", f"x@{folder[5:].lower()}.com")
        sorter.run_cycle()
        mb.user_move("INBOX", uid, folder)
    sorter.run_cycle()
    due = {i["folder"]: i["due_at"] for i in store.list_snoozed("test")}
    assert due == {
        "@SaneSnooze3h": "2026-12-17 18:00:00",
        "@SaneTomorrow": "2026-12-18 07:00:00",
        "@SaneNextWeek": "2026-12-21 07:00:00",
    }
    clock["now"] = dt.datetime(2026, 12, 17, 18, 1, tzinfo=dt.timezone.utc)
    sorter.run_cycle()
    (back,) = mb.find("INBOX", "x@snooze3h.com")
    assert back.seen is False
    sorter.run_cycle()  # the returned message is not sorted again or treated as training
    assert mb.find("INBOX", "x@snooze3h.com")
    assert store.get_rule("test", "sender", "x@snooze3h.com") is None
    clock["now"] = dt.datetime(2026, 12, 21, 7, 5, tzinfo=dt.timezone.utc)
    sorter.run_cycle()
    assert mb.find("INBOX", "x@tomorrow.com") and mb.find("INBOX", "x@nextweek.com")
    assert store.list_snoozed("test") == []


def test_snooze_until():
    from inbox_sorter.sorter import snooze_until
    thu = dt.datetime(2026, 12, 17, 15, 0)
    assert snooze_until("@SaneSnooze2d", thu, 8) == dt.datetime(2026, 12, 19, 8, 0)
    assert snooze_until("@SaneSnooze1w", thu, 8) == dt.datetime(2026, 12, 24, 8, 0)
    mon = dt.datetime(2026, 12, 21, 9, 0)
    assert snooze_until("@SaneNextWeek", mon, 7) == dt.datetime(2026, 12, 28, 7, 0)
    assert snooze_until("@SaneLater", thu, 7) is None


def test_no_replies(store):
    clock = {"now": dt.datetime(2026, 12, 17, 5, 0, tzinfo=dt.timezone.utc)}
    folders = ["INBOX", "Sent", LATER, "@SaneNoReplies", BLACKHOLE]
    sorter, mb = make(store, FakeMailbox(folders), clock=lambda: clock["now"])
    sent_at = dt.datetime(2026, 12, 10, 9, 0, tzinfo=dt.timezone.utc)
    deliver_full(mb, "Sent", "me@home.nl", message_id="<s1@me>", to=("a@x.com",), date=sent_at, subject="Question 1")
    deliver_full(mb, "Sent", "me@home.nl", message_id="<s2@me>", to=("b@x.com",), date=sent_at, subject="Question 2")
    deliver_full(mb, "Sent", "me@home.nl", message_id="<s3@me>", to=("me@home.nl",), date=sent_at)  # note to self
    # A reply to s1 already arrived before the first start.
    deliver_full(mb, "INBOX", "a@x.com", in_reply_to="<s1@me>", date=dt.datetime(2026, 12, 11, tzinfo=dt.timezone.utc))
    sorter.run_cycle()
    waiting = store.awaiting_reply("test", "2026-12-14 00:00:00", "2026-11-01 00:00:00")
    assert [w["subject"] for w in waiting] == ["Question 2"]
    assert [m.message_id for m in mb.folders["@SaneNoReplies"].values()] == ["<s2@me>"]
    # The reply comes in: the copy leaves @SaneNoReplies.
    deliver_full(mb, "INBOX", "b@x.com", references="<other@x> <s2@me>")
    sorter.run_cycle()
    assert not mb.folders["@SaneNoReplies"]
    assert store.awaiting_reply("test", "2026-12-14 00:00:00", "2026-11-01 00:00:00") == []


def test_daily_digest(store):
    clock = {"now": dt.datetime(2026, 12, 17, 5, 0, tzinfo=dt.timezone.utc)}
    sorter, mb = make(store, clock=lambda: clock["now"], unknown="strict")
    sorter.run_cycle()
    mb.deliver("INBOX", "promo@shop.com")
    deliver_full(mb, "INBOX", "news@paper.com", list_id="<paper>", subject="Weekly <news>")
    sorter.run_cycle()
    assert mb.appended == []  # before the Digest hour
    clock["now"] = dt.datetime(2026, 12, 17, 7, 30, tzinfo=dt.timezone.utc)
    sorter.run_cycle()
    (digest,) = mb.appended
    assert digest["Subject"] == "Digest: 2 message(s) filed out of your inbox"
    body = digest.get_body(("plain",)).get_content()
    assert "promo@shop.com" in body and "news@paper.com" in body
    assert "Weekly &lt;news&gt;" in digest.get_body(("html",)).get_content()
    # The Digest itself stays in the inbox and only one is sent per day.
    sorter.run_cycle()
    assert len(mb.appended) == 1
    assert [m.sender for m in mb.folders["INBOX"].values()] == ["me@home.nl"]


def test_blackhole_grace_period(store):
    clock = {"now": dt.datetime(2026, 12, 17, 5, 0, tzinfo=dt.timezone.utc)}
    sorter, mb = make(store, clock=lambda: clock["now"], grace=7)
    store.set_rule("test", "sender", "spam@junk.com", BLACKHOLE, "manual")
    sorter.run_cycle()
    mb.deliver("INBOX", "spam@junk.com", date=dt.datetime(2026, 12, 17, 4, 0))
    sorter.run_cycle()
    assert mb.find(BLACKHOLE, "spam@junk.com") and not mb.find(TRASH, "spam@junk.com")
    clock["now"] = dt.datetime(2026, 12, 25, 5, 0, tzinfo=dt.timezone.utc)
    sorter.run_cycle()
    assert mb.find(TRASH, "spam@junk.com") and not mb.find(BLACKHOLE, "spam@junk.com")


def test_deep_clean_jobs(store):
    sorter, mb = make(store)
    sorter.run_cycle()
    for _ in range(3):
        mb.deliver("INBOX", "noisy@ads.com")
    mb.deliver("INBOX", "friend@home.org")
    store.queue_job("test", "deepclean_scan", {})
    sorter.run_cycle()
    rows = store.deepclean("test")
    assert (rows[0]["sender"], rows[0]["count"]) == ("noisy@ads.com", 3)
    store.queue_job("test", "deepclean_move", {"sender": "noisy@ads.com", "folder": LATER, "rule": True})
    sorter.run_cycle()
    assert len(mb.find(LATER, "noisy@ads.com")) == 3 and mb.find("INBOX", "friend@home.org")
    assert store.get_rule("test", "sender", "noisy@ads.com").folder == LATER
    assert [r["sender"] for r in store.deepclean("test")] == ["friend@home.org"]
    assert store.recent_jobs("test")[0]["status"] == "done"


def test_fallback_folder_is_never_learned_from(store):
    store.set_rule("test", "sender", "old@shop.com", FALLBACK, "trained")
    store.set_rule("test", "sender", "manual@shop.com", FALLBACK, "manual")
    mb = FakeMailbox(["INBOX", LATER, NEWS, FALLBACK, BLACKHOLE, TRASH])
    mb.deliver(FALLBACK, "seeded@shop.com")  # existing mail there seeds no rule
    sorter, mb = make(store, mb)
    sorter.run_cycle()
    assert store.get_rule("test", "sender", "seeded@shop.com") is None
    assert store.get_rule("test", "sender", "old@shop.com") is None  # learned earlier: removed once
    assert store.get_rule("test", "sender", "manual@shop.com").folder == FALLBACK  # your own rules stay
    # Moving mail into the fallback folder removes the sender's rule instead of making one.
    store.set_rule("test", "sender", "promo@shop.com", NEWS, "trained")
    uid = mb.deliver("INBOX", "promo@shop.com")
    sorter.run_cycle()
    (msg,) = mb.find(NEWS, "promo@shop.com")
    mb.user_move(NEWS, msg.uid, FALLBACK)
    mb.deliver(FALLBACK, "new@corp.com")
    sorter.run_cycle()
    assert store.get_rule("test", "sender", "promo@shop.com") is None
    assert store.get_rule("test", "sender", "new@corp.com") is None
    # Under a domain rule, an exception is the only way to keep it out of that folder.
    store.set_rule("test", "domain", "deals.com", NEWS, "trained")
    mb.deliver("INBOX", "a@deals.com")
    sorter.run_cycle()
    (msg,) = mb.find(NEWS, "a@deals.com")
    mb.user_move(NEWS, msg.uid, FALLBACK)
    sorter.run_cycle()
    assert store.get_rule("test", "sender", "a@deals.com").folder == FALLBACK


# --- subject rules: fuzzy matching and one sender split over two folders ---

def test_fuzzy_subject_matching():
    from inbox_sorter import subjects
    assert subjects.matches("invoice", "Your INVOICE 2024-117 for May")
    assert subjects.matches("invoice", "RE: Invoices for June")  # plural, prefix
    assert subjects.matches("factuur", "Uw factuur van maart")
    assert subjects.matches("monthly statement", "Monthly statment (October)")  # typo
    assert not subjects.matches("monthly statement", "Weekly newsletter")
    assert subjects.pattern("Re: Invoice #123 for May 2026") == "invoice"
    assert subjects.pattern("12-05") == ""
    assert subjects.matches("café menu", "Cafe menu of the week")
    assert not subjects.matches("statement", "Statment", threshold=100)


def test_subject_rules_match_fuzzily(store):
    sorter, mb = make(store)
    store.set_rule("test", "subject", "monthly statement", NEWS, "manual")
    sorter.run_cycle()
    uid = mb.deliver("INBOX", "bank@bank.com")
    mb.folders["INBOX"][uid] = dataclasses.replace(mb.folders["INBOX"][uid], subject="Your Monthly Statment for May")
    sorter.run_cycle()
    assert len(mb.find(NEWS, "bank@bank.com")) == 1


def _deliver_subject(mb, folder, sender, subject):
    uid = mb.deliver(folder, sender)
    mb.folders[folder][uid] = dataclasses.replace(mb.folders[folder][uid], subject=subject)
    return uid


def test_one_sender_in_two_folders_learns_a_subject_rule(store):
    sorter, mb = make(store)
    _deliver_subject(mb, NEWS, "shop@store.com", "Weekly deals")
    sorter.run_cycle()  # seeds shop@store.com -> NEWS
    assert sorter.folder_for("shop@store.com") == NEWS

    uid = _deliver_subject(mb, "INBOX", "shop@store.com", "Invoice 2026-001 for your order")
    sorter.run_cycle()
    (msg,) = mb.find(NEWS, "shop@store.com")[-1:]
    assert msg.subject.startswith("Invoice")
    mb.user_move(NEWS, msg.uid, LATER)  # the user files invoices elsewhere
    sorter.run_cycle()

    # The sender keeps its rule; invoices from it get their own.
    assert sorter.folder_for("shop@store.com") == NEWS
    (rule,) = store.sender_subject_rules("test", "shop@store.com")
    assert (rule.value, rule.folder) == ("shop@store.com|invoice order", LATER)

    _deliver_subject(mb, "INBOX", "shop@store.com", "RE: Invoices 2026-002 for your order")
    _deliver_subject(mb, "INBOX", "shop@store.com", "Weekend deals")
    sorter.run_cycle()
    assert [m.subject for m in mb.find(LATER, "shop@store.com")][-1].startswith("RE: Invoices")
    assert mb.find(NEWS, "shop@store.com")[-1].subject == "Weekend deals"

    # Moving such mail back to the sender's usual folder removes the subject rule.
    msg = mb.find(LATER, "shop@store.com")[-1]
    mb.user_move(LATER, msg.uid, NEWS)
    sorter.run_cycle()
    assert store.sender_subject_rules("test", "shop@store.com") == []


def test_sender_moves_whole_when_nothing_is_left_in_the_old_folder(store):
    sorter, mb = make(store)
    store.set_rule("test", "sender", "x@y.com", NEWS, "manual")
    sorter.run_cycle()
    _deliver_subject(mb, "INBOX", "x@y.com", "Hello there")
    sorter.run_cycle()
    msg = mb.find(NEWS, "x@y.com")[-1]
    mb.user_move(NEWS, msg.uid, LATER)
    sorter.run_cycle()
    assert sorter.folder_for("x@y.com") == LATER
    assert store.sender_subject_rules("test", "x@y.com") == []


def test_delete_after_days_moves_old_mail_to_trash(store):
    sorter, mb = make(store)
    sorter.run_cycle()
    mb.deliver(NEWS, "old@news.com", date=dt.datetime(2026, 1, 1, 9, 0))
    mb.deliver(NEWS, "new@news.com", date=dt.datetime(2026, 12, 16, 9, 0))
    store.set_folder_delete("test", NEWS, 30)
    report = CycleReport()
    sorter.delete_old_mail(report, today=dt.date(2026, 12, 20))
    assert report.deleted == 1
    assert mb.find(TRASH, "old@news.com") and not mb.find(NEWS, "old@news.com")
    assert mb.find(NEWS, "new@news.com")
    assert store.recent_events("test")[0]["action"] == db.DELETED


def test_delete_after_days_without_trash_deletes_and_honours_dry_run(store):
    sorter, mb = make(store, trash=None, dry_run=True)
    sorter.run_cycle()
    mb.deliver(NEWS, "old@news.com", date=dt.datetime(2026, 1, 1, 9, 0))
    store.set_folder_delete("test", NEWS, 30)
    sorter.delete_old_mail(CycleReport(), today=dt.date(2026, 12, 20))
    assert mb.find(NEWS, "old@news.com")  # dry run
    sorter.dry_run = False
    sorter.delete_old_mail(CycleReport(), today=dt.date(2026, 12, 20))
    assert not mb.find(NEWS, "old@news.com")


def test_black_holed_mail_is_marked_read(store):
    sorter, mb = make(store, grace=7)
    sorter.run_cycle()
    # Filed by a rule.
    store.set_rule("test", "sender", "spam@ads.com", BLACKHOLE, "manual")
    uid = mb.deliver("INBOX", "spam@ads.com")
    mb.folders["INBOX"][uid] = dataclasses.replace(mb.folders["INBOX"][uid], seen=False)
    sorter.run_cycle()
    assert [m.seen for m in mb.find(BLACKHOLE, "spam@ads.com")] == [True]
    # Moved there by the user.
    uid = mb.deliver("INBOX", "junk@other.com")
    mb.folders["INBOX"][uid] = dataclasses.replace(mb.folders["INBOX"][uid], seen=False)
    sorter.run_cycle()
    mb.user_move("INBOX", uid, BLACKHOLE)
    sorter.run_cycle()
    assert [m.seen for m in mb.find(BLACKHOLE, "junk@other.com")] == [True]


def test_training_a_sender_moves_their_other_mail_along(store):
    sorter, mb = make(store)
    sorter.run_cycle()
    a = mb.deliver("INBOX", "deals@shop.com")
    b = mb.deliver("INBOX", "deals@shop.com")
    c = _deliver_subject(mb, "INBOX", "deals@shop.com", "Your invoice")
    mb.deliver(FALLBACK, "deals@shop.com")
    mb.deliver("INBOX", "friend@else.com")
    store.set_rule("test", "subject", "invoice", LATER, "manual")
    sorter.run_cycle()  # the invoice follows its subject rule
    assert len(mb.find(LATER, "deals@shop.com")) == 1
    mb.user_move("INBOX", a, NEWS)
    report = sorter.run_cycle()
    assert sorter.folder_for("deals@shop.com") == NEWS
    assert len(mb.find(NEWS, "deals@shop.com")) == 3  # moved one, plus the inbox one and the @SaneLater one
    assert not mb.find("INBOX", "deals@shop.com") and not mb.find(FALLBACK, "deals@shop.com")
    assert len(mb.find(LATER, "deals@shop.com")) == 1  # the invoice stays
    assert mb.find("INBOX", "friend@else.com")
    assert report.moved[NEWS] == 2
    # Our own moves don't count as more training.
    assert sorter.run_cycle().learned == 0


def test_moving_along_can_be_switched_off(store):
    sorter, mb = make(store)
    store.set_setting("test", "refile_on_training", "0")
    sorter.run_cycle()
    a = mb.deliver("INBOX", "deals@shop.com")
    mb.deliver("INBOX", "deals@shop.com")
    sorter.run_cycle()
    mb.user_move("INBOX", a, NEWS)
    sorter.run_cycle()
    assert len(mb.find("INBOX", "deals@shop.com")) == 1
