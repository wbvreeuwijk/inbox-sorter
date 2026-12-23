import pytest

from inbox_sorter.config import AccountConfig, Config, WebConfig
from inbox_sorter.db import Store
from inbox_sorter.web import create_app


@pytest.fixture
def setup(tmp_path):
    store = Store(":memory:")
    acct = AccountConfig(name="me", host="h", username="u", password="p",
                         training_folders=["@SaneLater"], blackhole_folder="@SaneBlackHole")
    config = Config(data_dir=tmp_path, accounts=[acct], web=WebConfig(password="pw"))
    store.set_account_folders("me", ["INBOX", "@SaneLater", "@SaneBlackHole"], "@SaneBlackHole")
    app = create_app(config, store)
    app.testing = True
    client = app.test_client()
    r = client.post("/login", headers=ORIGIN, data={"username": "admin", "password": "pw", "next": "/"})
    assert r.status_code == 302 and r.headers["Location"] == "/"
    return client, store


ORIGIN = {"Origin": "http://localhost"}
AUTH = {}
POST = ORIGIN


def test_requires_login(tmp_path):
    store = Store(":memory:")
    acct = AccountConfig(name="me", host="h", username="u", password="p")
    config = Config(data_dir=tmp_path, accounts=[acct], web=WebConfig(password="pw"))
    client = create_app(config, store).test_client()
    r = client.get("/rules?account=me")
    assert r.status_code == 302 and "/login?next=/rules" in r.headers["Location"]
    assert b"Log in" in client.get("/login").data
    assert client.get("/healthz").status_code == 200
    bad = client.post("/login", headers=ORIGIN, data={"username": "admin", "password": "nope"})
    assert b"Wrong username or password" in bad.data
    # A login must not redirect off-site.
    ok = client.post("/login", headers=ORIGIN, data={"username": "admin", "password": "pw", "next": "//evil.example"})
    assert ok.headers["Location"] == "/"
    assert client.get("/").status_code == 200
    client.post("/logout", headers=ORIGIN)
    assert client.get("/").status_code == 302
    # The signing key is kept, so logins survive a restart.
    assert (tmp_path / "web-secret.key").exists()


def test_dashboard_renders(setup):
    client, store = setup
    store.log_event("me", "moved", "a@b.com", "@SaneLater")
    store.set_rule("me", "sender", "a@b.com", "@SaneLater", "trained")
    page = client.get("/", headers=AUTH)
    assert page.status_code == 200
    assert b"a@b.com" in page.data and b"Messages filed per day" in page.data


def test_add_update_delete_rule(setup):
    client, store = setup
    r = client.post("/rules", headers=POST, data={
        "account": "me", "action": "add", "kind": "domain", "value": "@Shop.com", "folder": "@SaneLater"})
    assert r.status_code == 302
    assert store.get_rule("me", "domain", "shop.com").folder == "@SaneLater"

    client.post("/rules", headers=POST, data={
        "account": "me", "action": "update", "kind": "domain", "value": "shop.com", "folder": "@SaneBlackHole"})
    assert store.get_rule("me", "domain", "shop.com").folder == "@SaneBlackHole"

    assert b"shop.com" in client.get("/rules?account=me", headers=AUTH).data

    client.post("/rules", headers=POST, data={
        "account": "me", "action": "delete", "kind": "domain", "value": "shop.com"})
    assert store.get_rule("me", "domain", "shop.com") is None


def test_rejects_unknown_folder_and_cross_site_posts(setup):
    client, store = setup
    data = {"account": "me", "action": "add", "kind": "sender", "value": "a@b.com", "folder": "Archive"}
    client.post("/rules", headers=POST, data=data)
    assert store.get_rule("me", "sender", "a@b.com") is None
    data["folder"] = "@SaneLater"
    assert client.post("/rules", headers={"Origin": "https://evil.example"}, data=data).status_code == 403
    assert client.post("/rules", data=data).status_code == 403
    assert store.get_rule("me", "sender", "a@b.com") is None


def test_other_pages(setup):
    client, store = setup
    store.record_unsubscribe("me", "x@y.com", "web", "https://y.com/u", "manual")
    assert b"Open unsubscribe page" in client.get("/unsubscribes", headers=AUTH).data
    assert client.get("/activity", headers=AUTH).status_code == 200


