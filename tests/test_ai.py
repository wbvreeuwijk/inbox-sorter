import dataclasses

import pytest

from inbox_sorter import classifier, db
from inbox_sorter.classifier import Model, Prediction, body_text, features
from inbox_sorter.db import Store

from test_sorter import BLACKHOLE, FALLBACK, LATER, NEWS, FakeMailbox, make

NEWSY = [
    "Weekly newsletter: top deals and offers, unsubscribe any time, view in browser",
    "Big sale this weekend! Discount codes, new arrivals, free shipping on offers",
    "Our newsletter: product news, promotions and exclusive deals for subscribers",
]
LATERY = [
    "Your order has shipped. Track your parcel delivery with the tracking number",
    "Payment receipt for your order. Invoice attached, thank you for your purchase",
    "Your account security notification: new login detected on your device",
]
PERSONAL = [
    "Hi Bas, are we still on for dinner on Friday? Let me know, cheers",
    "Hey, can you call me back tomorrow about the project meeting? Thanks",
    "Dear Bas, thanks for your help yesterday, see you at the meeting next week",
]


@pytest.fixture
def store():
    return Store(":memory:")


def test_body_text_reads_plain_and_html():
    plain = b"From: a@b.c\r\nSubject: x\r\nContent-Type: text/plain\r\n\r\nHello   there\r\n"
    assert body_text(plain) == "Hello there"
    markup = (b"From: a@b.c\r\nSubject: x\r\nContent-Type: text/html\r\n\r\n"
              b"<html><style>p{}</style><p>Big&nbsp;sale <b>today</b></p></html>")
    assert body_text(markup) == "Big sale today"
    assert isinstance(body_text(b"\xff\xfe garbage"), str)


def test_features():
    toks = features("Big SALE", "see https://x.com/track the sale de beste deals", "a@mail.shop.com", True)
    assert "s:sale" in toks and "sale" in toks and "deals" in toks and "beste" in toks
    assert "the" not in toks and "x.com" not in " ".join(toks)
    assert {"d:mail.shop.com", "d:shop.com", "h:bulk"} <= set(toks)
    assert len(toks) == len(set(toks))


def _samples():
    out = []
    for folder, texts in (("@SaneNews", NEWSY), ("@SaneLater", LATERY), ("INBOX", PERSONAL)):
        for i in range(8):
            out.append((folder, features(f"mail {i}", texts[i % 3])))
    return out


def test_model_predicts_and_needs_enough_examples():
    assert not Model(_samples()[:6]).ready
    model = Model(_samples())
    assert model.ready
    p = model.predict(features("Exclusive offers", "new deals and discount codes for subscribers"))
    assert p.folder == "@SaneNews" and p.confidence > 0.85
    p = model.predict(features("Dinner", "are we still on for friday? call me back"))
    assert p.folder == "INBOX"
    assert model.predict(features("zzz", "qqqq wwww")) is None  # nothing it knows


def setup_ai(store, mode="on", llm=None):
    mb = FakeMailbox(["INBOX", LATER, NEWS, FALLBACK, BLACKHOLE, "Trash"])
    mb.deliver(FALLBACK, "whatever@x.com")  # the fallback folder is never an example
    for folder, texts in ((NEWS, NEWSY), (LATER, LATERY), ("INBOX", PERSONAL)):
        for i in range(8):
            uid = mb.deliver(folder, f"seed{i}@{folder.strip('@').lower()}.com")
            mb.bodies[mb.folders[folder][uid].message_id] = texts[i % 3]
    sorter, mb = make(store, mb, unknown="strict")
    sorter.llm = llm
    store.set_setting("test", "ai_mode", mode)
    store.set_setting("test", "digest_enabled", "0")
    for _ in range(4):  # one folder is seeded per cycle
        sorter.run_cycle()
    return sorter, mb


def deliver_text(mb, sender, text, subject="hello"):
    uid = mb.deliver("INBOX", sender)
    msg = mb.folders["INBOX"][uid]
    mb.folders["INBOX"][uid] = dataclasses.replace(msg, subject=subject)
    mb.bodies[msg.message_id] = text
    return msg.message_id


