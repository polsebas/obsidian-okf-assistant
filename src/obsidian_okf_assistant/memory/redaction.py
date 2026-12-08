"""Redactar secretos y recién después truncar."""

from __future__ import annotations

import re

from obsidian_okf_assistant.memory.errors import RedactionError
from obsidian_okf_assistant.memory.models import RedactionResult

_REDACTED = "[REDACTED]"
_TRUNCATED = "...[TRUNCATED]"
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
            re.DOTALL,
        ),
        _REDACTED,
    ),
    (re.compile(r"github_pat_[A-Za-z0-9_]{16,}"), _REDACTED),
    (re.compile(r"ghp_[A-Za-z0-9]{16,}"), _REDACTED),
    (re.compile(r"\d+:[A-Za-z0-9_-]{35}"), _REDACTED),
    (re.compile(r"sk-[A-Za-z0-9_\-]{8,}"), _REDACTED),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{8,}"), f"Bearer {_REDACTED}"),
    (
        re.compile(r"(?i)\b(password|secret|token|api_key)\s*=\s*\S+"),
        rf"\1={_REDACTED}",
    ),
)


def redact_secrets(text: str) -> tuple[str, int]:
    """Reemplaza secretos completos. Devuelve el texto y la cantidad de reemplazos."""
    redacted = text
    total = 0
    for pattern, replacement in _PATTERNS:
        redacted, count = pattern.subn(replacement, redacted)
        total += count
    return redacted, total


def redact_and_truncate(text: str, max_chars: int = 4000) -> RedactionResult:
    """Redacta el texto entero y solo después lo corta."""
    if max_chars < 1:
        raise RedactionError("max_chars tiene que ser >= 1")
    redacted, count = redact_secrets(text)
    if len(redacted) <= max_chars:
        return RedactionResult(text=redacted, redaction_count=count, truncated=False)
    return RedactionResult(
        text=redacted[:max_chars] + _TRUNCATED,
        redaction_count=count,
        truncated=True,
    )
