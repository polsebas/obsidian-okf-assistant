"""Ruteo de notas. El modelo es un guion y no hay red."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from obsidian_okf_assistant.agent.runtime import AssistantRuntime
from obsidian_okf_assistant.agent.skills_loader import SkillsLoader
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.vault.audit import audit_unlinked
from obsidian_okf_assistant.vault.repository import VaultRepository
from obsidian_okf_assistant.vault.validate import ValidationEngine
from tests.channels.cli.scripted import ScriptedModel

NOW = datetime(2026, 12, 18, 15, 0, tzinfo=UTC)
SKILLS = Path(__file__).resolve().parents[2] / "skills"
SCHEMA = (
    "---\ntype: index\ntags:\n- desarrollo\n---\n\n"
    "## Trabajo\n\n#desarrollo\n\n[[Trabajo/_index]]\n"
)


def test_high_confidence_lands_in_the_area_and_is_linked(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path, _json(action="create", title="Informe semanal", tags=["desarrollo"]))
    try:
        text = runtime.capture_note("El informe semanal del equipo.")
        path = tmp_path / "vault" / "Trabajo" / "Notas" / "informe-semanal.md"
        assert path.is_file()
        assert "created Trabajo/Notas/informe-semanal.md" in text
        assert ValidationEngine().validate_file(tmp_path / "vault", Path("Trabajo/Notas/informe-semanal.md")).valid
        index = (tmp_path / "vault" / "Trabajo" / "_index.md").read_text(encoding="utf-8")
        assert "[[Trabajo/Notas/informe-semanal|Informe semanal]]" in index
        assert audit_unlinked(tmp_path / "vault") == ()
    finally:
        _close(runtime)


def test_unknown_tag_is_kept_and_reported(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path, _json(tags=["desarrollo", "Foo Bar"]))
    try:
        text = runtime.capture_note("una nota con un tema nuevo")
        note = (tmp_path / "vault" / "Trabajo" / "Notas" / "nota.md").read_text(encoding="utf-8")
        assert "foo-bar" in note
        assert "new_tags: foo-bar" in text
        assert "Agregué el tag nuevo `#foo-bar`" in text
        assert "_meta/schema.md" in text
    finally:
        _close(runtime)


def test_low_confidence_and_broken_json_stay_in_inbox(tmp_path: Path) -> None:
    low = _runtime(tmp_path, _json(confidence="low", title="Duda", body="texto dudoso"))
    try:
        low.capture_note("texto dudoso")
        inbox = tmp_path / "vault" / "Inbox" / "duda.md"
        assert inbox.is_file()
        assert "texto dudoso" in inbox.read_text(encoding="utf-8")
    finally:
        _close(low)
    other = tmp_path / "otro"
    broken = _runtime(other, lambda _prompt: "esto no es json")
    try:
        broken.capture_note("cuerpo que no se puede clasificar")
        saved = next((other / "vault" / "Inbox").glob("*.md"))
        assert "cuerpo que no se puede clasificar" in saved.read_text(encoding="utf-8")
    finally:
        _close(broken)


def test_invented_links_are_dropped(tmp_path: Path) -> None:
    runtime = _runtime(
        tmp_path,
        _json(
            action="append",
            target_concept_id="no/existe",
            related_concepts=["tampoco/existe"],
            body="texto [[inventado]] limpio",
            title="Limpia",
        ),
    )
    try:
        runtime.capture_note("texto limpio")
        note = (tmp_path / "vault" / "Trabajo" / "Notas" / "limpia.md").read_text(encoding="utf-8")
        assert "[[" not in note
        assert "inventado" not in note
        assert "texto" in note and "limpio" in note
    finally:
        _close(runtime)


def test_append_prepares_a_card_and_waits(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path, _json(title="Base", body="zxqanexo77 estable"))
    try:
        runtime.capture_note("zxqanexo77 estable")
        runtime.memory.sync_vault()
        target = tmp_path / "vault" / "Trabajo" / "Notas" / "base.md"
        before = target.read_text(encoding="utf-8")
        runtime.orchestrator.classify_fn = _json(
            action="append",
            target_concept_id="Trabajo/Notas/base",
            title="Seguimiento",
            body="novedad del día",
        )
        prepared = runtime.capture_note("zxqanexo77 hay una novedad")
        assert prepared.startswith("PREPARED ")
        assert target.read_text(encoding="utf-8") == before
        command_id = prepared.split()[1]
        runtime.approve_card(command_id, "tester")
        updated = target.read_text(encoding="utf-8")
        assert "type: note" in updated.split("---", 2)[1]
        assert "## 2026-12-18 — Seguimiento" in updated
        assert "novedad del día" in updated
    finally:
        _close(runtime)


def test_strict_create_waits_for_a_card(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path, _json(title="Estricta"), inbox_mode="approval_gated")
    try:
        prepared = runtime.capture_note("recién cuando aprueben")
        assert prepared.startswith("PREPARED ")
        assert not (tmp_path / "vault" / "Trabajo" / "Notas" / "estricta.md").exists()
        runtime.approve_card(prepared.split()[1], "tester")
        assert (tmp_path / "vault" / "Trabajo" / "Notas" / "estricta.md").is_file()
    finally:
        _close(runtime)


def test_organize_moves_merges_and_keeps_one(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path, _organize_script())
    try:
        folder = tmp_path / "vault" / "Trabajo" / "Notas"
        folder.mkdir(parents=True)
        (folder / "base.md").write_text(
            "---\ntype: note\ntitle: Base\nscope: trabajo\n---\n\n# Base\n\nzxqfusion77 tema estable\n",
            encoding="utf-8",
        )
        runtime.memory.sync_vault()
        inbox = tmp_path / "vault" / "Inbox"
        inbox.mkdir(exist_ok=True)
        (inbox / "mover.md").write_text("---\ntype: note\n---\n\nMOVER-ESTA al área\n", encoding="utf-8")
        (inbox / "fusion.md").write_text(
            "---\ntype: note\n---\n\nzxqfusion77 hay que anexar\n",
            encoding="utf-8",
        )
        (inbox / "duda.md").write_text("---\ntype: note\n---\n\nDUDOSA dejarla\n", encoding="utf-8")
        (inbox / "conflicto.md").write_text("---\ntype: note\n---\n\nMOVER-ESTA conflicto\n", encoding="utf-8")
        (inbox / "rechazo.md").write_text("---\ntype: note\n---\n\nMOVER-ESTA rechazo\n", encoding="utf-8")
        report = runtime.plan_inbox_organization(limit=10)
        by_source = {item.source_path: item for item in report.items}
        assert by_source["Inbox/duda.md"].disposition == "keep_in_inbox"
        assert by_source["Inbox/duda.md"].command_id is None
        move_id = by_source["Inbox/mover.md"].command_id
        merge_id = by_source["Inbox/fusion.md"].command_id
        assert move_id is not None
        assert merge_id is not None
        assert by_source["Inbox/mover.md"].disposition == "move"
        assert by_source["Inbox/fusion.md"].disposition == "merge"
        runtime.approve_card(move_id, "tester")
        assert not (inbox / "mover.md").exists()
        moved = tmp_path / "vault" / "Trabajo" / "Notas"
        assert any(path.is_file() for path in moved.glob("mover*.md"))
        trash = list((tmp_path / "vault" / ".trash").rglob("mover.md"))
        backup = list((tmp_path / ".assistant" / "backups").rglob("mover.md"))
        assert trash and backup
        index = (tmp_path / "vault" / "Trabajo" / "_index.md").read_text(encoding="utf-8")
        assert "Trabajo/Notas/" in index
        runtime.approve_card(merge_id, "tester")
        assert not (inbox / "fusion.md").exists()
        base = (moved / "base.md").read_text(encoding="utf-8")
        assert "zxqfusion77 hay que anexar" in base or "hay que anexar" in base
        conflict = inbox / "conflicto.md"
        conflict.write_text(conflict.read_text(encoding="utf-8") + "\ncambió\n", encoding="utf-8")
        conflict_id = by_source["Inbox/conflicto.md"].command_id
        assert conflict_id is not None
        rejected = runtime.approve_card(conflict_id, "tester")
        assert rejected.status.value == "REJECTED_NO_EFFECT"
        assert conflict.is_file()
        reject_id = by_source["Inbox/rechazo.md"].command_id
        assert reject_id is not None
        runtime.reject_card(reject_id, "tester", "no")
        assert (inbox / "rechazo.md").is_file()
    finally:
        _close(runtime)


def _organize_script():
    def classify(prompt: str) -> str:
        if "MOVER-ESTA" in prompt:
            return _json(action="create", title="Mover", confidence="high")(prompt)
        if "zxqfusion77" in prompt and "anexar" in prompt:
            return _json(
                action="append",
                target_concept_id="Trabajo/Notas/base",
                title="Anexo",
                body="hay que anexar",
                confidence="high",
            )(prompt)
        return _json(confidence="low", title="Duda", body="dejar")(prompt)

    return classify


def _json(
    *,
    action: str = "create",
    title: str = "Nota",
    tags: list[str] | None = None,
    confidence: str = "high",
    body: str = "cuerpo",
    target_concept_id: str | None = None,
    related_concepts: list[str] | None = None,
    note_type: str = "note",
):
    payload = {
        "action": action,
        "target_concept_id": target_concept_id,
        "area_id": "trabajo",
        "note_type": note_type,
        "title": title,
        "tags": tags or ["desarrollo"],
        "related_concepts": related_concepts or [],
        "confidence": confidence,
        "body": body,
    }

    def classify(_prompt: str) -> str:
        return json.dumps(payload)

    return classify


def _runtime(tmp_path: Path, classify, *, inbox_mode: str | None = None) -> AssistantRuntime:
    vault = tmp_path / "vault"
    vault.mkdir(parents=True)
    meta = vault / "_meta"
    meta.mkdir()
    (meta / "schema.md").write_text(SCHEMA, encoding="utf-8")
    assistant = tmp_path / ".assistant"
    repository = VaultRepository(vault, assistant)
    runtime = AssistantRuntime(
        vault=repository,
        memory=MemoryEngine.open(assistant / "memory.sqlite3", repository),
        store=SQLiteRuntimeStore(assistant / "runtime.sqlite3"),
        skills=SkillsLoader(SKILLS),
        model=ScriptedModel(script=[]),
        clock_fn=lambda: NOW,
        timezone_name="UTC",
        inbox_mode=inbox_mode,
    )
    runtime.orchestrator.classify_fn = classify
    return runtime


def _close(runtime: AssistantRuntime) -> None:
    runtime.memory.close()
    runtime.store.close()
