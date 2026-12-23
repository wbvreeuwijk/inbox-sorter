import datetime as dt
import email
import email.policy
from email.message import EmailMessage

import pytest

from inbox_sorter import attachments, cloud, db
from inbox_sorter.db import Store

from test_sorter import TRASH, make, store  # noqa: F401 - store is a fixture


def build(big=2 * 1024 * 1024, small=1000):
    m = EmailMessage()
    m["From"] = "Shop <shop@example.com>"
    m["To"] = "me@home.nl"
    m["Subject"] = "RE: Your invoice 117"
    m["Message-ID"] = "<att1@test>"
    m.set_content("Hello, see attached.")
    m.add_attachment(b"%PDF" + b"x" * big, maintype="application", subtype="pdf", filename="invoice.pdf")
    m.add_attachment(b"y" * small, maintype="text", subtype="plain", filename="notes.txt")
    return m.as_bytes(policy=email.policy.SMTP)


def test_folder_path_and_clean():
    when = dt.datetime(2026, 12, 23)
    assert attachments.folder_path("Mail attachments", ["sender", "month"], "a@b.com", "x", when) == \
        ["Mail attachments", "a@b.com", "2026-12"]
    assert attachments.folder_path("", ["sender_domain", "subject", "date"], "a@b.com", "Fwd: A/B: c?", when) == \
        ["b.com", "A B c", "2026-12-23"]
    assert attachments.clean('re<>port:"2026"/..') == "re port 2026"


def test_large_attachments_are_replaced_with_links():
    msg, found = attachments.large_attachments(build(), 1024 * 1024)
    assert [f.filename for f in found] == ["invoice.pdf"]
    new = attachments.replace_with_links(msg, [(found[0], "https://drive/link", "Mail/a")], "Google Drive")
    parsed = email.message_from_bytes(new, policy=email.policy.default)
    names = [p.get_filename() for p in parsed.iter_attachments()]
    assert "notes.txt" in names and "invoice.pdf" not in names
    assert "https://drive/link" in new.decode()
    assert parsed["X-Inbox-Sorter-Attachments"] == "1 saved to Google Drive"
    assert parsed["Subject"] == "RE: Your invoice 117"
    assert len(new) < 100_000


def test_signed_mail_is_left_alone():
    m = EmailMessage()
    m["Content-Type"] = 'multipart/signed; protocol="application/pkcs7-signature"; boundary="b"'
    m.set_payload("--b\r\n\r\nx\r\n--b--\r\n")
    assert attachments.large_attachments(m.as_bytes(), 1)[1] == []


class FakeDrive:
    def __init__(self, fail=False):
        self.uploads, self.fail = [], fail

    def upload(self, path, filename, data, mime):
        if self.fail:
            raise cloud.CloudError("quota exceeded")
        self.uploads.append((tuple(path), filename, len(data), mime))
        return "id1", "https://drive.example/file/id1"

    def save_cache(self):
        pass


class FakeAttach:
    def __init__(self, drive, enabled=True):
        self._drive, self.enabled = drive, enabled

    def options(self, account):
        return attachments.Options(enabled=self.enabled, provider="google", min_mb=1, root="Mail", levels=["sender_domain", "year"])

    def drive(self, account, provider):
        return self._drive


def _deliver_big(mb):
    raw = build()
    uid = mb.deliver("INBOX", "shop@example.com", message_id="<att1@test>")
    import dataclasses
    mb.folders["INBOX"][uid] = dataclasses.replace(mb.folders["INBOX"][uid], size=len(raw), seen=False,
                                                   subject="RE: Your invoice 117")
    original = mb.fetch_raw
    mb.fetch_raw = lambda folder, uids: {u: raw for u in uids if u == uid and uid in mb.folders[folder]} or original(folder, uids)
    return uid


def test_sorter_saves_attachment_and_swaps_the_message(store):
    sorter, mb = make(store)
    drive = FakeDrive()
    sorter.attachments = FakeAttach(drive)
    sorter.run_cycle()
    uid = _deliver_big(mb)
    sorter.run_cycle()
    assert drive.uploads == [(("Mail", "example.com", "2026"), "invoice.pdf", 2 * 1024 * 1024 + 4, "application/pdf")]
    assert uid not in mb.folders["INBOX"]
    assert mb.find(TRASH, "shop@example.com")  # the original, recoverable
    (copy,) = mb.appended
    assert "https://drive.example/file/id1" in copy.as_string()
    assert mb.find("INBOX", "shop@example.com")  # the copy, sorted next cycle
    (row,) = store.recent_attachments("test")
    assert row["filename"] == "invoice.pdf" and row["path"] == "Mail/example.com/2026"
    assert store.recent_events("test")[0]["action"] == db.ATTACHMENT


def test_failed_upload_leaves_the_mail_alone(store):
    sorter, mb = make(store)
    sorter.attachments = FakeAttach(FakeDrive(fail=True))
    sorter.run_cycle()
    uid = _deliver_big(mb)
    sorter.run_cycle()
    assert uid in mb.folders["INBOX"] and not mb.appended
    assert store.recent_events("test")[0]["action"] == db.ATTACHMENT_FAILED


