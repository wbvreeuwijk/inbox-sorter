"""Fuzzy subject matching.

Subjects of mail that belongs together rarely match letter for letter:
"Invoice 2024-117 for May" and "Your invoice 2024-131 for June" are the same
kind of mail. Matching therefore works on a normalised form (no reply
prefixes, accents, numbers, dates or punctuation) and allows small spelling
differences per word.
"""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

PREFIX = re.compile(r"^\s*((re|fw|fwd|aw|wg|antw|tr|sv|vs|rif|r)\s*(\[\d+\])?\s*:\s*)+", re.IGNORECASE)
TOKEN = re.compile(r"[a-z]+|\d+")

# Words that change from one mail to the next without changing what it is about.
NOISE = frozenset("""
january february march april may june july august september october november december
jan feb mar apr jun jul aug sep sept oct nov dec
januari februari maart mei juni juli augustus oktober
monday tuesday wednesday thursday friday saturday sunday
mon tue wed thu fri sat sun
maandag dinsdag woensdag donderdag vrijdag zaterdag zondag
the a an of for to and your you de het een van voor en uw je jouw
""".split())

MIN_PATTERN = 3  # a learned pattern shorter than this says too little


def strip_prefixes(subject: str) -> str:
    return PREFIX.sub("", subject or "")


def tokens(text: str) -> list[str]:
    """Meaningful words: lowercase, no accents, no numbers, dates or filler words."""
    text = unicodedata.normalize("NFKD", strip_prefixes(text).lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return [t for t in TOKEN.findall(text) if not t.isdigit() and t not in NOISE and len(t) > 1]


def pattern(subject: str) -> str:
    """What a learned subject rule stores: the subject's meaningful words."""
    words = tokens(subject)[:8]
    text = " ".join(words)
    return text if len(text) >= MIN_PATTERN else ""


def _close(word: str, candidates: list[str]) -> bool:
    if word in candidates:
        return True
    if len(word) < 4:
        return False  # short words must match exactly
    return any(
        abs(len(word) - len(c)) <= 3 and SequenceMatcher(None, word, c).ratio() >= 0.8
        for c in candidates
    )


def similarity(rule: str, subject: str) -> float:
    """How well a subject matches a rule, from 0 to 1."""
    if rule and rule.lower() in (subject or "").lower():
        return 1.0
    want, have = tokens(rule), tokens(subject)
    if not want or not have:
        return 0.0
    return sum(_close(w, have) for w in want) / len(want)


def matches(rule: str, subject: str, threshold: int = 80) -> bool:
    """True if the subject matches the rule; threshold is a percentage, 100 = exact words."""
    if not rule:
        return False
    if threshold >= 100:
        want, have = tokens(rule), set(tokens(subject))
        return rule.lower() in (subject or "").lower() or bool(want) and all(w in have for w in want)
    return similarity(rule, subject) * 100 >= threshold
