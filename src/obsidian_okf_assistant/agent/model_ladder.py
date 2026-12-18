"""Escalera de modelos. Un fallo de presupuesto o de Ledger no cambia de peldaño."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Protocol, TypeVar, cast

import httpx
from pydantic import BaseModel, ConfigDict

from obsidian_okf_assistant.agent.errors import AgentError, BudgetExceededError
from obsidian_okf_assistant.memory.errors import MemoryPersistenceError

_T = TypeVar("_T")
CIRCUIT_OPEN_SECONDS = 60


class ModelTier(StrEnum):
    """Peldaños, del más chico al más pesado."""

    ROUTER = "router"
    PRIMARY = "primary"
    HEAVY = "heavy"


class ModelSpec(BaseModel):
    """Identidad de un modelo. No abre una conexión."""

    model_config = ConfigDict(frozen=True)

    provider: str
    model_id: str
    host: str
    think: bool = False
    base_url: str | None = None
    api_key: str | None = None


class ModelFactory:
    """Registro de proveedores. ``ollama`` viene cargado."""

    def __init__(self) -> None:
        self._builders: dict[str, Callable[[ModelSpec], object]] = {}
        self.register("ollama", _build_ollama)
        self.register("openai_like", _build_openai_like)
        self.register("lemonade", _build_openai_like)

    def register(self, provider: str, builder: Callable[[ModelSpec], object]) -> None:
        self._builders[provider] = builder

    def build(self, spec: ModelSpec) -> object:
        try:
            builder = self._builders[spec.provider]
        except KeyError as exc:
            raise AgentError(f"proveedor desconocido: {spec.provider}") from exc
        return builder(spec)


class ModelLadder:
    """``router → primary → heavy``, con circuit breaker solo para fallos técnicos."""

    def __init__(
        self,
        specs: dict[ModelTier, ModelSpec],
        factory: ModelFactory,
        *,
        cooldown: timedelta = timedelta(seconds=CIRCUIT_OPEN_SECONDS),
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._specs = specs
        self._factory = factory
        self._cooldown = cooldown
        self._clock = clock or (lambda: datetime.now(UTC))
        self._open_until: dict[ModelTier, datetime] = {}

    def execute(
        self,
        tier: ModelTier,
        operation: Callable[[object], _T],
        *,
        guard: Callable[[], None] | None = None,
    ) -> _T:
        if guard is not None:
            guard()
        last: BaseException | None = None
        attempted = False
        for candidate in _chain(tier):
            if self.is_open(candidate):
                continue
            attempted = True
            model = self._factory.build(self._specs[candidate])
            try:
                return operation(model)
            except (BudgetExceededError, MemoryPersistenceError):
                raise
            except Exception as exc:
                if not _is_technical(exc):
                    raise
                self._trip(candidate)
                last = exc
        if last is not None:
            raise last
        if not attempted:
            raise AgentError("no hay peldaño disponible")
        raise AgentError("la escalera no devolvió un modelo")

    def is_open(self, tier: ModelTier) -> bool:
        until = self._open_until.get(tier)
        return until is not None and self._clock() < until

    def _trip(self, tier: ModelTier) -> None:
        self._open_until[tier] = self._clock() + self._cooldown


class _OllamaCtor(Protocol):
    def __call__(
        self,
        *,
        id: str,
        host: str,
        options: dict[str, float | int],
        request_params: dict[str, bool],
    ) -> object: ...


# La ventana por defecto de Ollama recorta el pedido desde el principio.
# En qwen3.8 eso borra el mensaje de la persona y el renderer responde 500.
OLLAMA_NUM_CTX = 32768
_CONTEXT_OVERFLOW = "no user query found in messages"
_CONTEXT_OVERFLOW_REPLY = (
    "No pude cerrar la respuesta: el contexto del modelo se quedó corto "
    "después de leer las notas. Probá de nuevo con una pregunta más corta."
)


def soften_model_failure(text: str) -> str:
    """No le mostramos al usuario el 500 crudo del renderer."""
    folded = " ".join(text.casefold().split())
    if _CONTEXT_OVERFLOW in folded:
        return _CONTEXT_OVERFLOW_REPLY
    return text


def _build_ollama(spec: ModelSpec) -> object:
    """Agno 3.3 no tiene ``think=``. El cliente de Ollama sí, vía ``request_params``."""
    ctor = cast(_OllamaCtor, _ollama_class())
    return ctor(
        id=spec.model_id,
        host=spec.host,
        options={"temperature": 0.0, "num_ctx": OLLAMA_NUM_CTX},
        request_params={"think": spec.think},
    )


def _build_openai_like(spec: ModelSpec) -> object:
    """Servidor OpenAI-compatible. No manda ``think`` ni ``extra_body``."""
    try:
        from agno.models.openai.like import OpenAILike
    except ImportError as exc:
        raise AgentError(
            f"El proveedor '{spec.provider}' requiere el extra openai. "
            "Instálalo con: uv sync --extra openai"
        ) from exc
    if spec.base_url is None or spec.base_url.strip() == "":
        raise AgentError(f"falta base_url para {spec.provider}")
    return OpenAILike(
        id=spec.model_id,
        base_url=spec.base_url,
        api_key=spec.api_key or "not-provided",
        temperature=0.0,
    )


def _ollama_class() -> type[object]:
    """Carga ``Ollama`` sin el adapter de OpenAI que el ``__init__`` del paquete arrastra."""
    import sys
    import types
    from pathlib import Path

    from agno import models

    package_name = "agno.models.ollama"
    if package_name not in sys.modules:
        package = types.ModuleType(package_name)
        package.__path__ = [str(Path(models.__file__).resolve().parent / "ollama")]
        package.__package__ = package_name
        sys.modules[package_name] = package
    from agno.models.ollama.chat import Ollama

    return Ollama


def _chain(tier: ModelTier) -> tuple[ModelTier, ...]:
    order = (ModelTier.ROUTER, ModelTier.PRIMARY, ModelTier.HEAVY)
    return order[order.index(tier) :]


def _is_technical(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, ConnectionError, httpx.TimeoutException)):
        return True
    if model_reply_unusable(str(exc)):
        return True
    status = getattr(exc, "status_code", None)
    return isinstance(status, int) and 500 <= status <= 599


_TOOL_FAMILIES = ("qwen3", "qwen2.5", "llama3.1", "llama3.2", "llama3.3", "mistral", "gemma2")
_PREFERRED_TOOL_MODELS = ("qwen3:8b", "qwen2.5:7b", "llama3.1:8b", "mistral:7b")
_EMBEDDING_MARKERS = ("embed", "bge-", "mxbai-embed", "nomic-embed", "snowflake-arctic-embed")


def unique_model_ids(*ids: str) -> tuple[str, ...]:
    """La lista configurada, sin vacíos ni repetidos, en el orden en que llegaron."""
    found: list[str] = []
    for raw in ids:
        cleaned = raw.strip()
        if cleaned and cleaned not in found:
            found.append(cleaned)
    return tuple(found)


def model_reply_unusable(text: str) -> bool:
    """El modelo no puede correr este asistente. Hay que probar otro."""
    folded = text.casefold()
    if "does not support tools" in folded:
        return True
    if "status code: 400" in folded and "tool" in folded:
        return True
    return "model not found" in folded or "try pulling" in folded


def suggest_tool_model(failed: tuple[str, ...], installed: tuple[str, ...] = ()) -> str:
    """Un modelo que sí acepta herramientas, ya instalado si hay uno."""
    blocked = set(failed)
    for name in installed:
        if name in blocked or _is_embedding(name):
            continue
        family = name.split(":", 1)[0]
        if any(family == item or family.startswith(f"{item}") for item in _TOOL_FAMILIES):
            if family.startswith("qwen3") and "embed" in name.casefold():
                continue
            return name
    for preferred in _PREFERRED_TOOL_MODELS:
        if preferred not in blocked:
            return preferred
    return "llama3.1:8b"


def fallback_reply(failed: tuple[str, ...], installed: tuple[str, ...] = ()) -> str:
    suggestion = suggest_tool_model(failed, installed)
    names = ", ".join(failed) if failed else "ninguno"
    if suggestion in set(installed):
        how = "Ya lo tenés instalado. Ponelo como modelo principal."
    else:
        how = f"Si no lo tenés: ollama pull {suggestion}."
    return (
        f"Ninguno de estos modelos puede usar las herramientas: {names}. "
        f"Uno que sí funciona es {suggestion}. {how}"
    )


def _is_embedding(name: str) -> bool:
    folded = name.casefold()
    return any(marker in folded for marker in _EMBEDDING_MARKERS)
