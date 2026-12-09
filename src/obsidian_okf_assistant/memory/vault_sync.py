"""Sync de solo lectura del vault y proyección in-memory de memgraphrag-core."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from memgraphrag_core.domain.models import (
    EDGE_EVIDENCE_IN,
    EDGE_INSTANTIATES,
    LAYER_M_FAC,
    LAYER_M_ONT,
    LAYER_M_PAS,
    NODE_FACT,
    NODE_PASSAGE,
    NODE_SCHEMA,
    Fact,
    FactCategory,
    GlobalMemoryState,
    Passage,
)
from memgraphrag_core.infrastructure.in_memory_vector_store import InMemoryVectorStore
from memgraphrag_core.infrastructure.networkx_graph_store import NetworkXGraphStore
from memgraphrag_core.interfaces.graph_store import GraphEdge, GraphNode

from obsidian_okf_assistant.memory.models import (
    EvidenceRef,
    Namespace,
    SemanticCategory,
    SemanticRecord,
    StoredPassage,
    SyncReport,
)
from obsidian_okf_assistant.memory.store import SQLiteMemoryStore
from obsidian_okf_assistant.vault.audit import _resolve_markdown, _resolve_wikilink, _visible_notes
from obsidian_okf_assistant.vault.chunks import build_chunks
from obsidian_okf_assistant.vault.errors import VaultPathError, VaultValidationError
from obsidian_okf_assistant.vault.models import LinkKind, Note
from obsidian_okf_assistant.vault.parse import _split_frontmatter
from obsidian_okf_assistant.vault.repository import VaultRepository

_NAMESPACE: Namespace = "vault"


@dataclass
class MemoryProjection:
    """Estado in-memory listo para ``MemoryGuidedRetriever``."""

    memory: GlobalMemoryState
    graph: NetworkXGraphStore
    vectors: InMemoryVectorStore


@dataclass(frozen=True)
class _IndexedNote:
    source_path: str
    digest: str
    note: Note
    scope: str
    tags: tuple[str, ...]
    peers: frozenset[str]


def sync_vault(store: SQLiteMemoryStore, vault_repo: VaultRepository) -> SyncReport:
    """Indexa el vault en SQLite. No escribe notas ni llama a un LLM."""
    current = _scan(vault_repo)
    stored = {row[0]: row[3] for row in store.list_vault_files(_NAMESPACE)}
    added = updated = unchanged = 0
    now = datetime.now(UTC).isoformat()
    for path, item in current.items():
        previous = stored.get(path)
        if previous == item.digest:
            unchanged += 1
            continue
        if previous is None:
            added += 1
        else:
            updated += 1
        _reindex(store, item, now)
    deleted = 0
    for path in stored:
        if path in current:
            continue
        store.delete_passages(_NAMESPACE, path)
        store.delete_facts_for_source(_NAMESPACE, path)
        store.delete_vault_file(_NAMESPACE, path)
        deleted += 1
    return SyncReport(added=added, updated=updated, deleted=deleted, unchanged=unchanged)


def rebuild_projection(store: SQLiteMemoryStore, namespace: Namespace) -> MemoryProjection:
    """Reconstruye ``GlobalMemoryState(tau=1)``, el grafo y el vector store."""
    projection = MemoryProjection(
        memory=GlobalMemoryState(tau=1),
        graph=NetworkXGraphStore(),
        vectors=InMemoryVectorStore(),
    )
    asyncio.run(
        _populate(
            projection,
            store.list_passages(namespace),
            store.list_facts(namespace),
        )
    )
    return projection


def _scan(vault_repo: VaultRepository) -> dict[str, _IndexedNote]:
    root = vault_repo.vault_root.resolve()
    visible = tuple(sorted(_visible_notes(root)))
    peers = frozenset(visible)
    found: dict[str, _IndexedNote] = {}
    for relative in visible:
        data = (root / relative).read_bytes()
        try:
            note = vault_repo.parse_note(Path(relative))
        except (VaultPathError, VaultValidationError):
            continue
        scope, tags = _scope_and_tags(data.decode("utf-8"))
        found[relative] = _IndexedNote(
            source_path=relative,
            digest=hashlib.sha256(data).hexdigest(),
            note=note,
            scope=scope,
            tags=tags,
            peers=peers,
        )
    return found


def _scope_and_tags(text: str) -> tuple[str, tuple[str, ...]]:
    present, metadata, _body = _split_frontmatter(text)
    if not present:
        return "personal", ()
    raw_scope = metadata.get("scope")
    scope = raw_scope.strip() if isinstance(raw_scope, str) and raw_scope.strip() else "personal"
    tags = _as_tags(metadata.get("tags")) or _as_tags(metadata.get("tag"))
    return scope, tags


def _as_tags(value: object) -> tuple[str, ...]:
    if isinstance(value, str) and value.strip():
        return (value.strip(),)
    if isinstance(value, list):
        return tuple(item.strip() for item in value if isinstance(item, str) and item.strip())
    return ()


def _reindex(store: SQLiteMemoryStore, item: _IndexedNote, stamp: str) -> None:
    store.delete_passages(_NAMESPACE, item.source_path)
    store.delete_facts_for_source(_NAMESPACE, item.source_path)
    passages: list[StoredPassage] = []
    for chunk in build_chunks(item.note):
        passages.append(
            store.upsert_passage(
                StoredPassage(
                    passage_id=chunk.chunk_id,
                    namespace=_NAMESPACE,
                    scope=item.scope,
                    source_path=item.source_path,
                    concept_id=item.note.concept_id,
                    chunk_id=chunk.chunk_id,
                    text=chunk.text,
                    created_at=stamp,
                )
            )
        )
    evidence = tuple(
        EvidenceRef(
            kind="passage",
            ref_id=passage.passage_id,
            source_path=item.source_path,
            excerpt=passage.text[:180],
        )
        for passage in passages
    )
    for record in _deterministic_facts(item, evidence, stamp):
        store.upsert_fact(record)
    store.upsert_vault_file(
        namespace=_NAMESPACE,
        source_path=item.source_path,
        concept_id=item.note.concept_id,
        scope=item.scope,
        content_hash=item.digest,
        updated_at=datetime.now(UTC),
    )


def _deterministic_facts(
    item: _IndexedNote,
    evidence: tuple[EvidenceRef, ...],
    stamp: str,
) -> tuple[SemanticRecord, ...]:
    if not evidence:
        return ()
    records = [_fact(item, "HAS_TYPE", label, evidence, stamp) for label in _type_labels(item.note)]
    records.extend(_fact(item, "TAGGED_WITH", tag, evidence, stamp) for tag in item.tags)
    records.extend(
        _fact(item, "LINKS_TO", target, evidence, stamp) for target in _resolved_targets(item)
    )
    return tuple(records)


def _type_labels(note: Note) -> tuple[str, ...]:
    labels: list[str] = []
    if isinstance(note.type, str) and note.type.strip():
        labels.append(note.type.strip())
    if isinstance(note.tipo, str) and note.tipo.strip() and note.tipo.strip() not in labels:
        labels.append(note.tipo.strip())
    return tuple(labels)


def _resolved_targets(item: _IndexedNote) -> tuple[str, ...]:
    targets: list[str] = []
    for link in item.note.links:
        resolved: str | None
        if link.kind is LinkKind.MARKDOWN:
            resolved = _resolve_markdown(item.source_path, link.target, set(item.peers))
        elif link.kind in {LinkKind.WIKILINK, LinkKind.EMBED}:
            resolved = _resolve_wikilink(link.target, set(item.peers))
        else:
            resolved = None
        if resolved is None or not resolved.endswith(".md"):
            continue
        concept = resolved.removesuffix(".md")
        if concept not in targets:
            targets.append(concept)
    return tuple(targets)


def _fact(
    item: _IndexedNote,
    relation: str,
    tail: str,
    evidence: tuple[EvidenceRef, ...],
    stamp: str,
) -> SemanticRecord:
    return SemanticRecord(
        fact_id=f"{item.source_path}::{relation}::{tail}",
        namespace=_NAMESPACE,
        scope=item.scope,
        category=SemanticCategory.FACT,
        text=f"{item.note.concept_id} {relation} {tail}",
        evidence=evidence,
        source_path=item.source_path,
        created_at=stamp,
        relation=relation,
        head_entity=item.note.concept_id,
        tail_entity=tail,
    )


async def _populate(
    projection: MemoryProjection,
    passages: tuple[StoredPassage, ...],
    records: tuple[SemanticRecord, ...],
) -> None:
    for passage in passages:
        core = Passage(
            id=passage.passage_id,
            text=passage.text,
            metadata={
                "scope": passage.scope,
                "source_path": passage.source_path,
                "concept_id": passage.concept_id,
                "namespace": passage.namespace,
            },
        )
        projection.memory.add_passage(core)
        await projection.vectors.add_texts(
            texts=[passage.text],
            ids=[passage.passage_id],
            metadatas=[core.metadata],
            namespace=LAYER_M_PAS,
        )
        await projection.graph.add_node(GraphNode(id=f"pas_{passage.passage_id}", label=NODE_PASSAGE))

    for record in records:
        fact = _to_fact(record)
        if fact is None:
            continue
        projection.memory.register_schema_candidate(fact.head_type, fact.relation, fact.tail_type)
        accepted = projection.memory.add_fact(fact)
        if accepted is None:
            continue
        schema = projection.memory.ontologies[accepted.schema_key]
        await projection.vectors.add_texts(
            texts=[f"{schema.head_type} {schema.relation} {schema.tail_type}"],
            ids=[schema.schema_key],
            namespace=LAYER_M_ONT,
        )
        await projection.graph.add_node(
            GraphNode(
                id=f"ont_{schema.schema_key}",
                label=NODE_SCHEMA,
                properties={"frequency": schema.frequency},
            )
        )
        await projection.vectors.add_texts(
            texts=[f"{accepted.head_entity} {accepted.relation} {accepted.tail_entity}"],
            ids=[accepted.fact_key],
            metadatas=[{"fact_id": record.fact_id, "scope": record.scope}],
            namespace=LAYER_M_FAC,
        )
        fact_node = f"fact_{accepted.fact_key}"
        await projection.graph.add_node(
            GraphNode(id=fact_node, label=NODE_FACT, properties=accepted.graph_properties())
        )
        await projection.graph.add_edge(
            GraphEdge(
                source_id=f"ont_{accepted.schema_key}",
                target_id=fact_node,
                relation=EDGE_INSTANTIATES,
            )
        )
        for passage_id in accepted.passage_ids:
            await projection.graph.add_node(GraphNode(id=f"pas_{passage_id}", label=NODE_PASSAGE))
            await projection.graph.add_edge(
                GraphEdge(
                    source_id=fact_node,
                    target_id=f"pas_{passage_id}",
                    relation=EDGE_EVIDENCE_IN,
                )
            )


def _to_fact(record: SemanticRecord) -> Fact | None:
    head, relation, tail, head_type, tail_type = _triple(record)
    passage_ids = [item.ref_id for item in record.evidence if item.ref_id]
    created = _created_at(record.created_at)
    return Fact(
        fact_id=record.fact_id,
        head_entity=head,
        head_type=head_type,
        relation=relation,
        tail_entity=tail,
        tail_type=tail_type,
        passage_ids=passage_ids,
        source_passage_id=passage_ids[0] if passage_ids else "",
        category=_fact_category(record),
        created_at=created,
        ttl_seconds=record.ttl_seconds,
        is_invalidated=record.is_invalidated,
        metadata={
            "scope": record.scope,
            "semantic_category": record.category.value,
            "source_path": record.source_path or "",
            "namespace": record.namespace,
            "fact_id": record.fact_id,
        },
    )


def _triple(record: SemanticRecord) -> tuple[str, str, str, str, str]:
    relation = record.relation or "STATED"
    head = record.head_entity or record.fact_id
    tail = record.tail_entity or record.text
    tail_type = "Text"
    if relation == "HAS_TYPE":
        tail_type = "Type"
    elif relation == "TAGGED_WITH":
        tail_type = "Tag"
    elif relation == "LINKS_TO":
        tail_type = "Note"
    return head, relation, tail, "Note", tail_type


def _fact_category(record: SemanticRecord) -> FactCategory:
    if record.category in {SemanticCategory.FACT, SemanticCategory.USER_PREFERENCE}:
        return FactCategory.DECLARATIVE
    if record.category in {SemanticCategory.BUSINESS_CONSTRAINT, SemanticCategory.POLICY_CONSTRAINT}:
        return FactCategory.HARD_CONSTRAINT
    if record.is_rejection:
        return FactCategory.REJECTED_OPTION
    return FactCategory.DECLARATIVE


def _created_at(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)
