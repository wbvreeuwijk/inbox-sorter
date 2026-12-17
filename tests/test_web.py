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
    client.post("/archive", headers=POST, data={"account": "me", "folder": "@SaneLater", "days": "30"})
    assert store.folder_expiry("me") == {"@SaneLater": 30}
    r = client.post("/archive", headers=POST, data={"account": "me", "folder": "@SaneLater", "days": "abc"})
    assert b"between 1 and 36500" in client.get(r.headers["Location"]).data
    client.post("/archive", headers=POST, data={"account": "me", "folder": "@SaneLater", "days": ""})
    assert store.folder_expiry("me") == {}
    # The inbox and unknown folders can't expire.
    client.post("/archive", headers=POST, data={"account": "me", "folder": "INBOX", "days": "5"})
    client.post("/archive", headers=POST, data={"account": "me", "folder": "Elsewhere", "days": "5"})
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
