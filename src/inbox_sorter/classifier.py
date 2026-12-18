"""A small local model that learns your folders from subject and body text.

It is a naive Bayes text classifier, trained only on mail in your own
@-folders and inbox. Everything stays on the Pi: no download, no cloud.
"""

from __future__ import annotations

import html
import math
import re
from collections import Counter
from dataclasses import dataclass
from email import message_from_bytes, policy

MAX_BODY_CHARS = 4000
MAX_TOKENS = 400
MIN_CLASS_SAMPLES = 5
MIN_TOTAL_SAMPLES = 20

_WORD = re.compile(r"[^\W\d_]{3,24}", re.UNICODE)
_URL = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_TAGS = re.compile(r"<(script|style)\b.*?</\1>|<[^>]+>", re.IGNORECASE | re.DOTALL)
_SPACE = re.compile(r"\s+")

# Very common English and Dutch words that say nothing about a folder.
STOPWORDS = frozenset("""
the and for you your are with this that from have has was were will can not our out all any but get
more about here what when which who how its into been they them their there then than also just
one two new now only some such very would could should may might must per via yes off use
een het van die dat niet voor met zijn ook als maar bij nog wel naar dan wat kan wordt worden
deze dit uit door heeft hebben over meer geen onze jouw jij wij zij hun haar hem mijn
""".split())


def html_to_text(markup: str) -> str:
    return html.unescape(_TAGS.sub(" ", markup))


def body_text(raw: bytes) -> str:
    """The readable text of a (possibly truncated) message, plain text preferred."""
    try:
        msg = message_from_bytes(raw, policy=policy.default)
        part = msg.get_body(preferencelist=("plain", "html"))
        if part is None:
            return ""
        content = part.get_content()
        if not isinstance(content, str):
            return ""
        if part.get_content_type() == "text/html":
            content = html_to_text(content)
    except Exception:
        return ""
    return _SPACE.sub(" ", content).strip()[:MAX_BODY_CHARS]


def words(text: str) -> list[str]:
    text = _URL.sub(" ", text.lower())
    return [w for w in _WORD.findall(text) if w not in STOPWORDS]


def features(subject: str, body: str, sender: str = "", bulk: bool = False) -> list[str]:
    """Tokens for one message. Subject words count extra, so they get a prefix too."""
    subj = words(subject)
    tokens = [f"s:{w}" for w in subj] + subj + words(body)
    if "@" in sender:
        domain = sender.rsplit("@", 1)[1]
        tokens.append(f"d:{domain}")
        parts = domain.split(".")
        if len(parts) > 2:
            tokens.append(f"d:{'.'.join(parts[-2:])}")
    if bulk:
        tokens.append("h:bulk")
    # Unique tokens, in order, capped: long newsletters shouldn't drown out short mail.
    return list(dict.fromkeys(tokens))[:MAX_TOKENS]


@dataclass
class Prediction:
    folder: str
    confidence: float  # 0..1
    runner_up: str = ""
    source: str = "model"  # "model" (built-in) or "ollama"


