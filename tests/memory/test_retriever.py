"""M2-T4: scopes, TTL, Top-K, BM25 y eventos operativos."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.memory.models import (
    EvidenceRef,
    MemoryQuery,
    OperationalEventType,
    SemanticCategory,
    SemanticRecord,
)
from obsidian_okf_assistant.vault.repository import VaultRepository

_WHEN = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


def _engine(tmp_path: Path) -> tuple[MemoryEngine, Path]:
    vault = tmp_path / "vault"
    assistant = tmp_path / ".assistant"
    vault.mkdir()
    (vault / "personal.md").write_text(
        "---\ntype: note\nscope: personal\n---\n\nEl gato personal cocina. Detalle zxqdetalle77.\n",
        encoding="utf-8",
    )
    (vault / "work.md").write_text(
        "---\ntype: note\nscope: work\n---\n\nEl gato laboral planilla.\n",
        encoding="utf-8",
    )
    engine = MemoryEngine.open(assistant / "memory.sqlite3", VaultRepository(vault, assistant))
    engine.sync_vault()
    return engine, vault


def test_scope_filter_drops_other_scopes(tmp_path: Path) -> None:
    engine, _vault = _engine(tmp_path)
    result = engine.query(MemoryQuery(text="gato", scopes=("personal",), top_k_passages=5))
    blob = " ".join(item.text for item in result.passages)
    assert "cocina" in blob
    assert "planilla" not in blob
    assert all(item.scope == "personal" for item in result.passages)
    assert all(item.scope == "personal" for item in result.facts)
    engine.close()


def test_ttl_and_topk_are_reported(tmp_path: Path) -> None:
    engine, _vault = _engine(tmp_path)
    created = (_WHEN - timedelta(hours=2)).isoformat()
    evidence = EvidenceRef(kind="passage", ref_id="extra", source_path="session.md")
    for index in range(3):
        engine.record_semantic(
            SemanticRecord(
                fact_id=f"s{index}",
                namespace="session",
                scope="personal",
                category=SemanticCategory.USER_PREFERENCE,
                text=f"meta preferencia {index}",
                evidence=(evidence,),
                source_path="session.md",
                created_at=created,
                relation="STATED",
                head_entity="usuario",
                tail_entity=f"pref-{index}",
                ttl_seconds=None,
            )
        )
    engine.record_semantic(
        SemanticRecord(
            fact_id="vencido",
            namespace="session",
            scope="personal",
            category=SemanticCategory.DECISION,
            text="meta decision vieja",
            evidence=(evidence,),
            source_path="session.md",
            created_at=created,
            relation="STATED",
            head_entity="usuario",
            tail_entity="vieja",
            ttl_seconds=60,
        )
    )
    result = engine.query(
        MemoryQuery(
            text="meta",
            include_vault=False,
            scopes=("personal",),
            top_k_facts=1,
            top_k_passages=1,
            as_of=_WHEN,
        )
    )
    assert result.report.omitted_by_ttl >= 1
    assert result.report.omitted_by_topk_facts >= 2
    assert "vencido" not in {item.fact_id for item in result.facts}
    assert len(result.facts) == 1
    engine.close()


def test_bm25_recalls_a_literal_missing_from_facts(tmp_path: Path) -> None:
    engine, _vault = _engine(tmp_path)
    result = engine.query(MemoryQuery(text="¿zxqdetalle77?", scopes=("personal",), top_k_passages=5))
    assert result.report.used_bm25_fallback is True
    assert any("zxqdetalle77" in item.text for item in result.passages)
    engine.close()


def test_operational_events_stay_out_of_facts(tmp_path: Path) -> None:
    engine, _vault = _engine(tmp_path)
    before = {item.fact_id for item in engine.store.list_facts("vault")}
    engine.record_tool_event(
        namespace="vault",
        event_type=OperationalEventType.TOOL_REJECTED,
        text="no toques esa nota",
        created_at=_WHEN,
        ttl_seconds=3600,
    )
    engine.record_tool_event(
        namespace="vault",
        event_type=OperationalEventType.TOOL_FAILED,
        text="la herramienta falló",
        created_at=_WHEN,
        ttl_seconds=3600,
    )
    engine.record_tool_event(
        namespace="vault",
        event_type=OperationalEventType.TOOL_SUCCEEDED,
        text="esto no es una restricción",
        created_at=_WHEN,
    )
    assert {item.fact_id for item in engine.store.list_facts("vault")} == before
    result = engine.query(MemoryQuery(text="nota", scopes=None, as_of=_WHEN))
    kinds = {item.event_type for item in result.active_operational_constraints}
    assert OperationalEventType.TOOL_REJECTED in kinds
    assert OperationalEventType.TOOL_FAILED in kinds
    assert OperationalEventType.TOOL_SUCCEEDED not in kinds
    assert all(item.category is not None for item in result.facts)
    joined = " ".join(item.text for item in result.facts)
    assert "no toques esa nota" not in joined
    engine.close()
