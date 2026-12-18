"""API local. No escribe el vault: delega en ``AssistantRuntime``."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import cast

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from obsidian_okf_assistant.agent.errors import (
    AgentError,
    ApprovalError,
    BudgetExceededError,
    PolicyDeniedError,
    UncertainMutationError,
)
from obsidian_okf_assistant.agent.models import (
    ApprovalCard,
    MutationRecord,
    MutationStatus,
    TurnOrigin,
    TurnRequest,
)
from obsidian_okf_assistant.agent.runtime import AssistantRuntime
from obsidian_okf_assistant.channels.local_api.auth import TokenRejected, require_token
from obsidian_okf_assistant.channels.local_api.schemas import (
    ApprovalCardDTO,
    ApproveCardRequestDTO,
    AuditUnlinkedDTO,
    CardsListDTO,
    ErrorDTO,
    HealthDTO,
    MutationDTO,
    PruningReportDTO,
    RejectCardRequestDTO,
    SourceCitationDTO,
    SyncReportDTO,
    TurnRequestDTO,
    TurnResponseDTO,
)
from obsidian_okf_assistant.memory.models import MemoryQuery, MemoryQueryResult
from obsidian_okf_assistant.memory.redaction import redact_secrets
from obsidian_okf_assistant.vault.errors import VaultConflictError

_VERSION = "0.1.0"


def create_app(
    runtime: AssistantRuntime,
    *,
    api_token: str | None = None,
    runtime_lock: threading.Lock | None = None,
) -> FastAPI:
    """Arma la app. ``/health`` no pide token. ``/v1/`` sí, si hay secreto.

    Si ``runtime_lock`` viene de afuera, el canal y la API comparten el mismo candado.
    """
    app = FastAPI(title="obsidian-okf-assistant")
    app.state.runtime = runtime
    app.state.lock = runtime_lock if runtime_lock is not None else threading.Lock()
    _install_handlers(app)
    app.add_api_route("/health", _health, methods=["GET"], response_model=HealthDTO)

    api = APIRouter(dependencies=[Depends(require_token(api_token))])
    api.add_api_route("/v1/sync", _sync, methods=["POST"], response_model=SyncReportDTO)
    api.add_api_route(
        "/v1/audit/unlinked",
        _audit,
        methods=["GET"],
        response_model=AuditUnlinkedDTO,
    )
    api.add_api_route(
        "/v1/chat/turns",
        _turn,
        methods=["POST"],
        response_model=TurnResponseDTO,
    )
    api.add_api_route("/v1/cards", _cards, methods=["GET"], response_model=CardsListDTO)
    api.add_api_route(
        "/v1/cards/{command_id}/approve",
        _approve,
        methods=["POST"],
        response_model=MutationDTO,
    )
    api.add_api_route(
        "/v1/cards/{command_id}/reject",
        _reject,
        methods=["POST"],
        response_model=MutationDTO,
    )
    api.add_api_route(
        "/v1/cards/{command_id}/reconcile",
        _reconcile,
        methods=["POST"],
        response_model=MutationDTO,
    )
    app.include_router(api)
    return app


def _health() -> HealthDTO:
    return HealthDTO(status="ok", version=_VERSION)


def _sync(request: Request) -> SyncReportDTO:
    with _guard(request) as runtime:
        report = runtime.sync_vault()
    return SyncReportDTO.model_validate(report.model_dump())


def _audit(request: Request) -> AuditUnlinkedDTO:
    with _guard(request) as runtime:
        paths = runtime.vault.audit_unlinked()
    return AuditUnlinkedDTO(paths=paths)


def _turn(body: TurnRequestDTO, request: Request) -> TurnResponseDTO:
    with _guard(request) as runtime:
        runtime.ensure_task(body.session_id, "obsidian")
        before = {card.command_id for card in runtime.list_pending_cards()}
        result = runtime.run_turn(
            TurnRequest(
                task_id=body.session_id,
                origin=TurnOrigin(body.origin),
                text=body.text,
                scopes=body.scopes,
            )
        )
        cards = tuple(
            _card_dto(card)
            for card in runtime.list_pending_cards()
            if card.command_id not in before
        )
        found = runtime.memory.query(MemoryQuery(text=body.text, scopes=body.scopes))
    return TurnResponseDTO(
        reply=result.reply,
        cards=cards,
        sources=_sources(found),
        pruning=PruningReportDTO.model_validate(found.report.model_dump()),
    )


def _cards(request: Request) -> CardsListDTO:
    with _guard(request) as runtime:
        pending = tuple(_card_dto(card) for card in runtime.list_pending_cards())
        reconciling = tuple(_mutation_dto(item) for item in runtime.list_reconciling_mutations())
    return CardsListDTO(pending=pending, reconciling=reconciling)


def _approve(command_id: str, body: ApproveCardRequestDTO, request: Request) -> MutationDTO:
    with _guard(request) as runtime:
        record = runtime.approve_card(command_id, body.actor)
    if record.status is MutationStatus.REJECTED_NO_EFFECT:
        raise VaultConflictError("el archivo cambió; no se escribió")
    return _mutation_dto(record)


def _reject(command_id: str, body: RejectCardRequestDTO, request: Request) -> MutationDTO:
    with _guard(request) as runtime:
        record = runtime.reject_card(command_id, body.actor, body.reason)
    return _mutation_dto(record)


def _reconcile(command_id: str, request: Request) -> MutationDTO:
    with _guard(request) as runtime:
        record = runtime.reconcile_uncertain(command_id)
    return _mutation_dto(record)


@contextmanager
def _guard(request: Request) -> Iterator[AssistantRuntime]:
    """Serializa el runtime: la conexión SQLite no es segura entre hilos."""
    runtime = _runtime(request)
    lock = cast(threading.Lock, request.app.state.lock)
    with lock:
        yield runtime


def _runtime(request: Request) -> AssistantRuntime:
    runtime = request.app.state.runtime
    if not isinstance(runtime, AssistantRuntime):
        raise TypeError("la app no tiene runtime")
    return runtime


def _card_dto(card: ApprovalCard) -> ApprovalCardDTO:
    return ApprovalCardDTO.model_validate(card.model_dump())


def _mutation_dto(record: MutationRecord) -> MutationDTO:
    return MutationDTO(
        command_id=record.command_id,
        task_id=record.task_id,
        source_path=record.source_path,
        status=record.status.value,
        risk=record.risk.value,
    )


def _sources(found: MemoryQueryResult) -> tuple[SourceCitationDTO, ...]:
    citations = [
        SourceCitationDTO(
            kind="fact",
            ref_id=item.fact_id,
            source_path=item.source_path,
            excerpt=item.text,
        )
        for item in found.facts
    ]
    citations.extend(
        SourceCitationDTO(
            kind="passage",
            ref_id=item.passage_id,
            source_path=item.source_path,
            excerpt=item.text,
        )
        for item in found.passages
    )
    return tuple(citations)


def _install_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AgentError, _on_agent_error)
    app.add_exception_handler(VaultConflictError, _on_conflict)
    app.add_exception_handler(TokenRejected, _on_token)


def _on_agent_error(_request: Request, exc: Exception) -> JSONResponse:
    status, code = _classify(exc)
    return _error(status, code, exc)


def _on_conflict(_request: Request, exc: Exception) -> JSONResponse:
    return _error(409, "CONFLICT", exc)


def _on_token(_request: Request, _exc: Exception) -> JSONResponse:
    return JSONResponse(
        status_code=401,
        content=ErrorDTO(code="UNAUTHORIZED", message="token inválido").model_dump(),
    )


def _classify(exc: Exception) -> tuple[int, str]:
    if isinstance(exc, PolicyDeniedError):
        return 403, "POLICY_DENIED"
    if isinstance(exc, UncertainMutationError):
        return 503, "MUTATION_UNCERTAIN"
    if isinstance(exc, BudgetExceededError):
        return 429, "BUDGET_EXCEEDED"
    if isinstance(exc, ApprovalError):
        if "no existe" in str(exc):
            return 404, "NOT_FOUND"
        return 409, "CONFLICT"
    if isinstance(exc, AgentError) and "no existe" in str(exc):
        return 404, "NOT_FOUND"
    return 500, "INTERNAL"


def _error(status: int, code: str, exc: Exception) -> JSONResponse:
    message, _count = redact_secrets(str(exc))
    return JSONResponse(
        status_code=status,
        content=ErrorDTO(code=code, message=message).model_dump(),
    )