def test_expiry_settings(setup):
    client, store = setup
    page = client.get("/archive", headers=AUTH)
    assert b"@SaneLater" in page.data and b"no <code>@SaneArchive</code> folder" in page.data
    client.post("/archive", headers=POST, data={"account": "me", "folder": "@SaneLater", "action": "archive", "days": "30"})
    assert store.folder_expiry("me") == {"@SaneLater": 30}
    r = client.post("/archive", headers=POST, data={"account": "me", "folder": "@SaneLater", "action": "archive", "days": "abc"})
    assert b"between 1 and 36500" in client.get(r.headers["Location"]).data
    client.post("/archive", headers=POST, data={"account": "me", "folder": "@SaneLater", "action": "keep", "days": "30"})
    assert store.folder_expiry("me") == {}
    # The inbox and unknown folders can't expire.
    client.post("/archive", headers=POST, data={"account": "me", "folder": "INBOX", "action": "archive", "days": "5"})
    client.post("/archive", headers=POST, data={"account": "me", "folder": "Elsewhere", "action": "archive", "days": "5"})
    assert store.folder_expiry("me") == {}


def test_password_is_cleaned_and_can_be_reset(tmp_path, monkeypatch):
    from inbox_sorter.config import load_config
    from inbox_sorter.web import PASSWORD_FILE, hash_password

    monkeypatch.setenv("IMAP_PW", "x")
    monkeypatch.setenv("WEB_PASSWORD", "'secret1'\r")  # quotes and a Windows line ending
    cfg = tmp_path / "config.yaml"
    cfg.write_text("web: {password_env: WEB_PASSWORD}\naccounts: [{name: a, host: h, username: u, password_env: IMAP_PW}]\n")
    config = load_config(cfg)
    assert config.web.password == "secret1"

    client = create_app(config, Store(":memory:")).test_client()
    assert client.post("/login", data={"username": " Admin ", "password": "secret1"}).status_code == 302
    assert client.get("/").status_code == 200

    # A password set with `inbox-sorter set-password` replaces the one from .env.
    (tmp_path / PASSWORD_FILE).write_text(hash_password("newpass1"))
    client2 = create_app(config, Store(":memory:")).test_client()
    assert b"Wrong" in client2.post("/login", data={"username": "admin", "password": "secret1"}).data
    assert client2.post("/login", data={"username": "admin", "password": "newpass1"}).status_code == 302


def test_forms_work_without_origin_header_using_the_token(setup):
    client, store = setup
    page = client.get("/rules?account=me").data.decode()
    token = page.split('name="csrf" value="')[1].split('"')[0]
    data = {"account": "me", "action": "add", "kind": "sender", "value": "a@b.com", "folder": "@SaneLater"}
    assert client.post("/rules", data=data).status_code == 403  # neither token nor origin
    assert client.post("/rules", data={**data, "csrf": token}).status_code == 302
    assert store.get_rule("me", "sender", "a@b.com").folder == "@SaneLater"


def test_unknown_sender_setting(setup):
    client, store = setup
    assert b"Unknown senders" in client.get("/rules?account=me").data
    client.post("/settings/unknown", headers=POST, data={"account": "me", "mode": "bulk"})
    assert store.get_setting("me", "unknown_senders") == "bulk"
    assert client.post("/settings/unknown", headers=POST, data={"account": "me", "mode": "x"}).status_code == 400


def test_subject_rule_from_the_web(setup):
    client, store = setup
    client.post("/rules", headers=POST, data={
        "account": "me", "action": "add", "kind": "subject", "value": "  Your Invoice ", "folder": "@SaneLater"})
    (rule,) = store.subject_rules("me")
    assert rule.value == "your invoice" and rule.folder == "@SaneLater"
    page = client.post("/rules", headers=POST, follow_redirects=True, data={
        "account": "me", "action": "add", "kind": "subject", "value": "ab", "folder": "@SaneLater"})
    assert b"at least 3 characters" in page.data


def test_settings_page(setup):
    from inbox_sorter import settings
    client, store = setup
    store.set_setting("me", "special_folders", "@SaneCC,@SaneSnooze3h")
    page = client.get("/settings?account=me")
    assert b"Daily Digest" in page.data and b"@SaneSnooze3h" in page.data
    form = {s.key: str(s.default) for s in settings.SETTINGS if s.kind == "int"}
    form.update({"account": "me", "digest_enabled": "0", "auto_replies": "1", "cc_folder": "0", "digest_hour": "18"})
    client.post("/settings", headers=POST, data=form)
    assert settings.get(store, "me", "digest_hour") == 18
    assert settings.get(store, "me", "digest_enabled") is False
    assert settings.get(store, "me", "auto_replies") is True
    form["digest_hour"] = "25"
    page = client.post("/settings", headers=POST, data=form, follow_redirects=True)
    assert b"use 0 to 23" in page.data
    assert settings.get(store, "me", "digest_hour") == 18


