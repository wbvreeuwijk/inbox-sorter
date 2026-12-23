"""Settings that can be changed in the web UI, with their defaults."""

from __future__ import annotations

import datetime as dt
import os
from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass(frozen=True)
class Setting:
    key: str
    label: str
    help: str
    kind: str  # "bool", "int" or "choice"
    default: object
    minimum: int = 0
    maximum: int = 0
    choices: tuple[tuple[str, str], ...] = ()


SETTINGS = (
    Setting("digest_enabled", "Daily Digest", "Put a summary of everything filed out of your inbox into the inbox once a day.", "bool", True),
    Setting("digest_hour", "Digest time (hour)", "Hour of the day (0-23) the Digest arrives.", "int", 7, 0, 23),
    Setting("morning_hour", "Snooze wake-up time (hour)", "Hour of the day (0-23) mail in @SaneTomorrow and @SaneNextWeek comes back.", "int", 7, 0, 23),
    Setting("no_reply_days", "No reply after (days)", "Sent mail without a reply after this many days shows up under No replies and in @SaneNoReplies.", "int", 3, 1, 27),
    Setting("blackhole_grace_days", "Black hole grace period (days)", "With a trash folder set, black-holed mail stays in the black hole this many days before going to the trash. 0 sends it straight to the trash.", "int", 7, 0, 365),
    Setting("auto_replies", "Move automatic replies", "Move out-of-office and other automatic replies to @SaneLater.", "bool", True),
    Setting("cc_folder", "Use @SaneCC", "Move mail where you are only on CC to @SaneCC (when that folder exists).", "bool", True),
    Setting("content_categories", "Spot newsletters and receipts", "Mail from senders without a rule that is clearly a newsletter goes to @SaneNews, and clearly a receipt or invoice to @SaneBulk (when those folders exist).", "bool", True),
    Setting("refile_on_training", "Move a trained sender's other mail", "When you move a message to train a sender, their other mail in the inbox and @-folders moves along (unless a subject rule sends it elsewhere).", "bool", True),
    Setting("subject_similarity", "Subject match (%)", "How closely a subject must match a subject rule. Numbers, dates and reply prefixes are ignored, and small spelling differences are allowed. 100 means every word must be there exactly.", "int", 80, 50, 100),
    Setting("ai_mode", "Local AI model", "Reads subject and body of mail from senders without a rule and files it like you would. Suggest only logs its guesses on the Activity page, so you can check it first.", "choice", "suggest",
            choices=(("off", "Off"), ("suggest", "Suggest only (log guesses)"), ("on", "On (file mail)"))),
    Setting("ai_confidence", "AI confidence needed (%)", "The model only acts when it is at least this sure. Higher means fewer mistakes but less sorted.", "int", 85, 50, 99),
    Setting("ollama", "Ask the local LLM (Ollama)", "When the built-in model isn't sure, ask the LLM. Needs the Ollama container and ollama_url in the config. Slow on a Pi: several seconds per message.", "bool", False),
)
BY_KEY = {s.key: s for s in SETTINGS}


def get(store, account: str, key: str):
    setting = BY_KEY[key]
    raw = store.get_setting(account, key)
    if raw is None:
        return setting.default
    if setting.kind == "bool":
        return raw == "1"
    if setting.kind == "int":
        try:
            return max(setting.minimum, min(setting.maximum, int(raw)))
        except ValueError:
            return setting.default
    if setting.kind == "choice":
        return raw if raw in dict(setting.choices) else setting.default
    return raw


def parse(key: str, raw: str | None) -> str:
    """Validate a value from the web form; raise ValueError with a readable message."""
    setting = BY_KEY[key]
    if setting.kind == "bool":
        return "1" if raw in ("1", "on", "true") else "0"
    if setting.kind == "int":
        if raw is None or not raw.strip().lstrip("-").isdigit():
            raise ValueError(f"{setting.label}: enter a whole number.")
        value = int(raw)
        if not setting.minimum <= value <= setting.maximum:
            raise ValueError(f"{setting.label}: use {setting.minimum} to {setting.maximum}.")
        return str(value)
    if setting.kind == "choice":
        if raw not in dict(setting.choices):
            raise ValueError(f"{setting.label}: pick one of the options.")
        return raw
    raise ValueError("Unknown setting")


def local_zone() -> dt.tzinfo:
    try:
        return ZoneInfo(os.environ.get("TZ") or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return dt.timezone.utc


def now_local() -> dt.datetime:
    return dt.datetime.now(local_zone())
