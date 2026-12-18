import threading
import time

import pytest

from inbox_sorter import accounts as accounts_mod, cli, secretbox
from inbox_sorter.accounts import Registry
from inbox_sorter.config import AccountConfig, Config, WebConfig
from inbox_sorter.db import Store
from inbox_sorter.web import create_app, hash_password

ORIGIN = {"Origin": "http://localhost"}


@pytest.fixture
def env(tmp_path):
    store = Store(":memory:")
    acct = AccountConfig(name="bas", host="imap.home", username="bas@home.nl", password="p")
    config = Config(data_dir=tmp_path, accounts=[acct], web=WebConfig(password="adminpw"))
    store.set_account_folders("bas", ["INBOX", "@SaneLater"], None)
    app = create_app(config, store)
    app.testing = True
    return config, store, app


def login(app, user, pw):
    client = app.test_client()
    r = client.post("/login", headers=ORIGIN, data={"username": user, "password": pw, "next": "/"})
    assert r.status_code == 302 and r.headers["Location"] == "/", r.data
    return client


def add_account(client, **fields):
    data = {"action": "save", "preset": "gmail", "username": "anna@gmail.com", "password": "abcd efgh ijkl mnop",
            "host": "imap.gmail.com", "port": "993", "security": "ssl", "smtp_host": "smtp.gmail.com",
            "smtp_port": "465", "unknown_senders": "strict"}
    data.update(fields)
    return client.post("/accounts", headers=ORIGIN, data=data, follow_redirects=True)


def test_secretbox_roundtrip_and_key_file(tmp_path):
    key = secretbox.load_key(tmp_path)
    assert secretbox.load_key(tmp_path) == key and (tmp_path / "secret.key").stat().st_mode & 0o777 == 0o600
    token = secretbox.encrypt(key, "geheim")
    assert "geheim" not in token and secretbox.decrypt(key, token) == "geheim"
    with pytest.raises(secretbox.SecretError):
        secretbox.decrypt(b"x" * 32, token)


def test_admin_adds_user_who_only_sees_own_accounts(env):
    config, store, app = env
    admin = login(app, "admin", "adminpw")
    admin.post("/users", headers=ORIGIN, data={"action": "add", "username": "anna", "password": "anna-pass1"})
    assert store.get_user("anna")
    anna = login(app, "anna", "anna-pass1")
    # No accounts yet: the dashboard sends her to the Accounts page.
    assert anna.get("/").headers["Location"].endswith("/accounts")
    page = add_account(anna)
    assert b"Saved anna@gmail.com" in page.data
    registry = Registry(config, store)
    acct = registry.get("anna@gmail.com")
    assert acct.password == "abcdefghijklmnop"  # app password spaces removed
    assert acct.smtp.host == "smtp.gmail.com" and acct.trash_folder is None
    raw = store.stored_accounts()[0]
    assert raw["owner"] == "anna" and "abcd" not in raw["password"]
    # Each user sees only their own accounts.
    assert registry.names_for("anna") == ["anna@gmail.com"]
    assert registry.names_for("admin") == ["bas"]
    assert anna.get("/rules?account=bas").status_code == 404
    assert anna.get("/rules?account=anna@gmail.com").status_code == 200
    assert b"bas@home.nl" not in anna.get("/accounts").data
    assert anna.get("/users").status_code == 403
    # Admin sees users but not Anna's mail settings.
    assert b"anna@gmail.com" in admin.get("/users").data
    assert admin.get("/rules?account=anna@gmail.com").status_code == 404


def test_edit_keeps_password_and_delete_removes_data(env):
    config, store, app = env
    admin = login(app, "admin", "adminpw")
    add_account(admin, username="me@kpn.nl", preset="kpn", host="imap.kpnmail.nl", password="pw1", trash="1")
    registry = Registry(config, store)
    assert registry.get("me@kpn.nl").trash_folder == "auto"
    admin.post("/accounts", headers=ORIGIN, data={
        "action": "save", "existing": "me@kpn.nl", "preset": "kpn", "username": "me@kpn.nl", "password": "",
        "host": "imap.kpnmail.nl", "port": "993", "security": "ssl"})
    assert registry.get("me@kpn.nl").password == "pw1"
    store.set_rule("me@kpn.nl", "sender", "x@y.com", "@SaneLater", "trained")
    page = admin.post("/accounts", headers=ORIGIN, follow_redirects=True,
                      data={"action": "delete", "existing": "me@kpn.nl"})
    assert b"Tick the box" in page.data and store.get_rule("me@kpn.nl", "sender", "x@y.com")
    admin.post("/accounts", headers=ORIGIN, data={"action": "delete", "existing": "me@kpn.nl", "confirm": "1"})
    assert store.get_rule("me@kpn.nl", "sender", "x@y.com") is None
    assert [a.name for a in registry.all()] == ["bas"]
    # Accounts from config.yaml can't be changed here.
    assert b"in config.yaml" in admin.get("/accounts").data


def test_test_connection_keeps_the_form(env, monkeypatch):
    config, store, app = env
    monkeypatch.setattr("inbox_sorter.web.test_connection", lambda a: (False, "Could not log in to imap.gmail.com: nope"))
    admin = login(app, "admin", "adminpw")
    page = add_account(admin, action="test", username="kees@gmail.com")
    assert b"Could not log in" in page.data and b'value="kees@gmail.com"' in page.data
    assert Registry(config, store).names_for(None) == ["bas"]  # nothing saved


def test_users_change_password_and_admin_deletes_user(env):
    config, store, app = env
    admin = login(app, "admin", "adminpw")
    admin.post("/users", headers=ORIGIN, data={"action": "add", "username": "kees", "password": "kees-pass1"})
    kees = login(app, "kees", "kees-pass1")
    add_account(kees, username="kees@gmail.com")
    page = kees.post("/password", headers=ORIGIN, follow_redirects=True,
                     data={"current": "kees-pass1", "new": "new-pass-22", "again": "new-pass-22"})
    assert b"Password changed" in page.data
    login(app, "kees", "new-pass-22")
    # Bad requests are refused.
    assert b"already exists" in admin.post("/users", headers=ORIGIN, follow_redirects=True,
                                            data={"action": "add", "username": "admin", "password": "x" * 9}).data
    admin.post("/users", headers=ORIGIN, data={"action": "delete", "username": "kees", "confirm": "1"})
    assert store.get_user("kees") is None and Registry(config, store).names_for("kees") == []


def test_supervisor_follows_account_changes(env, monkeypatch):
    config, store, app = env
    seen = []

    def fake_run(config, account, store, stop, once):
        seen.append(("start", account.name, account.password))
        while not stop.is_set():
            time.sleep(0.01)
        seen.append(("stop", account.name))

    monkeypatch.setattr(cli, "run_account", fake_run)
    registry = Registry(config, store)
    stop = threading.Event()
    sup = cli.Supervisor(config, store, registry, stop)
    sup.sync()
    time.sleep(0.05)
    assert ("start", "bas", "p") in seen
    registry.save("admin", AccountConfig(name="x", host="h", username="x@h", password="one"), "other")
    sup.sync()
    time.sleep(0.05)
    assert ("start", "x", "one") in seen
    registry.save("admin", AccountConfig(name="x", host="h", username="x@h", password="two"), "other")
    sup.sync()  # stops the old worker
    time.sleep(0.1)
    sup.sync()  # starts the new one
    time.sleep(0.05)
    assert ("stop", "x") in seen and ("start", "x", "two") in seen
    registry.delete("x")
    sup.sync()
    time.sleep(0.1)
    assert seen.count(("stop", "x")) == 2
    stop.set()