def test_seeding_reads_every_folder_but_not_the_black_hole_or_fallback(store):
    sorter, mb = setup_ai(store)
    counts = store.ai_sample_counts("test")
    assert counts == {"INBOX": 8, LATER: 8, NEWS: 8}
    assert sorter.ai_model().ready


def test_ai_files_unknown_senders_by_their_text(store):
    sorter, mb = setup_ai(store)
    deliver_text(mb, "promo@newshop.com", "Exclusive deals and discount codes, unsubscribe here", "Big sale")
    deliver_text(mb, "friend@gmail.com", "Hi Bas, can you call me back about dinner on friday?", "Friday")
    sorter.run_cycle()
    assert mb.find(NEWS, "promo@newshop.com")
    # Strict mode would send a stranger to @SaneLater, but the text looks personal.
    assert mb.find("INBOX", "friend@gmail.com")
    events = {e["sender"]: e for e in store.recent_events("test")}
    assert events["promo@newshop.com"]["action"] == db.AI_SORTED
    assert "% sure" in events["promo@newshop.com"]["detail"]


def test_suggest_mode_only_logs(store):
    sorter, mb = setup_ai(store, mode="suggest")
    deliver_text(mb, "promo@newshop.com", "Exclusive deals and discount codes, unsubscribe here", "Big sale")
    sorter.run_cycle()
    assert mb.find(FALLBACK, "promo@newshop.com")  # strict mode decided, not the model
    guess = next(e for e in store.recent_events("test") if e["action"] == db.AI_GUESS)
    assert guess["folder"] == NEWS


def test_ai_never_moves_contacts_or_overrides_rules(store):
    sorter, mb = setup_ai(store)
    store.add_contacts("test", {"pal@gmail.com"})
    store.set_rule("test", "sender", "shop@deals.com", LATER, "manual")
    deliver_text(mb, "pal@gmail.com", "Exclusive deals and discount codes, unsubscribe here", "Big sale")
    deliver_text(mb, "shop@deals.com", "Exclusive deals and discount codes, unsubscribe here", "Big sale")
    sorter.run_cycle()
    assert mb.find("INBOX", "pal@gmail.com")
    assert mb.find(LATER, "shop@deals.com")


def test_moving_mail_teaches_the_model(store):
    sorter, mb = setup_ai(store)
    mid = deliver_text(mb, "promo@newshop.com", "Exclusive deals and discount codes", "Big sale")
    sorter.run_cycle()
    (msg,) = mb.find(NEWS, "promo@newshop.com")
    mb.user_move(NEWS, msg.uid, "INBOX")
    sorter.run_cycle()
    rows = {r[0] for r in store._conn.execute("SELECT folder FROM ai_samples WHERE message_id=?", (mid,))}
    assert rows == {"INBOX"}
    # Mail you file yourself becomes an example for that folder.
    store.add_contacts("test", {"x@y.com"})
    uid = mb.deliver("INBOX", "x@y.com")
    mb.bodies[mb.folders["INBOX"][uid].message_id] = "parcel tracking delivery"
    sorter.run_cycle()
    mb.user_move("INBOX", uid, LATER)
    before = store.ai_sample_counts("test")[LATER]
    sorter.run_cycle()
    assert store.ai_sample_counts("test")[LATER] == before + 1


def test_off_reads_no_text_when_content_checks_are_off_too(store):
    sorter, mb = setup_ai(store, mode="off")
    store.set_setting("test", "content_categories", "0")
    assert store.ai_sample_counts("test") == {}
    mb.fetch_text = lambda *a: pytest.fail("text should not be fetched")
    deliver_text(mb, "promo@newshop.com", "deals", "Big sale")
    sorter.run_cycle()


class FakeLLM:
    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    def classify(self, folders, sender, subject, body, hints=None):
        self.calls.append((folders, sender, subject, hints))
        return self.answer


