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


def test_archive_settings(setup):
    client, store = setup
    store.sync_archive_folders("me", ["@SaneArchive2023", "@SaneArchive"])
    page = client.get("/archive", headers=AUTH)
    assert b"@SaneArchive2023" in page.data
    client.post("/archive", headers=POST, data={"account": "me", "folder": "@SaneArchive2023", "mode": "date", "value": "2024-01-01"})
    client.post("/archive", headers=POST, data={"account": "me", "folder": "@SaneArchive", "mode": "days", "value": "365"})
    settings = {s["folder"]: (s["mode"], s["value"]) for s in store.archive_settings("me")}
    assert settings == {"@SaneArchive": ("days", "365"), "@SaneArchive2023": ("date", "2024-01-01")}
    r = client.post("/archive", headers=POST, data={"account": "me", "folder": "@SaneArchive", "mode": "days", "value": "abc"})
    assert b"number of days" in client.get(r.headers["Location"]).data
    client.post("/archive", headers=POST, data={"account": "me", "folder": "@SaneArchive", "mode": ""})
    assert dict((s["folder"], s["mode"]) for s in store.archive_settings("me"))["@SaneArchive"] is None
    # Folders that aren't archive folders on the server can't be set.
    client.post("/archive", headers=POST, data={"account": "me", "folder": "@SaneLater", "mode": "days", "value": "5"})
    assert "@SaneLater" not in [s["folder"] for s in store.archive_settings("me")]