def test_dry_run_and_disabled_do_nothing(store):
    sorter, mb = make(store, dry_run=True)
    drive = FakeDrive()
    sorter.attachments = FakeAttach(drive)
    sorter.run_cycle()
    _deliver_big(mb)
    sorter.run_cycle()
    assert not drive.uploads and not mb.appended
    sorter2, mb2 = make(Store(":memory:"))
    sorter2.attachments = FakeAttach(drive, enabled=False)
    sorter2.run_cycle()
    _deliver_big(mb2)
    sorter2.run_cycle()
    assert not drive.uploads


# --- cloud clients with a fake HTTP layer ----------------------------------

class FakeHttp:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def __call__(self, method, url, data=None, headers=None, form=False, timeout=0):
        self.calls.append((method, url, data, headers or {}))
        status, hdrs, body = self.responses.pop(0)
        import json
        return status, hdrs, json.dumps(body).encode() if isinstance(body, dict) else body


def _tokens():
    return {"access_token": "a", "refresh_token": "r", "expires_at": 9e12}


def test_google_drive_upload_creates_folders_once(monkeypatch):
    http = FakeHttp([
        (200, {}, {"files": []}),                       # look for "Mail"
        (200, {}, {"id": "F1"}),                         # create it
        (200, {}, {"files": [{"id": "F2"}]}),            # "2026" exists
        (200, {"location": "https://up/1"}, b""),        # start resumable upload
        (200, {}, {"id": "X", "webViewLink": "https://d/X"}),
        (200, {"location": "https://up/2"}, b""),        # second file: folders cached
        (200, {}, {"id": "Y", "webViewLink": "https://d/Y"}),
    ])
    monkeypatch.setattr(cloud, "_http", http)
    drive = cloud.client("google", {}, _tokens(), lambda t: None)
    assert drive.upload(["Mail", "2026"], "a.pdf", b"123", "application/pdf") == ("X", "https://d/X")
    assert drive.upload(["Mail", "2026"], "b.pdf", b"456", "application/pdf")[1] == "https://d/Y"
    assert len(http.calls) == 7
    assert "'F1' in parents" in http.calls[2][1].replace("%27", "'").replace("+", " ")


def test_onedrive_upload_in_chunks(monkeypatch):
    monkeypatch.setattr(cloud, "MS_CHUNK", 4)
    http = FakeHttp([
        (201, {}, {"id": "f"}), (409, {}, {"error": {"code": "nameAlreadyExists"}}),
        (200, {}, {"uploadUrl": "https://up"}),
        (202, {}, {"nextExpectedRanges": ["4-"]}), (201, {}, {"id": "Z", "webUrl": "https://1drv/Z"}),
    ])
    monkeypatch.setattr(cloud, "_http", http)
    drive = cloud.client("onedrive", {}, _tokens(), lambda t: None)
    assert drive.upload(["Mail", "a b"], "x.pdf", b"1234567", "application/pdf") == ("Z", "https://1drv/Z")
    assert "root:/Mail/a%20b/x.pdf:/createUploadSession" in http.calls[2][1]
    assert http.calls[3][3]["Content-Range"] == "bytes 0-3/7"
    assert http.calls[4][3]["Content-Range"] == "bytes 4-6/7"


def test_token_refresh_and_device_flow(monkeypatch):
    saved = []
    http = FakeHttp([
        (200, {}, {"access_token": "new", "expires_in": 3600}),   # refresh
        (200, {"location": "https://up"}, b""), (200, {}, {"id": "X"}),
    ])
    monkeypatch.setattr(cloud, "_http", http)
    drive = cloud.client("google", {"google_client_id": "c"}, {"access_token": "old", "refresh_token": "r", "expires_at": 0}, saved.append)
    drive.folders["Mail"] = "F"
    drive.upload(["Mail"], "a", b"1", "text/plain")
    assert saved[0]["access_token"] == "new" and saved[0]["refresh_token"] == "r"

    http = FakeHttp([
        (200, {}, {"device_code": "D", "user_code": "ABCD", "verification_url": "https://google.com/device", "interval": 5, "expires_in": 900}),
        (428, {}, {"error": "authorization_pending"}),
        (200, {}, {"access_token": "a", "refresh_token": "r", "expires_in": 3600}),
    ])
    monkeypatch.setattr(cloud, "_http", http)
    flow = cloud.start_sign_in("google", {"google_client_id": "c"})
    assert flow["user_code"] == "ABCD" and flow["url"] == "https://google.com/device"
    with pytest.raises(cloud.Pending):
        cloud.finish_sign_in("google", {"google_client_id": "c"}, "D")
    assert cloud.finish_sign_in("google", {"google_client_id": "c"}, "D")["refresh_token"] == "r"
    with pytest.raises(cloud.CloudError):
        cloud.start_sign_in("onedrive", {})
