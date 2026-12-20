"""Loading and validating the YAML configuration file."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml


class ConfigError(Exception):
    pass


@dataclass
class ManualRule:
    folder: str
    sender: str | None = None
    domain: str | None = None
    subject: str | None = None


@dataclass
class SmtpConfig:
    host: str
    username: str
    password: str
    port: int = 465
    ssl: bool = True
    starttls: bool = False
    auth: bool = True  # log in before sending; off for servers that relay for your network


@dataclass
class AsspConfig:
    """Teach an ASSP spam filter from what you move into the spam folders."""
    spam_address: str = "assp-spam@assp.local"
    ham_address: str = "assp-notspam@assp.local"
    spam_folder: str = "@Spam"
    ham_folder: str = "@NotSpam"
    # Replies from ASSP are recognised by this sender: a full address, or just
    # the name before the @ (empty means "spammaster", ASSP's default). Also
    # any sender at the report addresses' domain, or a reply to one of our reports.
    reply_from: str = ""
    remove_replies: bool = True


@dataclass
class WebConfig:
    enabled: bool = True
    host: str = "0.0.0.0"
    port: int = 8000
    username: str = "admin"
    password: str | None = None
    password_source: str = ""  # where the password came from, for log messages
    # The address you open the web UI at, e.g. http://raspberrypi.local:8000 (for links in the Digest).
    public_url: str = ""


@dataclass
class AccountConfig:
    name: str
    host: str
    username: str
    password: str
    port: int = 993
    ssl: bool = True
    starttls: bool = False
    inbox: str = "INBOX"
    # Only folders whose name starts with "@" are ever learned from or filed
    # into. By default every such folder on the server is used; set this to
    # use only some of them.
    training_folders: list[str] = field(default_factory=list)
    bootstrap_limit: int = 1000
    rules: list[ManualRule] = field(default_factory=list)
    # Moving mail here blocks the sender and unsubscribes where possible.
    blackhole_folder: str | None = "@SaneBlackHole"
    # Optional: send black-holed mail on to this folder (the one exception to
    # the "@" rule). Without it, black-holed mail stays in blackhole_folder.
    trash_folder: str | None = None
    unsubscribe: bool = True
    smtp: SmtpConfig | None = None
    # Extra domains that must never get a domain rule (on top of the built-in
    # list of public mail providers and your own address's domain).
    no_domain_rules: list[str] = field(default_factory=list)
    # What to do with mail from senders without a rule (can be changed in the web UI):
    #   strict - like Sanebox: only people you've written to stay in the inbox
    #   bulk   - only newsletters and other bulk mail are moved
    #   off    - unknown senders always stay in the inbox
    unknown_senders: str = "strict"
    # Leave empty to find the Sent folder automatically.
    sent_folder: str | None = None
    # How many recent sent messages to read on first start to learn your contacts.
    contacts_bootstrap_limit: int = 5000
    # Other addresses that are yours (aliases), for @SaneCC and contacts.
    addresses: list[str] = field(default_factory=list)
    # Report spam and not-spam to ASSP (needs smtp).
    assp: AsspConfig | None = None



@dataclass
class AiConfig:
    """Optional local LLM (Ollama). The built-in model needs no configuration."""
    ollama_url: str = ""
    ollama_model: str = "gemma3:1b"
    ollama_timeout: int = 120
    # What each folder is for, in your own words; helps the LLM.
    folder_descriptions: dict[str, str] = field(default_factory=dict)


@dataclass
class Config:
    data_dir: Path
    accounts: list[AccountConfig]
    dry_run: bool = True
    scan_interval: int = 120
    log_level: str = "INFO"
    web: WebConfig = field(default_factory=WebConfig)
    ai: AiConfig = field(default_factory=AiConfig)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "inbox-sorter.sqlite3"

    def account(self, name: str) -> AccountConfig:
        for acct in self.accounts:
            if acct.name == name:
                return acct
        raise ConfigError(f"No account named {name!r} in the config")


def _clean(value: str) -> str:
    """Drop stray whitespace (e.g. a Windows line ending) and wrapping quotes."""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1]
    return value


def _resolve_password(raw: dict, name: str, required: bool = True) -> str | None:
    if raw.get("password_file"):
        return _clean(Path(raw["password_file"]).read_text())
    if raw.get("password_env"):
        value = os.environ.get(raw["password_env"])
        if value is None:
            raise ConfigError(
                f"Account {name!r}: environment variable {raw['password_env']!r} is not set"
            )
        return _clean(value)
    if raw.get("password"):
        return _clean(str(raw["password"]))
    if not required:
        return None
    raise ConfigError(
        f"Account {name!r}: set one of password_env, password_file or password"
    )


UNKNOWN_MODES = ("strict", "bulk", "off")


def _unknown_mode(value, account: str) -> str:
    value = str(value).lower()
    if value in ("false", "no", "none"):
        value = "off"
    if value not in UNKNOWN_MODES:
        raise ConfigError(f"Account {account!r}: unknown_senders must be one of {', '.join(UNKNOWN_MODES)}")
    return value


def _parse_rule(raw: dict, account: str) -> ManualRule:
    folder = raw.get("folder")
    sender = raw.get("sender")
    domain = raw.get("domain")
    subject = raw.get("subject")
    combo = bool(sender and subject and not domain)  # a subject rule for one sender
    if not folder or (sum(bool(x) for x in (sender, domain, subject)) != 1 and not combo):
        raise ConfigError(
            f"Account {account!r}: each rule needs a folder and one of sender, domain or subject"
            " (or sender and subject together)"
        )
    return ManualRule(
        folder=folder,
        sender=sender.lower() if sender else None,
        domain=domain.lower().lstrip("@") if domain else None,
        subject=str(subject).strip().lower() if subject else None,
    )


def _parse_smtp(raw: dict | None, account: dict, password: str) -> SmtpConfig | None:
    if not raw:
        return None
    if not raw.get("host"):
        raise ConfigError(f"Account {account['name']!r}: smtp needs a host")
    return SmtpConfig(
        host=raw["host"],
        port=int(raw.get("port", 465)),
        ssl=bool(raw.get("ssl", True)),
        starttls=bool(raw.get("starttls", False)),
        username=raw.get("username", account["username"]),
        password=_resolve_password(raw, account["name"], required=False) or password,
        auth=bool(raw.get("auth", True)),
    )


def _parse_assp(raw) -> AsspConfig | None:
    if not raw:
        return None
    if raw is True:
        return AsspConfig()
    base = AsspConfig()
    return AsspConfig(
        spam_address=str(raw.get("spam_address", base.spam_address)),
        ham_address=str(raw.get("ham_address", base.ham_address)),
        spam_folder=str(raw.get("spam_folder", base.spam_folder)),
        ham_folder=str(raw.get("ham_folder", base.ham_folder)),
        reply_from=str(raw.get("reply_from", "")).lower(),
        remove_replies=bool(raw.get("remove_replies", True)),
    )


def _parse_web(raw: dict | None) -> WebConfig:
    raw = raw or {}
    return WebConfig(
        enabled=bool(raw.get("enabled", True)),
        host=str(raw.get("host", "0.0.0.0")),
        port=int(raw.get("port", 8000)),
        username=str(raw.get("username", "admin")).strip(),
        public_url=str(raw.get("public_url", "")).rstrip("/"),
        password=_resolve_password(raw, "web", required=False),
        password_source=(
            f"environment variable {raw['password_env']}" if raw.get("password_env")
            else "password_file" if raw.get("password_file")
            else "config.yaml" if raw.get("password") else ""
        ),
    )


def load_config(path: str | Path) -> Config:
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"Config file not found: {path}")
    raw = yaml.safe_load(path.read_text()) or {}

    accounts = []
    for item in raw.get("accounts") or []:
        name = item.get("name")
        for key in ("name", "host", "username"):
            if not item.get(key):
                raise ConfigError(f"Every account needs a {key!r} (account: {name!r})")
        password = _resolve_password(item, name)
        accounts.append(
            AccountConfig(
                name=name,
                host=item["host"],
                username=item["username"],
                password=password,
                port=int(item.get("port", 993)),
                ssl=bool(item.get("ssl", True)),
                starttls=bool(item.get("starttls", False)),
                inbox=item.get("inbox", "INBOX"),
                training_folders=list(item.get("training_folders") or []),
                bootstrap_limit=int(item.get("bootstrap_limit", 1000)),
                rules=[_parse_rule(r, name) for r in item.get("rules") or []],
                blackhole_folder=item.get("blackhole_folder", "@SaneBlackHole") or None,
                trash_folder=item.get("trash_folder"),
                unsubscribe=bool(item.get("unsubscribe", True)),
                smtp=_parse_smtp(item.get("smtp"), item, password),
                no_domain_rules=[d.lower().lstrip("@") for d in item.get("no_domain_rules") or []],
                unknown_senders=_unknown_mode(item.get("unknown_senders", "strict"), name),
                sent_folder=item.get("sent_folder") or None,
                contacts_bootstrap_limit=int(item.get("contacts_bootstrap_limit", 5000)),
                addresses=[a.lower().strip() for a in item.get("addresses") or []],
                assp=_parse_assp(item.get("assp")),
            )
        )
    # Accounts can also be added in the web UI, so the config may list none.
    names = [a.name for a in accounts]
    if len(set(names)) != len(names):
        raise ConfigError("Account names must be unique")

    dry_run_env = os.environ.get("INBOX_SORTER_DRY_RUN")
    dry_run = bool(raw.get("dry_run", True))
    if dry_run_env is not None:
        dry_run = dry_run_env.lower() in ("1", "true", "yes")

    return Config(
        data_dir=Path(raw.get("data_dir", path.parent)),
        accounts=accounts,
        dry_run=dry_run,
        scan_interval=int(raw.get("scan_interval", 120)),
        log_level=str(raw.get("log_level", "INFO")).upper(),
        web=_parse_web(raw.get("web")),
        ai=_parse_ai(raw.get("ai")),
    )


def _parse_ai(raw: dict | None) -> AiConfig:
    raw = raw or {}
    if not isinstance(raw, dict):
        raise ConfigError("'ai' must be a mapping")
    return AiConfig(
        ollama_url=str(raw.get("ollama_url") or os.environ.get("OLLAMA_URL", "")).rstrip("/"),
        ollama_model=str(raw.get("ollama_model") or "gemma3:1b"),
        ollama_timeout=int(raw.get("ollama_timeout", 120)),
        folder_descriptions={str(k): str(v) for k, v in (raw.get("folder_descriptions") or {}).items()},
    )