def test_snoozed_noreplies_and_deepclean_pages(setup):
    import datetime as dt
    client, store = setup
    store.snooze("me", "<a@x>", "@SaneTomorrow", "2026-12-18 07:00:00", "a@x.com", "Call back")
    assert b"Call back" in client.get("/snoozed?account=me").data
    sent = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=5)).strftime("%Y-%m-%d %H:%M:%S")
    store.track_sent("me", "<s@me>", sent, "boss@work.com", "Raise?", 7)
    assert b"Raise?" in client.get("/noreplies?account=me").data
    client.post("/deepclean", headers=POST, data={"account": "me", "action": "scan"})
    store.set_deepclean("me", [{"sender": "deals@shop.com", "count": 40, "unread": 38, "latest": "2026-12-01", "bulk": 1}])
    page = client.get("/deepclean?account=me")
    assert b"deals@shop.com" in page.data and b"waiting" in page.data
    client.post("/deepclean", headers=POST, data={
        "account": "me", "action": "move", "sender": "deals@shop.com", "folder": "@SaneBlackHole", "rule": "1"})
    jobs = store.pending_jobs("me")
    assert jobs[-1]["kind"] == "deepclean_move"
    assert jobs[-1]["payload"] == {"sender": "deals@shop.com", "folder": "@SaneBlackHole", "rule": True}
    page = client.post("/deepclean", headers=POST, follow_redirects=True, data={
        "account": "me", "action": "move", "sender": "deals@shop.com", "folder": "INBOX"})
    assert b"Pick a sender and an @-folder" in page.data


def test_ai_settings(setup):
    from inbox_sorter import settings
    client, store = setup
    store.add_ai_sample("me", "<a@x>", "INBOX", ["hello", "there"], "seed")
    page = client.get("/settings?account=me")
    assert b"Local AI model" in page.data and b"Suggest only" in page.data and b"not set up" in page.data
    form = {s.key: str(s.default) for s in settings.SETTINGS if s.kind == "int"}
    form.update({"account": "me", "ai_mode": "on", "ai_confidence": "90"})
    client.post("/settings", headers=POST, data=form)
    assert settings.get(store, "me", "ai_mode") == "on"
    form["ai_mode"] = "maybe"
    assert b"pick one of the options" in client.post("/settings", headers=POST, data=form, follow_redirects=True).data
    client.post("/settings/ai-reset", headers=POST, data={"account": "me"})
    assert store.ai_sample_counts("me") == {}
    store.log_event("me", "ai", "x@y.com", "@SaneLater", "AI 91% sure")
    assert b"Filed by AI" in client.get("/activity?account=me").data


def test_checkboxes_save_like_a_browser_sends_them(setup):
    from werkzeug.datastructures import MultiDict
    from inbox_sorter import settings
    client, store = setup
    fields = [("account", "me")]
    for s in settings.SETTINGS:
        if s.kind == "bool":
            fields.append((s.key, "0"))  # the hidden field comes first
            if s.key in ("ollama", "digest_enabled"):
                fields.append((s.key, "1"))  # ticked
        else:
            fields.append((s.key, str(s.default)))
    client.post("/settings", headers=POST, data=MultiDict(fields))
    assert settings.get(store, "me", "ollama") is True
    assert settings.get(store, "me", "digest_enabled") is True
    assert settings.get(store, "me", "cc_folder") is False


def test_favicon_is_served_without_login(tmp_path):
    from inbox_sorter.config import AccountConfig, Config, WebConfig
    store = Store(":memory:")
    acct = AccountConfig(name="me", host="h", username="u", password="p")
    client = create_app(Config(data_dir=tmp_path, accounts=[acct], web=WebConfig(password="pw")), store).test_client()
    r = client.get("/favicon.ico")
    assert r.status_code == 200 and r.data[:4] == b"\x00\x00\x01\x00"
    assert client.get("/static/favicon.svg").status_code == 200
    assert b"favicon.svg" in client.get("/login").data


