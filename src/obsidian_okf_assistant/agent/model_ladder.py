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
        options: dict[str, float],
        request_params: dict[str, bool],
    ) -> object: ...


def _build_ollama(spec: ModelSpec) -> object:
    """Agno 3.3 no tiene ``think=``. El cliente de Ollama sí, vía ``request_params``."""
    ctor = cast(_OllamaCtor, _ollama_class())
    return ctor(
        id=spec.model_id,
        host=spec.host,
        options={"temperature": 0.0},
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
    status = getattr(exc, "status_code", None)
    return isinstance(status, int) and 500 <= status <= 599
