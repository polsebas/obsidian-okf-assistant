"""Modelos congelados de la memoria. Sin IO."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict

Namespace = Literal["vault", "session"]


class SemanticCategory(StrEnum):
    """Hecho semántico. No es un evento operativo."""

    FACT = "FACT"
    USER_PREFERENCE = "USER_PREFERENCE"
    BUSINESS_CONSTRAINT = "BUSINESS_CONSTRAINT"
    POLICY_CONSTRAINT = "POLICY_CONSTRAINT"
    DECISION = "DECISION"


class OperationalEventType(StrEnum):
    """Evento del Execution Ledger."""

    TOOL_INVOKED = "TOOL_INVOKED"
    TOOL_SUCCEEDED = "TOOL_SUCCEEDED"
    TOOL_REJECTED = "TOOL_REJECTED"
    TOOL_FAILED = "TOOL_FAILED"
    TOOL_TIMEOUT = "TOOL_TIMEOUT"


class EvidenceRef(BaseModel):
    """Evidencia discriminada por ``kind``."""

    model_config = ConfigDict(frozen=True)

    kind: str
    ref_id: str
    source_path: str | None = None
    excerpt: str | None = None


class SemanticRecord(BaseModel):
    """Fila de ``M_fac``."""

    model_config = ConfigDict(frozen=True)

    fact_id: str
    namespace: Namespace
    scope: str = "personal"
    category: SemanticCategory
    text: str
    evidence: tuple[EvidenceRef, ...] = ()
    source_path: str | None = None
    created_at: str
    relation: str | None = None
    head_entity: str | None = None
    tail_entity: str | None = None
    is_rejection: bool = False
    ttl_seconds: int | None = None
    is_invalidated: bool = False


class OperationalEvent(BaseModel):
    """Fila append-only de ``ledger_events``."""

    model_config = ConfigDict(frozen=True)

    namespace: Namespace
    event_type: OperationalEventType
    text: str
    created_at: str
    ttl_seconds: int | None = None
    prev_hash: str
    entry_hash: str


class StoredPassage(BaseModel):
    """Pasaje durable de ``M_pas``."""

    model_config = ConfigDict(frozen=True)

    passage_id: str
    namespace: Namespace
    scope: str
    source_path: str
    concept_id: str
    chunk_id: str
    text: str
    content_hash: str = ""
    created_at: str


class RedactionResult(BaseModel):
    """Texto ya redactado y, si hacía falta, truncado."""

    model_config = ConfigDict(frozen=True)

    text: str
    redaction_count: int
    truncated: bool


class PruningReport(BaseModel):
    """Recorte aplicado por ``query()``. Lo llena M2-T4."""

    model_config = ConfigDict(frozen=True)

    omitted_by_ttl: int = 0
    omitted_by_topk_facts: int = 0
    omitted_by_topk_passages: int = 0
    used_bm25_fallback: bool = False


class SyncReport(BaseModel):
    """Resultado de un sync del vault."""

    model_config = ConfigDict(frozen=True)

    added: int = 0
    updated: int = 0
    deleted: int = 0
    unchanged: int = 0


class MemoryQuery(BaseModel):
    """Consulta. ``scopes=None`` lo resuelve la sesión, no el store."""

    model_config = ConfigDict(frozen=True)

    text: str
    namespace: Namespace = "vault"
    scopes: tuple[str, ...] | None = None
    top_k_facts: int = 8
    top_k_passages: int = 8
    include_vault: bool = True
    include_session: bool = True
    as_of: datetime | None = None


class MemoryQueryResult(BaseModel):
    """Hechos, pasajes y eventos vigentes, con el reporte de pruning."""

    model_config = ConfigDict(frozen=True)

    facts: tuple[SemanticRecord, ...] = ()
    passages: tuple[StoredPassage, ...] = ()
    events: tuple[OperationalEvent, ...] = ()
    active_operational_constraints: tuple[OperationalEvent, ...] = ()
    report: PruningReport
