"""Esquema del alta: normalización, árbol y nota semilla. Sin modelo."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from obsidian_okf_assistant.agent.errors import ApprovalError
from obsidian_okf_assistant.agent.onboarding import (
    SCHEMA_PATH,
    OnboardingPhase,
    OnboardingStatus,
    coerce_stored_onboarding,
    compile_onboarding_bundle,
    normalize_schema_draft,
    normalize_slug,
    onboarding_opening,
    parse_schema_json,
    publish_schema_commit,
    render_schema_tree,
    schema_diff,
)
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.memory.models import MemoryQuery
from obsidian_okf_assistant.vault.models import WriteRequest
from obsidian_okf_assistant.vault.parse import parse_text
from obsidian_okf_assistant.vault.repository import VaultRepository
from obsidian_okf_assistant.vault.validate import ValidationEngine


def test_slugs_drop_accents_case_and_symbols() -> None:
    assert normalize_slug("Servidores Linux") == "servidores-linux"
    assert normalize_slug("Ñandú_Ñoño") == "nandu-nono"
    assert normalize_slug("  ---  ") == ""
    assert normalize_slug("Infra/estructura!") == "infra-estructura"


def test_draft_dedupes_drops_orphans_and_respects_caps() -> None:
    areas = [
        {"label": "Trabajo", "tags": ["Tareas", "tareas", "#Bugs", "uno", "dos", "tres", "cuatro", "cinco", "seis", "siete"]},
        {"id": "trabajo", "label": "Otra"},
        {"label": "Casa", "tags": ["ideas"]},
    ]
    areas.extend({"label": f"Extra {index}"} for index in range(8))
    relations = [
        {"source": "tareas", "target": "tareas"},
        {"source": "tareas", "target": "ausente"},
        {"source": "ideas", "target": "casa"},
    ]
    for tag in ("bugs", "uno", "dos", "tres", "cuatro", "cinco", "seis", "ideas", "trabajo", "casa"):
        relations.append({"source": "tareas", "target": tag})
    relations.append({"source": "bugs", "target": "uno"})
    relations.append({"source": "bugs", "target": "dos"})
    relations.append({"source": "bugs", "target": "tres"})
    draft = normalize_schema_draft(areas, relations)
    assert [area.id for area in draft.areas][:2] == ["trabajo", "casa"]
    assert len(draft.areas) == 8
    assert draft.areas[0].tags[:2] == ("tareas", "bugs")
    assert len(draft.areas[0].tags) == 8
    assert ("tareas", "bugs") in {(item.source, item.target) for item in draft.relations}
    assert ("ideas", "casa") in {(item.source, item.target) for item in draft.relations}
    assert all(item.source != item.target for item in draft.relations)
    assert len(draft.relations) == 12


def test_tree_is_plain_language_and_the_note_indexes(tmp_path: Path) -> None:
    draft = normalize_schema_draft(
        [{"label": "Trabajo", "tags": ["tareas", "bugs"]}],
        [{"source": "tareas", "target": "bugs", "note": "el estado"}],
    )
    tree = render_schema_tree(draft)
    assert "📂 Trabajo" in tree
    assert "#tareas" in tree
    assert "#bugs" in tree
    assert "↔" in tree
    assert "listo" in tree
    lowered = tree.casefold()
    assert "vault" not in lowered
    assert "frontmatter" not in lowered
    assert "slug" not in lowered
    bundle = compile_onboarding_bundle(draft)
    assert bundle.assistant_yaml_updates == {"proactivity_level": "reactive", "tone": "directo"}
    note = parse_text(SCHEMA_PATH, bundle.schema_markdown)
    assert ValidationEngine().validate(note).valid is True
    assert note.type == "index"
    vault = tmp_path / "vault"
    assistant = tmp_path / ".assistant"
    vault.mkdir()
    repository = VaultRepository(vault, assistant)
    memory = MemoryEngine.open(assistant / "memory.sqlite3", repository)
    try:
        repository.write_note_atomic(
            WriteRequest(
                source_path=SCHEMA_PATH,
                content=bundle.schema_markdown,
                expected_sha256=None,
            )
        )
        report = memory.sync_vault()
        assert report.added == 1
        found = memory.query(MemoryQuery(text="tareas", scopes=("personal",)))
        blob = " ".join(item.text for item in found.facts)
        assert "TAGGED_WITH" in blob
        assert "HAS_TYPE" in blob
    finally:
        memory.close()


def test_helpers_cover_empty_invalid_and_existing_files(tmp_path: Path) -> None:
    empty = render_schema_tree(normalize_schema_draft([], []))
    assert "Todavía no hay áreas" in empty
    bare = normalize_schema_draft(
        ["Trabajo", "", "---", 12, {"label": ""}, {"label": "Temas", "tags": [1, "#ok"]}],
        ["no", {"source": "trabajo", "target": "ok"}],
    )
    assert bare.areas[0].id == "trabajo"
    assert "ok" in bare.areas[1].tags
    assert bare.relations[0].target == "ok"
    again = normalize_schema_draft(
        [{"label": "Trabajo", "tags": ["ok"]}],
        [
            {"source": "ok", "target": "trabajo"},
            {"source": "ok", "target": "trabajo"},
        ],
    )
    assert len(again.relations) == 1
    assert "sin temas" in render_schema_tree(normalize_schema_draft([{"label": "Sola"}], []))
    fenced = '```json\n{"action": "propose", "areas": [], "relations": []}\n```'
    assert parse_schema_json(fenced, reviewing=False) is not None
    assert parse_schema_json("[1]", reviewing=False) is None
    assert parse_schema_json('{"action": "confirm"}', reviewing=False) is None
    assert parse_schema_json("no", reviewing=True) is None
    waiting = onboarding_opening(
        coerce_stored_onboarding('{"status": "AWAITING_CONFIRMATION", "phase": "reviewing"}')
    )
    assert "tarjeta" in waiting.casefold()
    tree = onboarding_opening(
        coerce_stored_onboarding(
            '{"status": "INTERVIEW_IN_PROGRESS", "phase": "reviewing", '
            '"draft": {"areas": [{"id": "casa", "label": "Casa", "tags": []}], "relations": []}}'
        )
    )
    assert "📂 Casa" in tree
    assert coerce_stored_onboarding("no-json").status is OnboardingStatus.INFRA_READY
    assert coerce_stored_onboarding("[]").phase is OnboardingPhase.CAPTURING
    assert coerce_stored_onboarding('{"status": 1}').status is OnboardingStatus.INFRA_READY
    assert coerce_stored_onboarding('{"status": "NOPE"}').status is OnboardingStatus.INFRA_READY
    vault = tmp_path / "vault"
    assistant = tmp_path / ".assistant"
    vault.mkdir()
    repository = VaultRepository(vault, assistant)
    bundle = compile_onboarding_bundle(normalize_schema_draft([{"label": "Casa", "tags": ["ideas"]}], []))
    assert schema_diff(repository, bundle.schema_markdown)[1] is None
    publish_schema_commit(
        repository,
        {
            "schema_markdown": bundle.schema_markdown,
            "assistant_yaml_updates": {"tone": "directo", "extra": 1},
            "expected_sha256": None,
        },
    )
    diff, expected = schema_diff(repository, bundle.schema_markdown + "\n")
    assert expected is not None
    assert SCHEMA_PATH in diff
    publish_schema_commit(
        repository,
        {
            "schema_markdown": bundle.schema_markdown,
            "assistant_yaml_updates": {"language": "es"},
            "expected_sha256": expected,
        },
    )
    text = (assistant / "assistant.yaml").read_text(encoding="utf-8")
    assert "language: es" in text
    assert "tone: directo" in text
    with pytest.raises(ApprovalError):
        publish_schema_commit(repository, {"schema_markdown": ""})
    with pytest.raises(ApprovalError):
        publish_schema_commit(repository, {"schema_markdown": bundle.schema_markdown})


def test_a_legacy_six_block_row_does_not_crash(tmp_path: Path) -> None:
    path = tmp_path / "runtime.sqlite3"
    store = SQLiteRuntimeStore(path)
    try:
        store.close()
    finally:
        pass
    legacy = {
        "status": "INTERVIEW_IN_PROGRESS",
        "current_block": "domains",
        "draft": {"domains": [{"slug": "trabajo", "title": "Trabajo"}]},
        "completed_blocks": [],
        "reask_count": {"domains": 1},
    }
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            """
            INSERT INTO onboarding_state (singleton, status, state_json, updated_at)
            VALUES (1, ?, ?, ?)
            """,
            ("INTERVIEW_IN_PROGRESS", json.dumps(legacy), "2026-01-01T00:00:00+00:00"),
        )
        conn.commit()
    finally:
        conn.close()
    store = SQLiteRuntimeStore(path)
    try:
        state = store.get_onboarding_state()
        assert state.status.value == "INFRA_READY"
        assert state.phase.value == "capturing"
        assert state.draft.areas == ()
    finally:
        store.close()
    completed = dict(legacy)
    completed["status"] = "COMPLETED"
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "UPDATE onboarding_state SET state_json = ?, status = ?",
            (json.dumps(completed), "COMPLETED"),
        )
        conn.commit()
    finally:
        conn.close()
    store = SQLiteRuntimeStore(path)
    try:
        assert store.get_onboarding_state().status.value == "COMPLETED"
    finally:
        store.close()
