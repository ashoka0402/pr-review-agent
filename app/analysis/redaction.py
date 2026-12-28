"""Best-effort redaction before provider calls, logs, or publication."""

import re

_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    re.compile(
        r"\b(?:gh[pousr]_[A-Za-z0-9_]{15,}|github_pat_[A-Za-z0-9_]{15,}|sk-[A-Za-z0-9_-]{15,}|AKIA[A-Z0-9]{16})\b"
    ),
    re.compile(
        r"(?i)(\b(?:password|passwd|api[_-]?key|secret|access[_-]?token|authorization)\b\s*[:=]\s*)([\x22\x27]?)[^\s\x22\x27,;]{4,}"
    ),
    re.compile(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._+/=\-]{10,}"),
]


def redact(text: str) -> str:
    for pattern in _PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return text
