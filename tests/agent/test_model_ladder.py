"""M3-T2: escalera offline, breaker técnico y fail-closed."""

from __future__ import annotations

import sys
import types
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from obsidian_okf_assistant.agent.errors import AgentError, BudgetExceededError
from obsidian_okf_assistant.agent.model_ladder import (
    ModelFactory,
    ModelLadder,
    ModelSpec,
    ModelTier,
    fallback_reply,
    model_reply_unusable,
    soften_model_failure,
    suggest_tool_model,
    unique_model_ids,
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


def test_a_context_overflow_does_not_reach_the_user() -> None:
    raw = "no user query found in messages (status code: 500)"
    softened = soften_model_failure(raw)
    assert "500" not in softened
    assert "más corta" in softened
    assert soften_model_failure("el índice de HIP tiene una referencia") == (
        "el índice de HIP tiene una referencia"
    )


def test_ollama_factory_is_offline_and_extensible() -> None:
    spec = ModelSpec(provider="ollama", model_id="qwen3.5:3b", host="http://127.0.0.1:11434")
    model = ModelFactory().build(spec)
    assert type(model).__name__ == "Ollama"
    assert getattr(model, "id", None) == "qwen3.5:3b"
    assert getattr(model, "host", None) == "http://127.0.0.1:11434"
    assert getattr(model, "options", None) == {"temperature": 0.0, "num_ctx": 32768}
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


def test_unsupported_tools_switches_model_and_suggests_one_that_works() -> None:
    class Reply:
        def __init__(self, content: str) -> None:
            self.content = content

    seen: list[str] = []

    def run_one(model_id: str) -> Reply:
        seen.append(model_id)
        if model_id.startswith("deepseek"):
            return Reply("registry.ollama.ai/library/deepseek-r1:8b does not support tools (status code: 400)")
        return Reply("entendido")

    ids = unique_model_ids("deepseek-r1:8b", "deepseek-r1:8b", "qwen3:8b")
    assert ids == ("deepseek-r1:8b", "qwen3:8b")
    replies = [run_one(model_id) for model_id in ids if True]
    usable = [item.content for item in replies if not model_reply_unusable(item.content)]
    assert usable == ["entendido"]
    assert seen == ["deepseek-r1:8b", "qwen3:8b"]
    assert model_reply_unusable(replies[0].content)
    suggestion = suggest_tool_model(
        ("deepseek-r1:8b",),
        ("nomic-embed-text:latest", "qwen3:8b"),
    )
    assert suggestion == "qwen3:8b"
    text = fallback_reply(("deepseek-r1:8b",), ("nomic-embed-text:latest",))
    assert "qwen3:8b" in text
    assert "nomic-embed" not in text
    assert "ollama pull" in text
    blocked = fallback_reply(("deepseek-r1:8b", "qwen3:8b"), ())
    assert "qwen2.5:7b" in blocked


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


def test_openai_like_needs_the_optional_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = builtins_import()

    def blocked(name: str, *args: object, **kwargs: object) -> object:
        if name == "agno.models.openai.like" or name.startswith("agno.models.openai."):
            raise ImportError("openai ausente")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", blocked)
    spec = ModelSpec(
        provider="lemonade",
        model_id="qwen",
        host="http://127.0.0.1:13305",
        base_url="http://127.0.0.1:13305/v1",
    )
    with pytest.raises(AgentError, match="uv sync --extra openai"):
        ModelFactory().build(spec)


def test_openai_like_and_lemonade_build_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_openai(monkeypatch)
    factory = ModelFactory()
    for provider in ("openai_like", "lemonade"):
        model = factory.build(
            ModelSpec(
                provider=provider,
                model_id="qwen3.5:9b",
                host="http://127.0.0.1:13305",
                base_url="http://127.0.0.1:13305/v1",
            )
        )
        assert type(model).__name__ == "OpenAILike"
        assert getattr(model, "id", None) == "qwen3.5:9b"
        assert getattr(model, "base_url", None) == "http://127.0.0.1:13305/v1"
        assert getattr(model, "api_key", None) == "not-provided"
        assert getattr(model, "temperature", None) == 0.0
        params = getattr(model, "request_params", None) or {}
        assert "think" not in params


def test_timeout_and_502_open_the_breaker_and_400_does_not() -> None:
    factory = ModelFactory()
    factory.register("fake", lambda spec: spec.model_id)
    ladder = _ladder(factory, [_START])

    def timed_out(model: object) -> str:
        if model == "router":
            raise httpx.TimeoutException("tardó")
        return "ok"

    assert ladder.execute(ModelTier.ROUTER, timed_out) == "ok"
    assert ladder.is_open(ModelTier.ROUTER)

    upstream = _ladder(factory, [_START])

    def unavailable(model: object) -> str:
        if model == "router":
            raise _HttpError(502)
        return "ok"

    assert upstream.execute(ModelTier.ROUTER, unavailable) == "ok"
    assert upstream.is_open(ModelTier.ROUTER)

    fresh = _ladder(factory, [_START])

    def bad_request(model: object) -> str:
        del model
        raise _HttpError(400)

    with pytest.raises(_HttpError):
        fresh.execute(ModelTier.PRIMARY, bad_request)
    assert fresh.is_open(ModelTier.PRIMARY) is False

    guarded = _ladder(factory, [_START])
    with pytest.raises(BudgetExceededError):
        guarded.execute(ModelTier.ROUTER, lambda model: str(model), guard=_budget)
    assert guarded.is_open(ModelTier.ROUTER) is False

    def ledger(model: object) -> str:
        del model
        raise MemoryPersistenceError("ledger")

    with pytest.raises(MemoryPersistenceError):
        guarded.execute(ModelTier.HEAVY, ledger)
    assert guarded.is_open(ModelTier.HEAVY) is False


def _budget() -> None:
    raise BudgetExceededError("presupuesto")


def builtins_import() -> object:
    import builtins

    return builtins.__import__


def _install_fake_openai(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(sys.modules):
        if name == "agno.models.openai" or name.startswith("agno.models.openai."):
            monkeypatch.delitem(sys.modules, name, raising=False)

    def install(name: str) -> types.ModuleType:
        module = types.ModuleType(name)
        monkeypatch.setitem(sys.modules, name, module)
        return module

    openai = install("openai")
    types_mod = install("openai.types")
    chat = install("openai.types.chat")
    chunk = install("openai.types.chat.chat_completion_chunk")
    responses = install("openai.types.responses")
    for module in (openai, types_mod, chat, chunk, responses):
        module.__dict__.update({key: type(key, (), {}) for key in _OPENAI_NAMES})
    openai.types = types_mod
    types_mod.chat = chat
    chat.chat_completion_chunk = chunk
    types_mod.responses = responses


_OPENAI_NAMES = (
    "APIConnectionError",
    "APIStatusError",
    "AsyncOpenAI",
    "ChatCompletion",
    "ChatCompletionAudio",
    "ChatCompletionChunk",
    "ChoiceDelta",
    "ChoiceDeltaToolCall",
    "CompletionUsage",
    "OpenAI",
    "RateLimitError",
    "Response",
    "ResponseReasoningItem",
    "ResponseStreamEvent",
    "ResponseUsage",
)
