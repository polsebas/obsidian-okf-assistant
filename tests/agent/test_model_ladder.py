"""M3-T2: escalera offline, breaker técnico y fail-closed."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from obsidian_okf_assistant.agent.errors import AgentError, BudgetExceededError
from obsidian_okf_assistant.agent.model_ladder import (
    ModelFactory,
    ModelLadder,
    ModelSpec,
    ModelTier,
)
from obsidian_okf_assistant.memory.errors import MemoryPersistenceError

_START = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


class _HttpError(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"http {status_code}")
        self.status_code = status_code


def _ladder(factory: ModelFactory, clock: list[datetime]) -> ModelLadder:
    specs = {
        ModelTier.ROUTER: ModelSpec(provider="fake", model_id="router", host="http://router"),
        ModelTier.PRIMARY: ModelSpec(provider="fake", model_id="primary", host="http://primary"),
        ModelTier.HEAVY: ModelSpec(provider="fake", model_id="heavy", host="http://heavy"),
    }
    return ModelLadder(specs, factory, clock=lambda: clock[0])


def test_ollama_factory_is_offline_and_extensible() -> None:
    spec = ModelSpec(provider="ollama", model_id="qwen3.5:3b", host="http://127.0.0.1:11434")
    model = ModelFactory().build(spec)
    assert type(model).__name__ == "Ollama"
    assert getattr(model, "id", None) == "qwen3.5:3b"
    assert getattr(model, "host", None) == "http://127.0.0.1:11434"
    assert getattr(model, "options", None) == {"temperature": 0.0}
    assert getattr(model, "request_params", None) == {"think": False}
    thinking = ModelFactory().build(
        ModelSpec(provider="ollama", model_id="qwen3.5:9b", host="http://127.0.0.1:11434", think=True)
    )
    assert getattr(thinking, "request_params", None) == {"think": True}
    factory = ModelFactory()
    factory.register("fake", lambda item: {"id": item.model_id})
    assert factory.build(ModelSpec(provider="fake", model_id="x", host="h")) == {"id": "x"}
    with pytest.raises(AgentError):
        factory.build(ModelSpec(provider="missing", model_id="x", host="h"))


def test_technical_failure_opens_breaker_and_uses_the_next_tier() -> None:
    seen: list[str] = []
    clock = [_START]
    factory = ModelFactory()
    factory.register("fake", lambda spec: spec.model_id)

    def operation(model: object) -> str:
        seen.append(str(model))
        if model == "router":
            raise TimeoutError("timeout")
        if model == "primary":
            raise ConnectionRefusedError("rechazada")
        return "heavy-ok"

    ladder = _ladder(factory, clock)
    assert ladder.execute(ModelTier.ROUTER, operation) == "heavy-ok"
    assert seen == ["router", "primary", "heavy"]
    assert ladder.is_open(ModelTier.ROUTER)
    assert ladder.is_open(ModelTier.PRIMARY)
    seen.clear()
    assert ladder.execute(ModelTier.ROUTER, operation) == "heavy-ok"
    assert seen == ["heavy"]
    clock[0] = _START + timedelta(seconds=61)
    assert ladder.is_open(ModelTier.ROUTER) is False


def test_http_5xx_degrades_and_client_error_does_not() -> None:
    factory = ModelFactory()
    factory.register("fake", lambda spec: spec.model_id)
    ladder = _ladder(factory, [_START])

    def five_hundred(model: object) -> str:
        if model == "router":
            raise _HttpError(503)
        return "ok"

    assert ladder.execute(ModelTier.ROUTER, five_hundred) == "ok"

    def bad_request(model: object) -> str:
        raise _HttpError(400)

    fresh = _ladder(factory, [_START])
    with pytest.raises(_HttpError):
        fresh.execute(ModelTier.PRIMARY, bad_request)
    assert fresh.is_open(ModelTier.PRIMARY) is False


def test_budget_and_ledger_do_not_open_the_breaker() -> None:
    calls: list[str] = []
    factory = ModelFactory()
    factory.register("fake", lambda spec: spec.model_id)
    ladder = _ladder(factory, [_START])

    def guard() -> None:
        raise BudgetExceededError("presupuesto")

    with pytest.raises(BudgetExceededError):
        ladder.execute(ModelTier.ROUTER, lambda model: str(model), guard=guard)
    assert ladder.is_open(ModelTier.ROUTER) is False

    def operation(model: object) -> str:
        calls.append(str(model))
        raise MemoryPersistenceError("ledger")

    with pytest.raises(MemoryPersistenceError):
        ladder.execute(ModelTier.ROUTER, operation)
    assert calls == ["router"]
    assert ladder.is_open(ModelTier.ROUTER) is False
    with pytest.raises(MemoryPersistenceError):
        ladder.execute(ModelTier.ROUTER, operation)
    assert calls == ["router", "router"]
