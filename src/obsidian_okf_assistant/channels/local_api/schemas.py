"""DTOs congelados de la API local. El mismo JSON lo va a leer el plugin."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict


class HealthDTO(BaseModel):
    """Salud del proceso. No pide token."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: str
    version: str


class SyncReportDTO(BaseModel):
    """Altas, cambios y bajas de un sync."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    added: int = 0
    updated: int = 0
    deleted: int = 0
    unchanged: int = 0


class AuditUnlinkedDTO(BaseModel):
    """Notas sin enlaces de entrada."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    paths: tuple[str, ...]


class SourceCitationDTO(BaseModel):
    """Fuente citada en el turno."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str
    ref_id: str
    source_path: str | None = None
    excerpt: str


class PruningReportDTO(BaseModel):
    """Poda aplicada a la consulta del turno."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    omitted_by_ttl: int = 0
    omitted_by_topk_facts: int = 0
    omitted_by_topk_passages: int = 0
    used_bm25_fallback: bool = False


class ApprovalCardDTO(BaseModel):
    """Tarjeta que el plugin muestra aparte del chat."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    command_id: str
    approved_payload_hash: str
    expected_sha256: str | None
    unified_diff: str
    created_at: str
    expires_at: str
    consumed_at: str | None = None


class MutationDTO(BaseModel):
    """Estado de una mutación después de aprobar, rechazar o reconciliar."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    command_id: str
    task_id: str
    source_path: str
    status: str
    risk: str


class TurnRequestDTO(BaseModel):
    """Pedido de un turno. ``origin`` queda en ``USER`` si el plugin no lo manda."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str
    text: str
    scopes: tuple[str, ...] | None = None
    origin: Literal["USER", "AUTONOMOUS"] = "USER"


class TurnResponseDTO(BaseModel):
    """Respuesta, tarjetas nuevas, fuentes y poda."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    reply: str
    cards: tuple[ApprovalCardDTO, ...]
    sources: tuple[SourceCitationDTO, ...]
    pruning: PruningReportDTO


class CardsListDTO(BaseModel):
    """Pendientes y mutaciones que esperan lectura del disco."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    pending: tuple[ApprovalCardDTO, ...]
    reconciling: tuple[MutationDTO, ...]


class ApproveCardRequestDTO(BaseModel):
    """Quién aprueba. El canal no inventa el actor."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    actor: str


class RejectCardRequestDTO(BaseModel):
    """Rechazo con motivo opcional."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    actor: str
    reason: str = ""


class ErrorDTO(BaseModel):
    """Error de dominio. Sin stacktrace y sin secretos."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str
    message: str
