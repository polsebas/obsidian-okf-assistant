"""Entorno del CLI. No pisa variables que el proceso ya trae."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, MutableMapping
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from obsidian_okf_assistant.agent.policy import inbox_mode_from_values

_ASSIGNMENT = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


class CLIConfigError(Exception):
    """La configuración no alcanza para abrir el canal."""


class CLISettings(BaseModel):
    """Valores ya resueltos. No lee el entorno por su cuenta."""

    model_config = ConfigDict(frozen=True)

    vault_root: Path
    assistant_data_dir: Path
    skills_root: Path
    ollama_host: str = "http://127.0.0.1:11434"
    router_model: str = "qwen3.5:3b"
    primary_model: str = "qwen3.5:9b"
    heavy_model: str = "qwen3.5:14b"
    approval_ttl_seconds: int = 86400
    max_autonomous_turns: int = 3
    ollama_think: bool = False
    timezone_name: str | None = None
    provider: str = "ollama"
    llm_base_url: str | None = None
    llm_api_key: str | None = Field(default=None, repr=False)
    inbox_mode: str = "free"
    vault_resync_interval_seconds: int = 300

    @classmethod
    def load(cls, *, cwd: Path, base: Mapping[str, str] | None = None) -> CLISettings:
        merged = merged_environ(cwd=cwd, base=base)
        vault = merged.get("OKF_VAULT_ROOT")
        if vault is None or vault.strip() == "":
            raise CLIConfigError("falta OKF_VAULT_ROOT")
        try:
            return cls(
                vault_root=_resolve(vault, cwd),
                assistant_data_dir=_resolve(merged.get("ASSISTANT_DATA_DIR", ".assistant"), cwd),
                skills_root=_resolve(merged.get("OKF_SKILLS_ROOT", "skills"), cwd),
                ollama_host=merged.get("OLLAMA_HOST", "http://127.0.0.1:11434"),
                router_model=merged.get("LLM_MODEL_ROUTER", "qwen3.5:3b"),
                primary_model=merged.get("LLM_MODEL_PRIMARY", "qwen3.5:9b"),
                heavy_model=merged.get("LLM_MODEL_HEAVY", "qwen3.5:14b"),
                approval_ttl_seconds=_as_int(
                    merged.get("APPROVAL_TTL_SECONDS"),
                    86400,
                    "APPROVAL_TTL_SECONDS",
                ),
                max_autonomous_turns=_as_int(
                    merged.get("MAX_AUTONOMOUS_TURNS"),
                    3,
                    "MAX_AUTONOMOUS_TURNS",
                ),
                ollama_think=_as_bool(merged.get("OLLAMA_THINK"), default=False),
                timezone_name=_timezone_name(merged.get("ASSISTANT_TIMEZONE")),
                provider=_provider(merged),
                llm_base_url=_llm_base_url(merged),
                llm_api_key=_llm_api_key(merged),
                inbox_mode=inbox_mode_from_values(
                    merged.get("GOVERNANCE_INBOX"),
                    merged.get("GOVERNANCE_PROFILE"),
                ),
                vault_resync_interval_seconds=_resync_interval(
                    merged.get("VAULT_RESYNC_INTERVAL_SECONDS")
                ),
            )
        except ValidationError as exc:
            raise CLIConfigError("CLISettings inválido") from exc

    def validate_paths(self) -> None:
        """El vault tiene que existir. El directorio de datos se crea."""
        if not self.vault_root.is_dir():
            raise CLIConfigError("OKF_VAULT_ROOT no es un directorio")
        self.assistant_data_dir.mkdir(parents=True, exist_ok=True)


def load_optional_assistant_config(assistant_dir: Path) -> dict[str, str]:
    """Lee ``cli.env`` y, si existen, los YAML. Lo que ya está en ``cli.env`` gana."""
    path = assistant_dir / "cli.env"
    found: dict[str, str] = {}
    if path.is_file():
        apply_dotenv(_read_env(path), found)
    for name in ("assistant.yaml", "vault_config.yaml", "governance.yaml"):
        loaded = _yaml_file(assistant_dir / name)
        for key, value in _yaml_environ(name, loaded).items():
            if key not in found:
                found[key] = value
    return found


def merged_environ(*, cwd: Path, base: Mapping[str, str] | None = None) -> dict[str, str]:
    """El entorno gana, después ``.env``, después ``cli.env`` y al final los YAML."""
    merged = dict(os.environ if base is None else base)
    dotenv = cwd / ".env"
    if dotenv.is_file():
        apply_dotenv(_read_env(dotenv), merged)
    assistant_dir = _resolve(merged.get("ASSISTANT_DATA_DIR", ".assistant"), cwd)
    for key, value in load_optional_assistant_config(assistant_dir).items():
        if key not in merged:
            merged[key] = value
    return merged


def apply_dotenv(text: str, environ: MutableMapping[str, str]) -> None:
    """Completa claves ausentes. No reemplaza las que ya están."""
    for raw in text.splitlines():
        line = raw.strip()
        if line == "" or line.startswith("#"):
            continue
        match = _ASSIGNMENT.fullmatch(line)
        if match is None:
            raise CLIConfigError("línea inválida en .env")
        key = match.group(1)
        if key in environ:
            continue
        environ[key] = _unquote(match.group(2).strip())


def _read_env(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise CLIConfigError("no se pudo leer .env") from exc


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1]
    return value


def _resolve(value: str, cwd: Path) -> Path:
    path = Path(value)
    if path.is_absolute():
        return path
    return cwd / path


def _yaml_file(path: Path) -> dict[str, object]:
    if not path.is_file():
        return {}
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise CLIConfigError(f"no se pudo leer {path.name}") from exc
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise CLIConfigError(f"{path.name} no es un mapping")
    parsed: dict[str, object] = {}
    for key, value in loaded.items():
        if not isinstance(key, str):
            raise CLIConfigError(f"{path.name} tiene una clave inválida")
        parsed[key] = value
    return parsed


def _yaml_environ(name: str, data: dict[str, object]) -> dict[str, str]:
    found: dict[str, str] = {}
    if name == "assistant.yaml":
        _put(found, "OLLAMA_HOST", data.get("ollama_host"))
        _put(found, "LLM_PROVIDER", data.get("llm_provider"))
        _put(found, "LLM_BASE_URL", data.get("llm_base_url"))
        _put(found, "LLM_API_KEY", data.get("llm_api_key"))
        _put(found, "LLM_MODEL_ROUTER", data.get("router_model"))
        _put(found, "LLM_MODEL_PRIMARY", data.get("primary_model"))
        _put(found, "LLM_MODEL_HEAVY", data.get("heavy_model"))
        models = data.get("models")
        if isinstance(models, dict):
            _put(found, "LLM_MODEL_ROUTER", models.get("router"))
            _put(found, "LLM_MODEL_PRIMARY", models.get("primary"))
            _put(found, "LLM_MODEL_HEAVY", models.get("heavy"))
    elif name == "vault_config.yaml":
        _put(found, "OKF_VAULT_ROOT", data.get("vault_root"))
        _put(found, "OKF_SKILLS_ROOT", data.get("skills_root"))
    elif name == "governance.yaml":
        _put(found, "GOVERNANCE_PROFILE", data.get("profile"))
        _put(found, "GOVERNANCE_APPROVAL", data.get("approval"))
        _put(found, "GOVERNANCE_INBOX", data.get("inbox"))
    return found


def _put(target: dict[str, str], key: str, value: object) -> None:
    if isinstance(value, str) and value.strip() and key not in target:
        target[key] = value.strip()


_OPENAI_LIKE = frozenset({"openai_like", "lemonade"})


def _timezone_name(value: str | None) -> str | None:
    if value is None or value.strip() == "":
        return None
    return value.strip()


def _provider(merged: Mapping[str, str]) -> str:
    raw = merged.get("LLM_PROVIDER", "ollama").strip()
    chosen = raw if raw else "ollama"
    if chosen != "ollama" and chosen not in _OPENAI_LIKE:
        raise CLIConfigError(f"LLM_PROVIDER inválido: {chosen}")
    return chosen


def _llm_base_url(merged: Mapping[str, str]) -> str:
    provider = _provider(merged)
    explicit = merged.get("LLM_BASE_URL", "").strip()
    if provider == "ollama":
        if explicit:
            return explicit
        host = merged.get("OLLAMA_HOST", "").strip()
        return host or "http://127.0.0.1:11434"
    if not explicit:
        raise CLIConfigError("falta LLM_BASE_URL")
    return explicit


def _llm_api_key(merged: Mapping[str, str]) -> str | None:
    provider = _provider(merged)
    raw = merged.get("LLM_API_KEY", "").strip()
    if provider == "ollama":
        return raw or None
    return raw or "not-provided"


def _as_bool(value: str | None, *, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    folded = value.strip().casefold()
    if folded in {"1", "true", "yes", "si", "sí"}:
        return True
    if folded in {"0", "false", "no"}:
        return False
    raise CLIConfigError("OLLAMA_THINK inválido")


def _resync_interval(value: str | None) -> int:
    parsed = _as_int(value, 300, "VAULT_RESYNC_INTERVAL_SECONDS")
    if parsed < 10:
        raise CLIConfigError("VAULT_RESYNC_INTERVAL_SECONDS inválido")
    return parsed


def _as_int(value: str | None, default: int, name: str) -> int:
    if value is None or value.strip() == "":
        return default
    try:
        parsed = int(value)
    except ValueError as exc:
        raise CLIConfigError(f"{name} inválido") from exc
    if parsed < 0:
        raise CLIConfigError(f"{name} inválido")
    return parsed
