"""M2-T1: modelos congelados y el pin de memgraphrag-core sin Chroma."""

from __future__ import annotations

import importlib.util

import pytest
from memgraphrag_core import GlobalMemoryState, Passage
from pydantic import ValidationError

from obsidian_okf_assistant.memory.errors import (
    LedgerIntegrityError,
    MemoryError,
    MemoryPersistenceError,
    RedactionError,
)
from obsidian_okf_assistant.memory.models import (
    EvidenceRef,
    MemoryQuery,
    MemoryQueryResult,
    OperationalEvent,
    OperationalEventType,
    PruningReport,
    SemanticCategory,
    SemanticRecord,
    StoredPassage,
    SyncReport,
)


def test_errors_inherit_in_parallel() -> None:
    assert MemoryPersistenceError.__mro__[1] is MemoryError
    assert RedactionError.__mro__[1] is MemoryError
    assert LedgerIntegrityError.__mro__[1] is MemoryError


def test_models_are_frozen() -> None:
    evidence = EvidenceRef(kind="note", ref_id="chunk-1", source_path="a.md", excerpt="hola")
    record = SemanticRecord(
        fact_id="f1",
        namespace="vault",
        category=SemanticCategory.FACT,
        text="un hecho",
        evidence=(evidence,),
        created_at="2026-12-07T00:00:00+00:00",
    )
    event = OperationalEvent(
        namespace="session",
        event_type=OperationalEventType.TOOL_FAILED,
        text="falló",
        created_at="2026-12-07T00:00:00+00:00",
        prev_hash="0" * 64,
        entry_hash="ab",
    )
    passage = StoredPassage(
        passage_id="p1",
        namespace="vault",
        scope="personal",
        source_path="a.md",
        concept_id="a",
        chunk_id="a#@abc",
        text="texto",
        created_at="2026-12-07T00:00:00+00:00",
    )
    query = MemoryQuery(text="gato")
    result = MemoryQueryResult(report=PruningReport())
    models = (evidence, record, event, passage, query, result, SyncReport(), PruningReport())
    for model in models:
        assert model.model_config["frozen"] is True
        field_name = next(iter(type(model).model_fields))
        with pytest.raises(ValidationError):
            setattr(model, field_name, "mutado")
    assert query.scopes is None
    assert query.namespace == "vault"
    assert record.scope == "personal"
    assert set(SemanticCategory) == {
        SemanticCategory.FACT,
        SemanticCategory.USER_PREFERENCE,
        SemanticCategory.BUSINESS_CONSTRAINT,
        SemanticCategory.POLICY_CONSTRAINT,
        SemanticCategory.DECISION,
    }
    assert OperationalEventType.TOOL_TIMEOUT.value == "TOOL_TIMEOUT"


def test_memgraphrag_core_has_no_chroma_stack() -> None:
    forbidden = ["chromadb", "sentence_transformers"]
    if importlib.util.find_spec("faster_whisper") is None:
        forbidden.append("onnxruntime")
    for name in forbidden:
        assert importlib.util.find_spec(name) is None
    vault_memory = GlobalMemoryState(tau=1)
    session_memory = GlobalMemoryState(tau=1)
    vault_memory.add_passage(Passage(id="p", text="solo en el vault"))
    assert vault_memory.tau == 1
    assert session_memory.tau == 1
    assert "p" not in session_memory.passages