def test_llm_is_asked_only_when_the_model_is_unsure(store):
    llm = FakeLLM(Prediction(NEWS, 0.95, source="ollama"))
    sorter, mb = setup_ai(store, llm=llm)
    deliver_text(mb, "promo@newshop.com", "Exclusive deals and discount codes, unsubscribe here", "Big sale")
    sorter.run_cycle()
    assert llm.calls == []  # the model was sure on its own (LLM is off anyway)
    store.set_setting("test", "ollama", "1")
    deliver_text(mb, "odd@corp.com", "quarterly synergy whitepaper webinar", "Invitation")
    sorter.run_cycle()
    (call,) = llm.calls
    assert call[0] == ["INBOX", LATER, NEWS] and set(call[3]) == {"INBOX", LATER, NEWS}
    assert mb.find(NEWS, "odd@corp.com")
    event = next(e for e in store.recent_events("test") if e["sender"] == "odd@corp.com")
    assert event["detail"].startswith("LLM 95%")


def test_ollama_client_parses_answers(monkeypatch):
    import io
    import json

    from inbox_sorter import ollama

    def fake_urlopen(req, timeout):
        body = json.loads(req.data)
        assert body["model"] == "gemma3:1b" and "@SaneNews" in body["prompt"]
        return io.BytesIO(json.dumps({"response": json.dumps({"folder": "@sanenews", "confidence": 80})}).encode())

    monkeypatch.setattr(ollama.urllib.request, "urlopen", fake_urlopen)
    client = ollama.Ollama("http://ollama:11434", "gemma3:1b")
    p = client.classify(["INBOX", "@SaneNews"], "a@b.com", "Sale", "deals")
    assert p == Prediction("@SaneNews", 0.8, source="ollama")

    def broken(req, timeout):
        raise ollama.urllib.error.URLError("refused")

    monkeypatch.setattr(ollama.urllib.request, "urlopen", broken)
    assert client.classify(["INBOX"], "a@b.com", "x", "y") is None


def test_clear_receipts_and_newsletters():
    from inbox_sorter.classifier import is_newsletter, is_receipt
    assert is_receipt("Je bestelling #1234 is bevestigd", "Totaal: € 49,95 incl. btw")
    assert is_receipt("Invoice INV-77", "Amount due: $12.00")
    assert not is_receipt("Invoice", "see attached")  # no money or order details
    assert not is_receipt("Lunch?", "Total of 3 people, 12,50 €")  # subject says nothing
    body = "Our weekly newsletter. View this in your browser. Unsubscribe here."
    assert is_newsletter("Weekly news", body, "<https://x/u>", "", "")
    assert is_newsletter("Hello", "hi", "<https://x/u>", "<list.x>", "bulk")
    assert not is_newsletter("Weekly news", body, "", "<list.x>", "bulk")  # no unsubscribe header
    assert not is_newsletter("Your order", "hi", "<https://x/u>", "", "")  # one sign only


def test_content_checks_file_strangers_before_the_ai(store):
    mb = FakeMailbox(["INBOX", "@SaneBulk", NEWS, FALLBACK, BLACKHOLE, "Trash"])
    sorter, mb = make(store, mb, unknown="strict")
    store.set_setting("test", "ai_mode", "off")
    sorter.run_cycle()
    deliver_text(mb, "shop@store.nl", "Bedankt! Totaal € 19,99. Bestelnummer 5521.", "Orderbevestiging 5521")
    mid = deliver_text(mb, "news@paper.com", "Our newsletter. Unsubscribe here.", "This week")
    uid = next(u for u, m in mb.folders["INBOX"].items() if m.message_id == mid)
    mb.folders["INBOX"][uid] = dataclasses.replace(mb.folders["INBOX"][uid], list_unsubscribe="<https://p/u>")
    deliver_text(mb, "promo@ads.com", "buy now", "Sale")  # just bulk-ish text: fallback
    store.add_contacts("test", {"friend@shop.nl"})
    deliver_text(mb, "friend@shop.nl", "Totaal € 5,00", "Your order")  # contacts stay
    sorter.run_cycle()
    assert mb.find("@SaneBulk", "shop@store.nl")
    assert mb.find(NEWS, "news@paper.com")
    assert mb.find(FALLBACK, "promo@ads.com")
    assert mb.find("INBOX", "friend@shop.nl")
    details = {e["sender"]: e["detail"] for e in store.recent_events("test")}
    assert details["shop@store.nl"] == "receipt or invoice" and details["news@paper.com"] == "newsletter"
