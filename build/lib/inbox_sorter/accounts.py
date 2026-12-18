"""All mail accounts: those in config.yaml plus those added in the web UI."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import re
from dataclasses import dataclass

from . import secretbox
from .config import AccountConfig, AsspConfig, Config, ConfigError, SmtpConfig
from .db import Store

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Preset:
    key: str
    label: str
    host: str
    port: int = 993
    smtp_host: str = ""
    smtp_port: int = 465
    trash: str = ""  # "auto": find the folder the server marks as Trash
    help: str = ""
    app_password: bool = False  # strip the spaces Google and others show in app passwords


PRESETS = (
    Preset("gmail", "Gmail", "imap.gmail.com", 993, "smtp.gmail.com", 465, "auto",
           "Use an app password: turn on 2-Step Verification, then create one at myaccount.google.com/apppasswords. "
           "Create the @-folders as labels in Gmail.", app_password=True),
    Preset("outlook", "Outlook.com / Hotmail", "outlook.office365.com", 993, "smtp-mail.outlook.com", 587, "auto",
           "Microsoft may require an app password or may block password sign-in for some accounts."),
    Preset("icloud", "iCloud Mail", "imap.mail.me.com", 993, "smtp.mail.me.com", 587, "auto",
           "Use an app-specific password from account.apple.com.", app_password=True),
    Preset("yahoo", "Yahoo Mail", "imap.mail.yahoo.com", 993, "smtp.mail.yahoo.com", 465, "auto",
           "Use an app password from Yahoo's account security page.", app_password=True),
    Preset("kpn", "KPN Mail", "imap.kpnmail.nl", 993, "smtp.kpnmail.nl", 465, "auto"),
    Preset("ziggo", "Ziggo Mail", "imap.ziggo.nl", 993, "smtp.ziggo.nl", 587, "auto"),
    Preset("other", "Other (IMAP)", "", 993),
)
PRESET_BY_KEY = {p.key: p for p in PRESETS}

NAME_RE = re.compile(r"^[A-Za-z0-9@._+-]{1,64}$")
EDITABLE = ("host", "port", "ssl", "starttls", "username", "trash_folder", "sent_folder", "smtp", "preset",
            "addresses", "blackhole_folder")


def account_to_data(acct: AccountConfig, preset: str = "other") -> dict:
    data = {
        "host": acct.host, "port": acct.port, "ssl": acct.ssl, "starttls": acct.starttls,
        "username": acct.username, "trash_folder": acct.trash_folder, "sent_folder": acct.sent_folder,
        "blackhole_folder": acct.blackhole_folder, "addresses": list(acct.addresses), "preset": preset,
        "unknown_senders": acct.unknown_senders,
    }
    if acct.smtp:
        data["smtp"] = {"host": acct.smtp.host, "port": acct.smtp.port, "ssl": acct.smtp.ssl,
                        "starttls": acct.smtp.starttls, "auth": acct.smtp.auth,
                        "username": acct.smtp.username}
    if acct.assp:
        data["assp"] = dataclasses.asdict(acct.assp)
    return data


def data_to_account(name: str, data: dict, password: str, smtp_password: str | None = None) -> AccountConfig:
    smtp = None
    if data.get("smtp") and data["smtp"].get("host"):
        s = data["smtp"]
        smtp = SmtpConfig(host=s["host"], username=s.get("username") or data["username"],
                          password=smtp_password or password,
                          port=int(s.get("port", 465)), ssl=bool(s.get("ssl", True)),
                          starttls=bool(s.get("starttls", False)), auth=bool(s.get("auth", True)))
    assp = AsspConfig(**{k: v for k, v in data["assp"].items() if k in AsspConfig.__dataclass_fields__}) \
        if data.get("assp") else None
    return AccountConfig(
        name=name, host=data["host"], username=data["username"], password=password,
        port=int(data.get("port", 993)), ssl=bool(data.get("ssl", True)), starttls=bool(data.get("starttls", False)),
        trash_folder=data.get("trash_folder") or None, sent_folder=data.get("sent_folder") or None,
        blackhole_folder=data.get("blackhole_folder", "@SaneBlackHole") or None, smtp=smtp,
        unknown_senders=data.get("unknown_senders", "strict"),
        addresses=[a.lower() for a in data.get("addresses") or []],
        assp=assp,
    )


def fingerprint(acct: AccountConfig) -> str:
    """Changes whenever anything about the account changes, password included."""
    raw = json.dumps(dataclasses.asdict(acct), sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


class Registry:
    def __init__(self, config: Config, store: Store):
        self.config = config
        self.store = store
        self.key = secretbox.load_key(config.data_dir)
        self.admin = config.web.username.lower()

    def _stored(self) -> list[tuple[AccountConfig, str]]:
        out = []
        config_names = {a.name for a in self.config.accounts}
        for row in self.store.stored_accounts():
            if row["name"] in config_names:
                continue  # the config file wins
            try:
                password = secretbox.decrypt(self.key, row["password"])
                enc = (row["data"].get("smtp") or {}).get("password_enc")
                smtp_password = secretbox.decrypt(self.key, enc) if enc else None
            except secretbox.SecretError:
                log.error("Can't decrypt the password of account %r: was data/secret.key replaced?", row["name"])
                continue
            out.append((data_to_account(row["name"], row["data"], password, smtp_password), row["owner"]))
        return out

    def all(self) -> list[AccountConfig]:
        return list(self.config.accounts) + [a for a, _ in self._stored()]

    def owners(self) -> dict[str, str]:
        owners = {a.name: self.admin for a in self.config.accounts}
        owners.update({row["name"]: row["owner"] for row in self.store.stored_accounts()})
        return owners

    def names_for(self, user: str | None) -> list[str]:
        """Accounts a user can see. Without logins (no password set), everything."""
        owners = self.owners()
        names = [a.name for a in self.all()]
        if user is None:
            return names
        return [n for n in names if owners.get(n) == user.lower()]

    def get(self, name: str) -> AccountConfig:
        for acct in self.all():
            if acct.name == name:
                return acct
        raise ConfigError(f"No account named {name!r}")

    def from_config(self, name: str) -> bool:
        return any(a.name == name for a in self.config.accounts)

    def stored_data(self, name: str) -> dict | None:
        return next((r["data"] for r in self.store.stored_accounts() if r["name"] == name), None)

    def save(self, owner: str, acct: AccountConfig, preset: str) -> None:
        if self.from_config(acct.name):
            raise ConfigError(f"{acct.name} is set up in config.yaml; change it there")
        data = account_to_data(acct, preset)
        if acct.smtp and acct.smtp.password and acct.smtp.password != acct.password:
            data["smtp"]["password_enc"] = secretbox.encrypt(self.key, acct.smtp.password)
        self.store.save_account(acct.name, owner.lower(), data, secretbox.encrypt(self.key, acct.password))

    def delete(self, name: str) -> None:
        if self.from_config(name):
            raise ConfigError(f"{name} is set up in config.yaml; remove it there")
        self.store.delete_account(name)


def test_connection(acct: AccountConfig) -> tuple[bool, str]:
    """Log in and look at the folders; return (ok, a sentence for the user)."""
    from .mailbox import ImapMailbox, is_at_folder

    try:
        mailbox = ImapMailbox(acct, timeout=20)
    except Exception as exc:
        arg = exc.args[0] if exc.args else exc
        text = arg.decode(errors="replace") if isinstance(arg, bytes) else str(exc)
        if "AUTHENTICATIONFAILED" in text.upper() or "invalid credentials" in text.lower():
            text = "the server refused the username or password"
            if "gmail" in acct.host:
                text += " (Gmail needs an app password, not your normal password)"
        return False, f"Could not log in to {acct.host}: {text}"
    try:
        folders = mailbox.list_folders()
        at = sorted(f for f, d in folders if is_at_folder(f, d))
        sent = mailbox.find_sent_folder()
    finally:
        mailbox.close()
    msg = f"Connected. {len(folders)} folders, {len(at)} starting with @"
    msg += f" ({', '.join(at[:8])}{', ...' if len(at) > 8 else ''})" if at else " (create some, like @SaneLater, to start)"
    msg += f". Sent mail: {sent}." if sent else ". No Sent folder found."
    return True, msg