def test_delete_after_days_and_sender_subject_rules(setup):
    client, store = setup
    client.post("/archive", headers=POST, data={"account": "me", "folder": "@SaneLater", "action": "archive", "days": "30"})
    client.post("/archive", headers=POST, data={"account": "me", "folder": "@SaneLater", "action": "delete", "days": "365"})
    # Archive or delete, never both.
    assert store.folder_expiry("me") == {} and store.folder_delete("me") == {"@SaneLater": 365}
    page = client.get("/archive", headers=AUTH).data
    assert b"delete after 365 days" in page and b"Archive &amp; delete" in page
    client.post("/archive", headers=POST, data={"account": "me", "folder": "@SaneLater", "action": "keep"})
    assert store.folder_delete("me") == {} and store.folder_expiry("me") == {}
    # The archive folder itself can only delete.
    store.set_account_folders("me", ["INBOX", "@SaneLater"], None, "@SaneArchive")
    client.post("/archive", headers=POST, data={"account": "me", "folder": "@SaneArchive", "action": "archive", "days": "5"})
    assert store.folder_expiry("me") == {} and store.folder_delete("me") == {}
    client.post("/archive", headers=POST, data={"account": "me", "folder": "@SaneArchive", "action": "delete", "days": "400"})
    assert store.folder_delete("me") == {"@SaneArchive": 400}

    client.post("/rules", headers=POST, data={"account": "me", "action": "add", "kind": "sender_subject",
                                              "value": "Shop@Example.com | Invoice", "folder": "@SaneLater"})
    (rule,) = store.sender_subject_rules("me", "shop@example.com")
    assert rule.value == "shop@example.com|invoice"
    rules = client.get("/rules?account=me", headers=AUTH).data
    assert b"with subject like" in rules and b"sender + subject" in rules
    r = client.post("/rules", headers=POST, data={"account": "me", "action": "add", "kind": "sender_subject",
                                                  "value": "no-bar", "folder": "@SaneLater"})
    assert b"sender | subject words" in client.get(r.headers["Location"]).data


def test_activity_events_filters_and_log(setup):
    client, store = setup
    store.log_event("me", "moved", "a@shop.com", "@SaneLater", "rule", subject="Your order 123")
    store.log_event("me", "learned", "b@else.com", "@SaneLater", "trained")
    page = client.get("/activity?account=me").data
    assert b"Your order 123" in page and b"b@else.com" in page
    page = client.get("/activity?account=me&action=moved").data
    assert b"a@shop.com" in page and b"b@else.com" not in page
    page = client.get("/activity?account=me&q=order").data
    assert b"a@shop.com" in page and b"b@else.com" not in page

    import logging
    from inbox_sorter import logbook
    handler = logbook.DbLogHandler(store)
    logger = logging.getLogger("inbox_sorter.test")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.info("[%s] Moving %s -> %s", "me", "a@shop.com", "@SaneLater")
    logger.warning("[%s] Something odd <b>", "other")
    logger.info("Starting inbox-sorter")
    handler.flush()
    logger.removeHandler(handler)
    page = client.get("/activity?account=me&tab=log").data
    assert b"Moving a@shop.com -&gt; @SaneLater" in page
    assert b"Something odd" not in page  # another account
    assert b"Starting inbox-sorter" in page  # the admin sees general lines
    data = client.get("/activity/log.json?account=me").get_json()
    first = data["lines"][0]["id"]
    assert [l["message"] for l in data["lines"]] == ["Moving a@shop.com -> @SaneLater", "Starting inbox-sorter"]
    assert client.get(f"/activity/log.json?account=me&after={first}").get_json()["lines"][0]["message"] == "Starting inbox-sorter"


def test_log_is_trimmed():
    store = Store(":memory:")
    store.add_log_lines([("me", "2026-12-23 07:00:00", "INFO", f"line {i}") for i in range(30)], keep=10)
    lines = store.log_lines(["me"])
    assert len(lines) == 10 and lines[-1]["message"] == "line 29"


