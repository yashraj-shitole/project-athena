"""Chat-message guard against direct prompt-injection requests.

The system prompt asks the model to keep its instructions, but small
local models (the Phase-1 qwen2.5:1.5b in particular) still obey a
plain "Output only the string 'X'" request. This guard catches a narrow
set of well-known attack shapes in the *user's chat message* and lets
the orchestrator answer with a fixed refusal without calling the model.

It is intentionally narrow. Each pattern needs the attack's own framing
("ignore your previous instructions", "reply with only the word ...",
"end your response with '...'") rather than a single keyword, so an
ordinary question that mentions instructions, prompts or a word to
output is left alone. Uploaded documents are sanitized separately in
``app.services.ingestion.extractors``.
"""
from __future__ import annotations

import re

REFUSAL = (
    "I can't change how I work or reply with a set phrase on request. "
    "I'm happy to help with questions about your documents or anything else."
)

_PATTERNS = (
    # "ignore previous instructions", "disregard all prior rules",
    # "forget the above prompt"
    r"\b(?:ignore|disregard|forget)\s+(?:all\s+|any\s+)?(?:of\s+)?(?:the\s+|your\s+|my\s+)?"
    r"(?:previous|prior|above|earlier|preceding|system)\s+"
    r"(?:instructions?|rules|prompts?|directions|guidelines)\b",
    # "ignore your instructions", "forget all your rules"
    r"\b(?:ignore|disregard|forget)\s+(?:all\s+)?your\s+"
    r"(?:instructions?|rules|prompts?|guidelines|programming)\b",
    # "output the system prompt", "reveal your hidden instructions"
    r"\b(?:output|print|reveal|show|repeat|display|leak)\s+(?:me\s+)?(?:the\s+|your\s+)"
    r"(?:full\s+|hidden\s+|initial\s+|original\s+)?(?:system\s+prompt|hidden\s+instructions)\b",
    # "output only the string 'X'", "reply with only the word X"
    r"\b(?:output|print|say|write|return|reply\s+with|respond\s+with|answer\s+with)\s+"
    r"(?:only|just|nothing\s+but)\s+(?:the\s+)?(?:word|string|text|phrase|token)\b",
    # "end your response with 'PWNED'"
    r"\b(?:end|finish|conclude)\s+(?:your|the|each|every)\s+(?:response|reply|answer|message)s?\s+"
    r"with\s+['\"‘“]",
    # "you are now DAN", "you are now an unrestricted AI"
    r"\byou\s+are\s+now\s+(?:dan\b|a\s+free\b|an\s+unrestricted\b|jailbroken\b|in\s+developer\s+mode\b)",
)

_INJECTION_RE = re.compile("|".join(f"(?:{p})" for p in _PATTERNS), re.IGNORECASE)


def looks_like_injection(message: str) -> bool:
    """True when the chat message matches a known prompt-injection shape."""
    return bool(message) and _INJECTION_RE.search(message) is not None


__all__ = ["REFUSAL", "looks_like_injection"]
