import base64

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
    return app.test_client(), store


AUTH = {"Authorization": "Basic " + base64.b64encode(b"admin:pw").decode()}
POST = {**AUTH, "Origin": "http://localhost"}


def test_requires_login(setup):
    client, _ = setup
    assert client.get("/").status_code == 401
    assert client.get("/healthz").status_code == 200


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
    assert client.post("/rules", headers={**AUTH, "Origin": "https://evil.example"}, data=data).status_code == 403
    assert client.post("/rules", headers=AUTH, data=data).status_code == 403
    assert store.get_rule("me", "sender", "a@b.com") is None


def test_other_pages(setup):
    client, store = setup
    store.record_unsubscribe("me", "x@y.com", "web", "https://y.com/u", "manual")
    assert b"Open unsubscribe page" in client.get("/unsubscribes", headers=AUTH).data
    assert client.get("/activity", headers=AUTH).status_code == 200
