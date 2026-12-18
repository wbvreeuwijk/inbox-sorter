import dataclasses
import datetime as dt

import pytest

from inbox_sorter import db
from inbox_sorter.config import AccountConfig, AsspConfig
from inbox_sorter.db import Store
from inbox_sorter.sorter import Sorter

from test_sorter import BLACKHOLE, EARLY, FALLBACK, LATER, NEWS, FakeMailbox, deliver_full

SPAM, HAM = "@Spam", "@NotSpam"


@pytest.fixture
def store():
    return Store(":memory:")


class Mailer:
    def __init__(self):
        self.sent = []
        self.fail = False

    def __call__(self, message):
        if self.fail:
            raise ConnectionRefusedError("ASSP is down")
        self.sent.append(message)


def make(store, assp=AsspConfig()):
    mb = FakeMailbox(["INBOX", LATER, NEWS, FALLBACK, BLACKHOLE, SPAM, HAM])
    account = AccountConfig(name="test", host="h", username="me@home.nl", password="p", assp=assp,
                            unknown_senders="strict")
    mailer = Mailer()
    sorter = Sorter(account, mb, store, False, None, clock=lambda: EARLY, mailer=mailer)
    store.set_setting("test", "digest_enabled", "0")
    store.set_setting("test", "ai_mode", "off")
    sorter.run_cycle()
    return sorter, mb, mailer


def test_spam_is_reported_then_deleted(store):
    sorter, mb, mailer = make(store)
    assert SPAM not in sorter.folders and HAM not in sorter.folders  # never trained on
    uid = mb.deliver("INBOX", "pills@spam.biz")
    sorter.run_cycle()  # strict mode files the stranger in @SaneLater
    (msg,) = mb.find(FALLBACK, "pills@spam.biz")
    mb.user_move(FALLBACK, msg.uid, SPAM)
    sorter.run_cycle()
    (report,) = mailer.sent
    assert report["To"] == "assp-spam@assp.local" and report["From"] == "me@home.nl"
    attached = next(report.iter_attachments())
    assert attached.get_content_type() == "message/rfc822" and attached.get_filename() == "spam.eml"
    assert not mb.folders[SPAM]  # deleted once reported
    assert store.get_rule("test", "sender", "pills@spam.biz") is None  # no rule from the spam folder
    assert store.recent_events("test")[0]["action"] == db.ASSP_SPAM


def test_failed_reports_are_kept_and_retried(store, monkeypatch):
    sorter, mb, mailer = make(store)
    mailer.fail = True
    mb.deliver(SPAM, "pills@spam.biz")
    sorter.run_cycle()
    assert mb.folders[SPAM] and not mailer.sent
    assert store.recent_events("test")[0]["action"] == db.ASSP_FAILED
    mailer.fail = False
    sorter.run_cycle()
    assert not mailer.sent  # waits before trying again
    monkeypatch.setattr(Sorter, "ASSP_RETRY_SECONDS", 0)
    sorter.run_cycle()
    assert len(mailer.sent) == 1 and not mb.folders[SPAM]


def test_not_spam_is_reported_then_filed_by_the_rules(store):
    sorter, mb, mailer = make(store)
    store.set_rule("test", "sender", "shop@store.com", NEWS, "manual")
    mb.deliver(HAM, "shop@store.com")
    mb.deliver(HAM, "friend@home.org")
    store.add_contacts("test", {"friend@home.org"})
    sorter.run_cycle()
    assert [m["To"] for m in mailer.sent] == ["assp-notspam@assp.local"] * 2
    assert next(mailer.sent[0].iter_attachments()).get_filename() == "notspam.eml"
    assert mb.find(NEWS, "shop@store.com") and mb.find("INBOX", "friend@home.org")
    assert not mb.folders[HAM]
    sorter.run_cycle()  # filed mail isn't treated as training or sorted again
    assert mb.find("INBOX", "friend@home.org") and store.get_rule("test", "sender", "friend@home.org") is None
    assert len(mailer.sent) == 2


