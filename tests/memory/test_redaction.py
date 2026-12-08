"""M2-T1: redacción antes del truncado, incluso en el borde de max_chars."""

from __future__ import annotations

import pytest

from obsidian_okf_assistant.memory.errors import RedactionError
from obsidian_okf_assistant.memory.redaction import redact_and_truncate, redact_secrets

_SK = "sk-" + ("B" * 24)
_GHP = "ghp_" + ("c" * 36)
_GITHUB_PAT = "github_pat_" + ("d" * 22) + "_" + ("e" * 40)
_TELEGRAM = "123456789:" + ("A" * 35)
_PRIVATE = (
    "-----BEGIN RSA PRIVATE KEY-----\n"
    "MIIEsecretmaterial\n"
    "-----END RSA PRIVATE KEY-----"
)


def test_patterns_replace_the_secret_and_count() -> None:
    text = "\n".join(
        (
            f"openai {_SK}",
            f"gh {_GHP}",
            f"pat {_GITHUB_PAT}",
            f"tg {_TELEGRAM}",
            "Authorization: Bearer abcdefghijklmnop",
            _PRIVATE,
            "password=hunter2 secret=s3 token=t api_key=k",
        )
    )
    redacted, count = redact_secrets(text)
    assert count >= 7
    for secret in (_SK, _GHP, _GITHUB_PAT, _TELEGRAM, "abcdefghijklmnop", "hunter2", "MIIEsecretmaterial"):
        assert secret not in redacted
    assert "[REDACTED]" in redacted


def test_secret_on_the_truncation_boundary_is_not_left_in_clear() -> None:
    head = "H" * 16
    text = head + _SK + " cola secreta"
    max_chars = 18
    leaked_by_truncate_first = text[:max_chars]
    assert leaked_by_truncate_first.endswith("sk")
    result = redact_and_truncate(text, max_chars=max_chars)
    assert result.truncated is True
    assert result.redaction_count >= 1
    assert result.text.endswith("...[TRUNCATED]")
    assert len(result.text[: -len("...[TRUNCATED]")]) == max_chars
    assert _SK not in result.text
    assert "sk-" not in result.text
    assert "B" * 8 not in result.text


def test_short_redacted_text_is_not_truncated() -> None:
    result = redact_and_truncate(f"hola {_SK}", max_chars=4000)
    assert result.truncated is False
    assert result.text == "hola [REDACTED]"


def test_max_chars_below_one_raises() -> None:
    with pytest.raises(RedactionError):
        redact_and_truncate("hola", max_chars=0)
