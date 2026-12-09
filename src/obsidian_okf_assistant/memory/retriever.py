"""Consulta sobre las dos memorias, con poda y respaldo BM25."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from memgraphrag_core.retrieval.retriever import MemoryGuidedRetriever, RetrievalResult

from obsidian_okf_assistant.memory.models import (
    MemoryQuery,
    MemoryQueryResult,
    Namespace,
    OperationalEvent,
    OperationalEventType,
    PruningReport,
    SemanticRecord,
    StoredPassage,
)
from obsidian_okf_assistant.memory.store import SQLiteMemoryStore, _event_is_active
from obsidian_okf_assistant.memory.vault_sync import MemoryProjection

_CONSTRAINTS = frozenset(
    {
        OperationalEventType.TOOL_REJECTED,
        OperationalEventType.TOOL_FAILED,
        OperationalEventType.TOOL_TIMEOUT,
    }
)


def query_memory(
    store: SQLiteMemoryStore,
    vault: MemoryProjection,
    session: MemoryProjection,
    request: MemoryQuery,
) -> MemoryQueryResult:
    """Filtra por scope, completa con BM25 y separa los eventos operativos."""
    as_of = request.as_of or datetime.now(UTC)
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=UTC)
    selected = _selected(request)
    facts = _facts(store, selected, request.scopes)
    passages = _passages(store, selected, request.scopes)
    active_facts = [item for item in facts if not _fact_suppressed(item, as_of)]
    omitted_by_ttl = len(facts) - len(active_facts)
    omitted_by_ttl += _expired_events(store, selected, as_of)

    ranked_facts = _rank_facts(vault, session, request, as_of, active_facts)
    shown_facts = tuple(ranked_facts[: request.top_k_facts]) if request.top_k_facts > 0 else ()
    omitted_facts = max(0, len(active_facts) - len(shown_facts))

    ppr_ids = _ppr_passage_ids(vault, session, request, as_of, passages)
    used_bm25 = len(ppr_ids) < request.top_k_passages
    ordered_ids = list(ppr_ids)
    if used_bm25 and request.top_k_passages > 0:
        ordered_ids = _fill_bm25(store, selected, request, passages, ordered_ids)
    if request.top_k_passages > 0:
        ordered_ids = ordered_ids[: request.top_k_passages]
    else:
        ordered_ids = []
    by_id = {item.passage_id: item for item in passages}
    shown_passages = tuple(by_id[item_id] for item_id in ordered_ids if item_id in by_id)
    omitted_passages = max(0, len(passages) - len(shown_passages))
    constraints = _constraints(store, selected, as_of)
    return MemoryQueryResult(
        facts=shown_facts,
        passages=shown_passages,
        events=constraints,
        active_operational_constraints=constraints,
        report=PruningReport(
            omitted_by_ttl=omitted_by_ttl,
            omitted_by_topk_facts=omitted_facts,
            omitted_by_topk_passages=omitted_passages,
            used_bm25_fallback=used_bm25,
        ),
    )


def _selected(request: MemoryQuery) -> tuple[Namespace, ...]:
    chosen: list[Namespace] = []
    if request.include_vault:
        chosen.append("vault")
    if request.include_session:
        chosen.append("session")
    return tuple(chosen)


def _scope_ok(scope: str, scopes: tuple[str, ...] | None) -> bool:
    if scopes is None:
        return True
    return scope in scopes


def _facts(
    store: SQLiteMemoryStore,
    namespaces: tuple[Namespace, ...],
    scopes: tuple[str, ...] | None,
) -> list[SemanticRecord]:
    rows: list[SemanticRecord] = []
    for namespace in namespaces:
        rows.extend(item for item in store.list_facts(namespace) if _scope_ok(item.scope, scopes))
    return rows


def _passages(
    store: SQLiteMemoryStore,
    namespaces: tuple[Namespace, ...],
    scopes: tuple[str, ...] | None,
) -> list[StoredPassage]:
    rows: list[StoredPassage] = []
    for namespace in namespaces:
        rows.extend(
            item for item in store.list_passages(namespace) if _scope_ok(item.scope, scopes)
        )
    return rows


def _fact_suppressed(record: SemanticRecord, as_of: datetime) -> bool:
    if record.is_invalidated:
        return True
    if record.ttl_seconds is None:
        return False
    created = datetime.fromisoformat(record.created_at)
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    deadline = created.astimezone(UTC) + timedelta(seconds=record.ttl_seconds)
    return as_of >= deadline


def _expired_events(
    store: SQLiteMemoryStore,
    namespaces: tuple[Namespace, ...],
    as_of: datetime,
) -> int:
    expired = 0
    for namespace in namespaces:
        for event in store.list_events(namespace):
            if not _event_is_active(event, as_of):
                expired += 1
    return expired


def _rank_facts(
    vault: MemoryProjection,
    session: MemoryProjection,
    request: MemoryQuery,
    as_of: datetime,
    active: list[SemanticRecord],
) -> list[SemanticRecord]:
    order = _retrieved_fact_ids(vault, session, request, as_of)
    rank = {fact_id: index for index, fact_id in enumerate(order)}
    return sorted(active, key=lambda item: (rank.get(item.fact_id, len(rank)), item.fact_id))


def _retrieved_fact_ids(
    vault: MemoryProjection,
    session: MemoryProjection,
    request: MemoryQuery,
    as_of: datetime,
) -> list[str]:
    found: list[str] = []
    if request.include_vault:
        found.extend(_retrieve_fact_ids(vault, request.text, as_of, request))
    if request.include_session:
        found.extend(_retrieve_fact_ids(session, request.text, as_of, request))
    return found


def _retrieve_fact_ids(
    projection: MemoryProjection,
    text: str,
    as_of: datetime,
    request: MemoryQuery,
) -> list[str]:
    if not projection.memory.passages and not projection.memory.facts:
        return []
    result = asyncio.run(_retrieve(projection, text, as_of, request))
    identifiers: list[str] = []
    for fact in result.facts:
        fact_id = str(fact.metadata.get("fact_id", fact.fact_id or fact.fact_key))
        if fact_id not in identifiers:
            identifiers.append(fact_id)
    return identifiers


def _ppr_passage_ids(
    vault: MemoryProjection,
    session: MemoryProjection,
    request: MemoryQuery,
    as_of: datetime,
    allowed: list[StoredPassage],
) -> list[str]:
    allowed_ids = {item.passage_id for item in allowed}
    found: list[str] = []
    views: list[MemoryProjection] = []
    if request.include_vault:
        views.append(vault)
    if request.include_session:
        views.append(session)
    for projection in views:
        if not projection.memory.passages and not projection.memory.facts:
            continue
        result = asyncio.run(_retrieve(projection, request.text, as_of, request))
        for passage in result.passages:
            if passage.id in allowed_ids and passage.id not in found:
                found.append(passage.id)
    return found


async def _retrieve(
    projection: MemoryProjection,
    text: str,
    as_of: datetime,
    request: MemoryQuery,
) -> RetrievalResult:
    retriever = MemoryGuidedRetriever(
        memory_state=projection.memory,
        graph_store=projection.graph,
        vector_store=projection.vectors,
        top_k_facts=max(request.top_k_facts, 1),
        top_k_passages=max(request.top_k_passages, 1),
        direct_pas_k=max(request.top_k_passages, 1),
    )
    return await retriever.retrieve(text, as_of=as_of)


def _fill_bm25(
    store: SQLiteMemoryStore,
    namespaces: tuple[Namespace, ...],
    request: MemoryQuery,
    allowed: list[StoredPassage],
    ordered: list[str],
) -> list[str]:
    allowed_ids = {item.passage_id for item in allowed}
    filled = list(ordered)
    for namespace in namespaces:
        for passage in store.search_bm25(
            namespace,
            request.text,
            request.scopes,
            limit=request.top_k_passages,
        ):
            if passage.passage_id not in allowed_ids or passage.passage_id in filled:
                continue
            filled.append(passage.passage_id)
            if len(filled) >= request.top_k_passages:
                return filled
    return filled


def _constraints(
    store: SQLiteMemoryStore,
    namespaces: tuple[Namespace, ...],
    as_of: datetime,
) -> tuple[OperationalEvent, ...]:
    chosen: list[OperationalEvent] = []
    for namespace in namespaces:
        for event in store.list_events(namespace):
            if event.event_type not in _CONSTRAINTS:
                continue
            if _event_is_active(event, as_of):
                chosen.append(event)
    return tuple(chosen)
