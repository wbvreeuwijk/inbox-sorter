"""Optional second opinion from a local LLM served by Ollama (https://ollama.com).

Only used when the built-in model isn't sure. The mail text is sent to the
Ollama server you configure, normally a container on the same Pi.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request

from .classifier import Prediction

log = logging.getLogger(__name__)

DEFAULT_DESCRIPTIONS = {
    "INBOX": "personal or important mail from real people that needs my attention",
    "@SaneLater": "less important mail that can wait: notifications, receipts, updates from services",
    "@SaneNews": "newsletters, marketing, promotions and mailing lists",
    "@SaneCC": "mail where I was only copied",
    "@SaneReceipts": "receipts, invoices and order confirmations",
    "@SaneBulk": "receipts, invoices, order and payment confirmations",
    "@SaneSocial": "social network notifications",
}

PROMPT = """You sort email into folders. Pick the single best folder for the email below.

Folders:
{folders}

Email:
From: {sender}
Subject: {subject}

{body}

Answer with JSON only: {{"folder": "<one folder name from the list>", "confidence": <0-100>}}"""


class Ollama:
    def __init__(self, url: str, model: str, timeout: int = 120, descriptions: dict[str, str] | None = None):
        self.url = url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.descriptions = {**DEFAULT_DESCRIPTIONS, **(descriptions or {})}

    def _describe(self, folder: str, hints: list[str]) -> str:
        leaf = folder.replace("/", ".").rsplit(".", 1)[-1]
        text = self.descriptions.get(folder) or self.descriptions.get(leaf) or ""
        if hints:
            text = (text + "; " if text else "") + "typical subject words: " + ", ".join(hints)
        return f"- {folder}" + (f": {text}" if text else "")

    def classify(
        self, folders: list[str], sender: str, subject: str, body: str, hints: dict[str, list[str]] | None = None
    ) -> Prediction | None:
        hints = hints or {}
        prompt = PROMPT.format(
            folders="\n".join(self._describe(f, hints.get(f, [])) for f in folders),
            sender=sender, subject=subject, body=body[:1500],
        )
        payload = {
            "model": self.model,
            "prompt": prompt,
            "format": "json",
            "stream": False,
            "options": {"temperature": 0, "num_ctx": 2048},
        }
        req = urllib.request.Request(
            f"{self.url}/api/generate", data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                answer = json.loads(json.loads(resp.read())["response"])
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError) as exc:
            log.warning("Ollama at %s did not answer: %s", self.url, exc)
            return None
        folder = str(answer.get("folder", "")).strip()
        match = next((f for f in folders if f.lower() == folder.lower()), None)
        if not match:
            log.info("Ollama picked an unknown folder %r", folder)
            return None
        try:
            confidence = max(0.0, min(1.0, float(answer.get("confidence", 0)) / 100))
        except (TypeError, ValueError):
            confidence = 0.0
        return Prediction(match, confidence, source="ollama")