class Model:
    """Multinomial naive Bayes over unique tokens, with Laplace smoothing."""

    def __init__(self, samples: list[tuple[str, list[str]]]):
        self.doc_counts: Counter[str] = Counter()
        self.token_counts: dict[str, Counter[str]] = {}
        for folder, tokens in samples:
            self.doc_counts[folder] += 1
            self.token_counts.setdefault(folder, Counter()).update(tokens)
        self.classes = [c for c, n in self.doc_counts.items() if n >= MIN_CLASS_SAMPLES]
        self.vocab = {t for c in self.classes for t in self.token_counts[c]}
        self.totals = {c: sum(self.token_counts[c].values()) for c in self.classes}
        self.samples = sum(self.doc_counts[c] for c in self.classes)

    @property
    def ready(self) -> bool:
        return len(self.classes) >= 2 and self.samples >= MIN_TOTAL_SAMPLES

    def predict(self, tokens: list[str]) -> Prediction | None:
        if not self.ready:
            return None
        known = [t for t in tokens if t in self.vocab]
        if len(known) < 3:
            return None  # too little text the model has seen before
        v = len(self.vocab)
        scores = {}
        for c in self.classes:
            counts, denom = self.token_counts[c], self.totals[c] + v
            score = math.log(self.doc_counts[c] / self.samples)
            score += sum(math.log((counts[t] + 1) / denom) for t in known)
            scores[c] = score
        # Naive Bayes is famously overconfident; temper long messages so the
        # confidence threshold stays meaningful.
        temper = max(1.0, len(known) / 12)
        top = max(scores.values())
        exp = {c: math.exp((s - top) / temper) for c, s in scores.items()}
        total = sum(exp.values())
        ranked = sorted(exp, key=exp.get, reverse=True)
        return Prediction(ranked[0], exp[ranked[0]] / total, ranked[1] if len(ranked) > 1 else "")

    def top_words(self, folder: str, n: int = 8) -> list[str]:
        """Subject words that are most typical of one folder compared with the others."""
        if folder not in self.classes:
            return []
        mine = self.token_counts[folder]
        others: Counter[str] = Counter()
        for c in self.classes:
            if c != folder:
                others.update(self.token_counts[c])
        docs = self.doc_counts[folder]
        scored = [
            ((count + 1) / (others[t] + 1), t[2:]) for t, count in mine.items()
            if t.startswith("s:") and count >= max(2, docs // 20)
        ]
        return [w for _, w in sorted(scored, reverse=True)[:n]]


# --- clear-cut categories -------------------------------------------------
# Deliberately strict: only mail that is obviously a receipt or a newsletter.

_RECEIPT_SUBJECT = re.compile(
    r"\b(invoice|receipt|factuur|facturen|kwitantie|betaalbewijs|aankoopbewijs|orderbevestiging|"
    r"bestelbevestiging|order confirm\w*|purchase confirm\w*|payment (received|confirm\w*|receipt)|"
    r"betalingsbevestiging|betaling ontvangen|your order|je bestelling|uw bestelling|bon voor|"
    r"credit ?nota|tax invoice)\b",
    re.IGNORECASE,
)
_RECEIPT_BODY = re.compile(
    r"(€|eur\b|\$|usd\b|£)\s?\d|\d+[.,]\d{2}\s?(€|eur\b)|\b(total|totaal|subtotal|subtotaal|amount due|"
    r"te betalen|bedrag|btw|vat|order ?(number|nummer|nr)|bestelnummer|factuurnummer|invoice (number|no))\b",
    re.IGNORECASE,
)
_UNSUB_WORDS = re.compile(r"\b(unsubscribe|uitschrijven|afmelden|opt[ -]?out)\b", re.IGNORECASE)
_NEWSLETTER_WORDS = re.compile(
    r"\b(newsletter|nieuwsbrief|view (it |this )?(in|online in) (your|a|the) browser|bekijk (deze e-?mail |deze mail )?"
    r"(in je|in uw|online)|online bekijken|weekly digest|monthly update)\b",
    re.IGNORECASE,
)


def is_receipt(subject: str, body: str) -> bool:
    """An invoice, receipt, order or payment confirmation: a telling subject and money or order details."""
    return bool(_RECEIPT_SUBJECT.search(subject)) and bool(_RECEIPT_BODY.search(body[:MAX_BODY_CHARS]))


def is_newsletter(subject: str, body: str, list_unsubscribe: str, list_id: str, precedence: str) -> bool:
    """Bulk mail with an unsubscribe header plus at least two more newsletter signs."""
    if not list_unsubscribe:
        return False
    signs = sum((
        bool(list_id),
        precedence in ("bulk", "list"),
        bool(_UNSUB_WORDS.search(body)),
        bool(_NEWSLETTER_WORDS.search(subject) or _NEWSLETTER_WORDS.search(body)),
    ))
    return signs >= 2
