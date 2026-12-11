"""Configuración del puente. Sin token o sin allowlist, no arranca."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from obsidian_okf_assistant.channels.cli.config import CLIConfigError, merged_environ

_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
PROVENANCE = "github_bridge"
TELEGRAM_PROVENANCE = "telegram_bridge"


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


class TelegramBridgeSettings(BaseModel):
    """Bot, allowlist y topes de la voz. ``scopes=None`` cubre todos los dominios."""

    model_config = ConfigDict(frozen=True)

    bot_token: str = Field(min_length=1, repr=False)
    allowed_user_ids: tuple[int, ...]
    scopes: tuple[str, ...] | None = None
    poll_timeout_seconds: int = Field(default=25, ge=1, le=60)
    voice_model: str = Field(default="small", min_length=1)
    voice_language: str | None = "es"
    max_voice_seconds: int = Field(default=300, ge=1)
    max_voice_bytes: int = Field(default=10_485_760, ge=1)
    api_base_url: str = "https://api.telegram.org"

    @field_validator("bot_token")
    @classmethod
    def _bot_token(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned == "":
            raise ValueError("bot_token vacío")
        return cleaned

    @field_validator("allowed_user_ids")
    @classmethod
    def _allowed_user_ids(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if len(value) == 0 or any(item <= 0 for item in value):
            raise ValueError("allowed_user_ids vacío o inválido")
        return value

    @field_validator("scopes", mode="before")
    @classmethod
    def _empty_scopes(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, (tuple, list)) and len(value) == 0:
            return None
        return value

    @field_validator("voice_language", mode="before")
    @classmethod
    def _voice_language(cls, value: object) -> object:
        if isinstance(value, str) and value.strip() == "":
            return None
        return value

    @field_validator("api_base_url")
    @classmethod
    def _api_base_url(cls, value: str) -> str:
        cleaned = value.strip().rstrip("/")
        if cleaned == "":
            raise ValueError("api_base_url vacío")
        return cleaned

    @field_validator("voice_model")
    @classmethod
    def _voice_model(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned == "":
            raise ValueError("voice_model vacío")
        return cleaned


def load_telegram_settings_from_env(
    *,
    cwd: Path,
    base: Mapping[str, str] | None = None,
) -> TelegramBridgeSettings:
    """Lee el entorno. Scopes vacíos quedan en ``None``."""
    try:
        merged = merged_environ(cwd=cwd, base=base)
    except CLIConfigError as exc:
        raise MessagingConfigError(str(exc)) from exc
    token = merged.get("TELEGRAM_BOT_TOKEN", "").strip()
    if token == "":
        raise MessagingConfigError("falta TELEGRAM_BOT_TOKEN")
    try:
        return TelegramBridgeSettings(
            bot_token=token,
            allowed_user_ids=_telegram_user_ids(merged.get("TELEGRAM_ALLOWED_USER_IDS", "")),
            scopes=_telegram_scopes(merged.get("TELEGRAM_SCOPES", "")),
            poll_timeout_seconds=_bounded_int(
                merged.get("TELEGRAM_POLL_TIMEOUT_SECONDS"),
                25,
                "TELEGRAM_POLL_TIMEOUT_SECONDS",
                low=1,
                high=60,
            ),
            voice_model=_text_or_default(merged.get("TELEGRAM_VOICE_MODEL"), "small"),
            voice_language=_optional_text(merged.get("TELEGRAM_VOICE_LANGUAGE"), default="es"),
            max_voice_seconds=_bounded_int(
                merged.get("TELEGRAM_MAX_VOICE_SECONDS"),
                300,
                "TELEGRAM_MAX_VOICE_SECONDS",
                low=1,
                high=None,
            ),
            max_voice_bytes=_bounded_int(
                merged.get("TELEGRAM_MAX_VOICE_BYTES"),
                10_485_760,
                "TELEGRAM_MAX_VOICE_BYTES",
                low=1,
                high=None,
            ),
        )
    except MessagingConfigError:
        raise
    except ValidationError:
        raise MessagingConfigError("TelegramBridgeSettings inválido") from None


def _telegram_user_ids(raw: str) -> tuple[int, ...]:
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    if not parts:
        raise MessagingConfigError("falta TELEGRAM_ALLOWED_USER_IDS")
    found: list[int] = []
    for part in parts:
        try:
            value = int(part)
        except ValueError as exc:
            raise MessagingConfigError("TELEGRAM_ALLOWED_USER_IDS inválido") from exc
        if value <= 0:
            raise MessagingConfigError("TELEGRAM_ALLOWED_USER_IDS inválido")
        found.append(value)
    return tuple(found)


def _telegram_scopes(raw: str) -> tuple[str, ...] | None:
    chosen = tuple(part.strip() for part in raw.split(",") if part.strip())
    if not chosen:
        return None
    return chosen


def _text_or_default(raw: str | None, default: str) -> str:
    if raw is None:
        return default
    cleaned = raw.strip()
    return cleaned if cleaned != "" else default


def _optional_text(raw: str | None, *, default: str | None) -> str | None:
    if raw is None:
        return default
    cleaned = raw.strip()
    if cleaned == "":
        return None
    return cleaned


def _bounded_int(
    raw: str | None,
    default: int,
    name: str,
    *,
    low: int,
    high: int | None,
) -> int:
    if raw is None or raw.strip() == "":
        return default
    try:
        parsed = int(raw)
    except ValueError as exc:
        raise MessagingConfigError(f"{name} inválido") from exc
    if parsed < low or (high is not None and parsed > high):
        raise MessagingConfigError(f"{name} inválido")
    return parsed
