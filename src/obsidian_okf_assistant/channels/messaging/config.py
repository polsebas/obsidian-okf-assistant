"""Configuración del puente. Sin token, repo o autores, no arranca."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from obsidian_okf_assistant.channels.cli.config import CLIConfigError, merged_environ

_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
PROVENANCE = "github_bridge"


class MessagingConfigError(Exception):
    """El puente no tiene datos suficientes. El mensaje no incluye el token."""


class GitHubBridgeSettings(BaseModel):
    """Repo privado, autores permitidos y scopes del turno."""

    model_config = ConfigDict(frozen=True)

    token: str
    owner: str
    repo: str
    allowed_authors: tuple[str, ...]
    scopes: tuple[str, ...] = ("work",)
    poll_interval_seconds: int = 45
    assistant_data_dir: Path

    @classmethod
    def load(
        cls,
        *,
        cwd: Path,
        base: Mapping[str, str] | None = None,
    ) -> GitHubBridgeSettings:
        try:
            merged = merged_environ(cwd=cwd, base=base)
        except CLIConfigError as exc:
            raise MessagingConfigError(str(exc)) from exc
        token = merged.get("GITHUB_BRIDGE_TOKEN", "").strip()
        repo = merged.get("GITHUB_BRIDGE_REPO", "").strip()
        authors = _authors(merged.get("GITHUB_BRIDGE_ALLOWED_AUTHORS", ""))
        if token == "":
            raise MessagingConfigError("falta GITHUB_BRIDGE_TOKEN")
        if _REPO.fullmatch(repo) is None:
            raise MessagingConfigError("GITHUB_BRIDGE_REPO inválido")
        if not authors:
            raise MessagingConfigError("falta GITHUB_BRIDGE_ALLOWED_AUTHORS")
        owner, name = repo.split("/", 1)
        data_dir = merged.get("ASSISTANT_DATA_DIR", ".assistant")
        path = Path(data_dir)
        if not path.is_absolute():
            path = cwd / path
        try:
            interval = _interval(merged.get("GITHUB_POLL_INTERVAL_SECONDS"))
            return cls(
                token=token,
                owner=owner,
                repo=name,
                allowed_authors=authors,
                scopes=_scopes(merged.get("GITHUB_BRIDGE_SCOPES", "work")),
                poll_interval_seconds=interval,
                assistant_data_dir=path,
            )
        except ValidationError as exc:
            raise MessagingConfigError("GitHubBridgeSettings inválido") from exc

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.repo}"


def _authors(raw: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _scopes(raw: str) -> tuple[str, ...]:
    chosen = tuple(part.strip() for part in raw.split(",") if part.strip())
    if not chosen:
        raise MessagingConfigError("GITHUB_BRIDGE_SCOPES inválido")
    return chosen


def _interval(raw: str | None) -> int:
    if raw is None or raw.strip() == "":
        return 45
    try:
        parsed = int(raw)
    except ValueError as exc:
        raise MessagingConfigError("GITHUB_POLL_INTERVAL_SECONDS inválido") from exc
    if parsed < 1:
        raise MessagingConfigError("GITHUB_POLL_INTERVAL_SECONDS inválido")
    return parsed
