from __future__ import annotations

import re


SECRET_PATTERNS = [
    re.compile(r"(?i)(api[_-]?key\s*[:=]\s*)([^\s\"']+)"),
    re.compile(r"(?i)(access[_-]?token\s*[:=]\s*)([^\s\"']+)"),
    re.compile(r"(?i)(refresh[_-]?token\s*[:=]\s*)([^\s\"']+)"),
    re.compile(r"(?i)(password\s*[:=]\s*)([^\s\"']+)"),
    re.compile(r"(?i)(cookie\s*[:=]\s*)([^\n]+)"),
    re.compile(r"s" r"k-[A-Za-z0-9_-]{16,}"),
]


def redact_text(text: str) -> str:
    redacted = text
    for pattern in SECRET_PATTERNS:
        if pattern.groups >= 2:
            redacted = pattern.sub(lambda match: f"{match.group(1)}[REDACTED]", redacted)
        else:
            redacted = pattern.sub("[REDACTED]", redacted)
    return redacted