def test_attachments_page_and_sign_in(setup, monkeypatch):
    client, store = setup
    from inbox_sorter import cloud
    page = client.get("/attachments?account=me").data
    assert b"Save large attachments" in page and b"Cloud apps (admin)" in page and b"not available yet" in page
    client.post("/attachments/app", headers=POST, data={"account": "me", "google_client_id": "cid", "google_client_secret": "S3CRETVALUE"})
    client.post("/attachments/app", headers=POST, data={"account": "me", "google_client_id": "cid", "google_client_secret": ""})
    page = client.get("/attachments?account=me").data
    assert b"cid" in page and b"S3CRETVALUE" not in page and b"saved; leave empty" in page
    # Turning it on before connecting keeps it off.
    client.post("/attachments", headers=POST, data={"account": "me", "enabled": ["0", "1"], "provider": "google",
                                                    "min_mb": "2", "root": "Mail", "level1": "sender", "level2": "year"})
    assert b"switched off until Google Drive is connected" in client.get("/attachments?account=me").data

    monkeypatch.setattr(cloud, "start_sign_in", lambda p, app: {
        "provider": p, "user_code": "WXYZ", "url": "https://google.com/device", "device_code": "D",
        "interval": 5, "expires_at": 9e12})
    client.post("/attachments/connect", headers=POST, data={"account": "me", "provider": "google"})
    assert b"WXYZ" in client.get("/attachments?account=me").data

    def pending(*a):
        raise cloud.Pending()
    monkeypatch.setattr(cloud, "finish_sign_in", pending)
    assert client.get("/attachments/poll?account=me").get_json() == {"state": "waiting"}
    monkeypatch.setattr(cloud, "finish_sign_in", lambda *a: {"access_token": "a", "refresh_token": "r", "expires_at": 1})
    assert client.get("/attachments/poll?account=me").get_json() == {"state": "done"}
    page = client.get("/attachments?account=me").data
    assert b"connected" in page and b"WXYZ" not in page
    client.post("/attachments", headers=POST, data={"account": "me", "enabled": ["0", "1"], "provider": "google",
                                                    "min_mb": "2", "root": "Mail", "level1": "sender", "level2": "year"})
    raw = store.get_setting("me", "attachments")
    assert '"enabled": true' in raw and '"levels": ["sender", "year"]' in raw
    assert "refresh_token" not in store.get_setting("me", "cloud_tokens_google")
    client.post("/attachments/disconnect", headers=POST, data={"account": "me", "provider": "google"})
    assert '"enabled": false' in store.get_setting("me", "attachments")


def test_attachments_browser_sign_in(setup, monkeypatch):
    client, store = setup
    from urllib.parse import parse_qs, urlsplit
    from inbox_sorter import cloud
    client.post("/attachments/app", headers=POST, data={"account": "me", "google_web_client_id": "web-id",
                                                        "google_web_client_secret": "web-secret"})
    page = client.get("/attachments?account=me").data
    assert b"Connect Google Drive" in page
    r = client.post("/attachments/connect", headers=POST, data={"account": "me", "provider": "google", "mode": "browser"})
    url = urlsplit(r.headers["Location"])
    q = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert url.netloc == "accounts.google.com" and q["client_id"] == "web-id"
    assert q["redirect_uri"] == "https://wbvreeuwijk.github.io/inbox-sorter/oauth/"
    assert q["code_challenge_method"] == "S256" and q["scope"].endswith("drive.file")
    state = cloud.decode_state(q["state"])
    assert state["r"] == "http://localhost/attachments/oauth/callback"

    seen = {}
    def exchange(provider, app, code, verifier):
        seen.update(provider=provider, code=code, secret=app["google_web_client_secret"], verifier=verifier)
        return {"access_token": "a", "refresh_token": "r", "expires_at": 1, "flow": "browser"}
    monkeypatch.setattr(cloud, "exchange_code", exchange)
    # A forged state is refused.
    bad = cloud.encode_state(state["r"], "other")
    r = client.get(f"/attachments/oauth/callback?code=C&state={bad}")
    assert b"come from this page" in client.get(r.headers["Location"]).data and not seen
    client.post("/attachments/connect", headers=POST, data={"account": "me", "provider": "google", "mode": "browser"})
    with client.session_transaction() as sess:
        nonce = sess["oauth"]["nonce"]
    r = client.get(f"/attachments/oauth/callback?code=C&state={cloud.encode_state(state['r'], nonce)}")
    assert seen["code"] == "C" and seen["secret"] == "web-secret" and len(seen["verifier"]) >= 43
    assert b"Google Drive is connected" in client.get(r.headers["Location"]).data
    assert store.get_setting("me", "cloud_tokens_google")
