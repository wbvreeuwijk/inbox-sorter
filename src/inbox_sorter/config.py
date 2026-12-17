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
    training_folders: list[str] = field(default_factory=list)
    bootstrap_limit: int = 1000
    rules: list[ManualRule] = field(default_factory=list)


@dataclass
class Config:
    data_dir: Path
    accounts: list[AccountConfig]
    dry_run: bool = True
    scan_interval: int = 120
    log_level: str = "INFO"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "inbox-sorter.sqlite3"

    def account(self, name: str) -> AccountConfig:
        for acct in self.accounts:
            if acct.name == name:
                return acct
        raise ConfigError(f"No account named {name!r} in the config")


def _resolve_password(raw: dict, name: str) -> str:
    if raw.get("password_file"):
        return Path(raw["password_file"]).read_text().strip()
    if raw.get("password_env"):
        value = os.environ.get(raw["password_env"])
        if value is None:
            raise ConfigError(
                f"Account {name!r}: environment variable {raw['password_env']!r} is not set"
            )
        return value
    if raw.get("password"):
        return str(raw["password"])
    raise ConfigError(
        f"Account {name!r}: set one of password_env, password_file or password"
    )


def _parse_rule(raw: dict, account: str) -> ManualRule:
    folder = raw.get("folder")
    sender = raw.get("sender")
    domain = raw.get("domain")
    if not folder or bool(sender) == bool(domain):
        raise ConfigError(
            f"Account {account!r}: each rule needs a folder and exactly one of sender or domain"
        )
    return ManualRule(
        folder=folder,
        sender=sender.lower() if sender else None,
        domain=domain.lower().lstrip("@") if domain else None,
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
        accounts.append(
            AccountConfig(
                name=name,
                host=item["host"],
                username=item["username"],
                password=_resolve_password(item, name),
                port=int(item.get("port", 993)),
                ssl=bool(item.get("ssl", True)),
                starttls=bool(item.get("starttls", False)),
                inbox=item.get("inbox", "INBOX"),
                training_folders=list(item.get("training_folders") or []),
                bootstrap_limit=int(item.get("bootstrap_limit", 1000)),
                rules=[_parse_rule(r, name) for r in item.get("rules") or []],
            )
        )
    if not accounts:
        raise ConfigError("The config has no accounts")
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
    )
