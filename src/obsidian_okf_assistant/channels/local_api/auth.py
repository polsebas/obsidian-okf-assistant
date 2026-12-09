"""Loopback y token. El secreto no vuelve en la respuesta."""

from __future__ import annotations

import hmac
from collections.abc import Callable
from typing import Annotated

from fastapi import Header


class TokenRejected(Exception):
    """El header falta o no coincide."""


def validate_loopback_host(host: str) -> str:
    """Acepta solo ``127.0.0.1`` y ``localhost``. Cualquier otro host no arranca."""
    cleaned = host.strip()
    if cleaned not in {"127.0.0.1", "localhost"}:
        raise ValueError("host no permitido")
    return cleaned


def require_token(expected_token: str | None) -> Callable[..., None]:
    """Exige ``X-Assistant-Token`` solo cuando hay un secreto no vacío."""

    def verify(x_assistant_token: Annotated[str | None, Header()] = None) -> None:
        if expected_token is None or expected_token == "":
            return
        provided = "" if x_assistant_token is None else x_assistant_token
        if not hmac.compare_digest(provided, expected_token):
            raise TokenRejected()

    return verify
