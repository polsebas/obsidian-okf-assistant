"""Modelo falso para el canal. No abre la red."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field

from agno.models.base import Model
from agno.models.response import ModelResponse


@dataclass
class ScriptedModel(Model):
    id: str = "scripted"
    provider: str = "scripted"
    script: list[dict[str, object]] = field(default_factory=list)
    requests: list[object] = field(default_factory=list)

    def invoke(
        self,
        messages: list[object],
        assistant_message: object,
        **kwargs: object,
    ) -> ModelResponse:
        del assistant_message, kwargs
        self.requests.append(messages)
        step = self.script.pop(0)
        content = step.get("content")
        tool_calls = step.get("tool_calls")
        return ModelResponse(
            role="assistant",
            content=None if content is None else str(content),
            tool_calls=list(tool_calls) if isinstance(tool_calls, list) else [],
        )

    async def ainvoke(self, *args: object, **kwargs: object) -> ModelResponse:
        del args, kwargs
        raise NotImplementedError

    def invoke_stream(self, *args: object, **kwargs: object) -> Iterator[ModelResponse]:
        yield self.invoke(*args, **kwargs)

    async def ainvoke_stream(self, *args: object, **kwargs: object) -> AsyncIterator[ModelResponse]:
        del args, kwargs
        if False:
            yield ModelResponse()
        raise NotImplementedError

    def _parse_provider_response(self, response: object, **kwargs: object) -> ModelResponse:
        del kwargs
        assert isinstance(response, ModelResponse)
        return response

    def _parse_provider_response_delta(self, response: object) -> ModelResponse:
        assert isinstance(response, ModelResponse)
        return response
