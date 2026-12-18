import pytest

from inbox_sorter.config import ConfigError, load_config


def write(tmp_path, text):
    p = tmp_path / "config.yaml"
    p.write_text(text)
    return p


def test_loads_account_with_env_password(tmp_path, monkeypatch):
    monkeypatch.setenv("PW", "secret")
    monkeypatch.delenv("INBOX_SORTER_DRY_RUN", raising=False)
    cfg = load_config(write(tmp_path, """
accounts:
  - name: me
    host: imap.example.com
    username: me@example.com
    password_env: PW
    training_folders: ["@SaneLater"]
    rules:
      - domain: "@Example.org"
        folder: "@SaneLater"
"""))
    acct = cfg.account("me")
    assert acct.password == "secret"
    assert acct.rules[0].domain == "example.org"
    assert cfg.dry_run is True  # safe default
    assert cfg.db_path == tmp_path / "inbox-sorter.sqlite3"


def test_password_file(tmp_path):
    (tmp_path / "pw").write_text("filepw\n")
    cfg = load_config(write(tmp_path, f"""
dry_run: false
accounts:
  - {{name: me, host: h, username: u, password_file: {tmp_path / 'pw'}}}
"""))
    assert cfg.accounts[0].password == "filepw"
    assert cfg.dry_run is False


def test_env_overrides_dry_run(tmp_path, monkeypatch):
    monkeypatch.setenv("INBOX_SORTER_DRY_RUN", "false")
    cfg = load_config(write(tmp_path, "accounts: [{name: a, host: h, username: u, password: p}]"))
    assert cfg.dry_run is False


@pytest.mark.parametrize("text", [
    "accounts: [{name: a, host: h, username: u}]",
    "accounts: [{name: a, host: h, username: u, password: p, rules: [{folder: x}]}]",
])
def test_invalid_configs(tmp_path, text, monkeypatch):
    monkeypatch.delenv("INBOX_SORTER_DRY_RUN", raising=False)
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, text))


def test_config_without_accounts_is_fine(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("accounts: []\n")
    assert load_config(path).accounts == []