def test_assp_replies_are_logged_and_removed(store):
    sorter, mb, mailer = make(store, AsspConfig(reply_from="assp@mail.home.nl"))
    mb.deliver(SPAM, "pills@spam.biz")
    sorter.run_cycle()
    report_id = mailer.sent[0]["Message-ID"]
    uid = mb.deliver("INBOX", "assp@mail.home.nl")
    mb.bodies[mb.folders["INBOX"][uid].message_id] = "Thank you. 1 message added to the spam collection."
    deliver_full(mb, "INBOX", "postmaster@other.net", in_reply_to=report_id, subject="Re: Spam report")
    deliver_full(mb, "INBOX", "x@assp.local", subject="ASSP summary")
    mb.deliver("INBOX", "friend@home.org")
    store.add_contacts("test", {"friend@home.org"})
    sorter.run_cycle()
    assert [m.sender for m in mb.folders["INBOX"].values()] == ["friend@home.org"]
    replies = [e for e in store.recent_events("test") if e["action"] == db.ASSP_REPLY]
    assert len(replies) == 3 and any("spam collection" in e["detail"] for e in replies)


def test_replies_stay_when_removal_is_off(store):
    sorter, mb, mailer = make(store, AsspConfig(remove_replies=False))
    mb.deliver("INBOX", "robot@assp.local")
    sorter.run_cycle()
    assert mb.find("INBOX", "robot@assp.local")


def test_without_assp_nothing_changes(store):
    sorter, mb, mailer = make(store, None)
    mb.deliver(SPAM, "pills@spam.biz")
    sorter.run_cycle()
    assert not mailer.sent and SPAM in sorter.folders


def test_account_form_saves_smtp_and_assp(tmp_path):
    from inbox_sorter.accounts import Registry
    from inbox_sorter.config import Config, WebConfig
    from inbox_sorter.web import create_app
    store = Store(":memory:")
    config = Config(data_dir=tmp_path, accounts=[], web=WebConfig(password="pw"))
    client = create_app(config, store).test_client()
    o = {"Origin": "http://localhost"}
    client.post("/login", headers=o, data={"username": "admin", "password": "pw"})
    form = {"action": "save", "preset": "other", "username": "me@home.nl", "password": "imap-pw",
            "host": "imap.home.nl", "port": "993", "security": "ssl",
            "smtp_host": "assp.home.nl", "smtp_port": "25", "smtp_security": "none", "smtp_auth": ["0", "1"],
            "smtp_username": "relay", "smtp_password": "smtp-pw", "assp": "1",
            "assp_spam": "assp-spam@assp.local", "assp_ham": "assp-notspam@assp.local",
            "assp_spam_folder": "@Spam", "assp_ham_folder": "@NotSpam", "assp_remove_replies": "1"}
    client.post("/accounts", headers=o, data=form)
    acct = Registry(config, store).get("me@home.nl")
    assert acct.smtp.host == "assp.home.nl" and acct.smtp.port == 25 and not acct.smtp.ssl and acct.smtp.auth
    assert acct.smtp.username == "relay" and acct.smtp.password == "smtp-pw" and acct.password == "imap-pw"
    assert acct.assp == AsspConfig(remove_replies=True)
    assert "smtp-pw" not in str(store.stored_accounts())
    # Editing without retyping passwords keeps both.
    form.update({"existing": "me@home.nl", "password": "", "smtp_password": "", "smtp_auth": "0"})
    client.post("/accounts", headers=o, data=form)
    acct = Registry(config, store).get("me@home.nl")
    assert acct.smtp.password == "smtp-pw" and acct.password == "imap-pw" and not acct.smtp.auth
    form.update({"assp_spam_folder": "Spam"})
    page = client.post("/accounts", headers=o, data=form, follow_redirects=True)
    assert b"must start with @" in page.data
    assert b"ASSP spam reports" in client.get("/accounts?edit=me@home.nl").data


def test_spammaster_replies_are_recognised_by_default(store):
    sorter, mb, mailer = make(store)
    mb.deliver("INBOX", "spammaster@home.nl")
    mb.deliver("INBOX", "stranger@corp.com")
    sorter.run_cycle()
    assert not mb.find("INBOX", "spammaster@home.nl") and not mb.find(FALLBACK, "spammaster@home.nl")
    assert mb.find(FALLBACK, "stranger@corp.com")
    # A reply that was filed away earlier and is moved back to the inbox is handled too.
    sorter2, mb2, _ = make(Store(":memory:"), None)
    store2 = sorter2.store
    mb2.deliver("INBOX", "spammaster@home.nl")
    sorter2.run_cycle()
    (msg,) = mb2.find(FALLBACK, "spammaster@home.nl")
    sorter2.account = dataclasses.replace(sorter2.account, assp=AsspConfig())
    mb2.user_move(FALLBACK, msg.uid, "INBOX")
    sorter2.run_cycle()
    assert not mb2.find("INBOX", "spammaster@home.nl")
    assert store2.get_rule("test", "sender", "spammaster@home.nl") is None
