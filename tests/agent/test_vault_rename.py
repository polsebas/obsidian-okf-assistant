"""Renombre de área, nota y tag. Sin red."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from obsidian_okf_assistant.agent.errors import PolicyDeniedError, UncertainMutationError
from obsidian_okf_assistant.agent.models import MutationStatus
from obsidian_okf_assistant.agent.runtime import AssistantRuntime
from obsidian_okf_assistant.agent.skills_loader import SkillsLoader
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.agent.tools import finish_turn_task, start_turn_task
from obsidian_okf_assistant.agent.vault_rename import (
    build_rename_plan,
    execute_rename_plan,
    paths_in_rename_payload,
)
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.memory.models import StoredPassage
from obsidian_okf_assistant.vault.audit import audit_unlinked
from obsidian_okf_assistant.vault.errors import VaultConflictError
from obsidian_okf_assistant.vault.repository import VaultRepository
from tests.channels.cli.scripted import ScriptedModel

NOW = datetime(2026, 12, 18, 15, 0, tzinfo=UTC)
SKILLS = Path(__file__).resolve().parents[2] / "skills"


def test_area_rename_rewrites_links_scope_tasks_and_memory(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    vault = tmp_path / "vault"
    try:
        _write_area(vault)
        runtime.memory.store.upsert_passage(
            StoredPassage(
                passage_id="sesion-hip",
                namespace="session",
                scope="hip",
                source_path="chat.md",
                concept_id="chat",
                chunk_id="chat#nota@abcd1234",
                text="pendiente hip",
                created_at="2026-12-18T12:00:00+00:00",
            )
        )
        runtime.store.upsert_pending_reminder(
            actor="user",
            target_chat_id="42",
            target_channel="telegram",
            scope="hip",
            message="avisar hip",
            target_date="2026-12-20",
            created_at=NOW,
            expires_at=NOW + timedelta(minutes=30),
        )
        command = _propose(runtime, "hip", "AGIP")
        runtime.approve_card(command, "tester")
        assert not (vault / "HIP").exists()
        moved = (vault / "AGIP" / "Referencias" / "a.md").read_text(encoding="utf-8")
        assert "scope: agip" in moved
        assert "hipótesis" in moved
        assert "chip" in moved
        assert "El equipo hip " in moved
        outside = (vault / "Otra" / "fuera.md").read_text(encoding="utf-8")
        assert "[[AGIP/Referencias/a|alias]]" in outside
        assert "[[AGIP/Referencias/a#sec]]" in outside
        assert "[ref](../AGIP/Referencias/a.md)" in outside
        assert "```\n[[HIP/Referencias/a]]\n```" in outside
        assert "hipótesis" in outside
        index = (vault / "AGIP" / "_index.md").read_text(encoding="utf-8")
        assert "texto manual" in index
        assert "[[AGIP/Referencias/a|Parche]]" in index
        assert "scope: agip" in index
        schema = (vault / "_meta" / "schema.md").read_text(encoding="utf-8")
        assert "## AGIP" in schema
        assert "#agip" in schema
        tasks = (vault / "_meta" / "tareas.md").read_text(encoding="utf-8")
        assert "## agip" in tasks
        assert "[agip]" in tasks
        assert "Llamar a agip" in tasks
        assert "hipótesis" in tasks
        reminders = (vault / "_meta" / "recordatorios.md").read_text(encoding="utf-8")
        assert "avisar a agip" in reminders
        assert "chip" in reminders
        assert audit_unlinked(vault) == ()
        scopes = [item.scope for item in runtime.memory.store.list_passages("session")]
        assert scopes == ["agip"]
        pending = runtime.store.get_active_pending_reminder("user", "42", NOW)
        assert pending is not None
        assert pending["scope"] == "agip"
    finally:
        _close(runtime)


def test_area_with_a_foreign_file_is_not_removed(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    vault = tmp_path / "vault"
    try:
        _write_area(vault)
        pdf = vault / "HIP" / "doc.pdf"
        pdf.write_bytes(b"%PDF")
        runtime.approve_card(_propose(runtime, "hip", "AGIP"), "tester")
        assert pdf.is_file()
        assert pdf.read_bytes() == b"%PDF"
        assert (vault / "HIP").is_dir()
        assert not (vault / "HIP" / "Referencias" / "a.md").exists()
    finally:
        _close(runtime)


def test_note_rename_rewrites_incoming_links_and_the_index(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    vault = tmp_path / "vault"
    try:
        _write_note(vault)
        runtime.approve_card(
            _propose(runtime, "AGIP/Notas/west-fear.md", "AGIP/Notas/websphere.md", kind="note"),
            "tester",
        )
        assert not (vault / "AGIP" / "Notas" / "west-fear.md").exists()
        note = (vault / "AGIP" / "Notas" / "websphere.md").read_text(encoding="utf-8")
        assert "title: websphere" in note
        linker = (vault / "Otra" / "fuera.md").read_text(encoding="utf-8")
        assert "[[AGIP/Notas/websphere]]" in linker
        assert "[[AGIP/Notas/websphere#sec]]" in linker
        index = (vault / "AGIP" / "_index.md").read_text(encoding="utf-8")
        assert "AGIP/Notas/websphere" in index
        tasks = (vault / "_meta" / "tareas.md").read_text(encoding="utf-8")
        assert "websphere" in tasks
        assert "west-fear" not in tasks
    finally:
        _close(runtime)


def test_tag_rename_updates_schema_notes_and_tasks(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    vault = tmp_path / "vault"
    try:
        _write_tag(vault)
        runtime.approve_card(_propose(runtime, "west-fear", "websphere", kind="tag"), "tester")
        note = (vault / "AGIP" / "Notas" / "tema.md").read_text(encoding="utf-8")
        assert "websphere" in note
        assert "west-fear" not in note.split("---", 2)[1]
        schema = (vault / "_meta" / "schema.md").read_text(encoding="utf-8")
        assert "websphere" in schema
        assert "west-fear" not in schema
        tasks = (vault / "_meta" / "tareas.md").read_text(encoding="utf-8")
        assert "websphere" in tasks
        assert "hipótesis" in tasks
    finally:
        _close(runtime)


def test_collision_reserved_and_ambiguous_stem_do_not_open_a_card(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    vault = tmp_path / "vault"
    try:
        _write_area(vault)
        (vault / "AGIP").mkdir()
        with pytest.raises(PolicyDeniedError, match="ya existe"):
            _propose(runtime, "hip", "AGIP")
        with pytest.raises(PolicyDeniedError, match="reservado"):
            _propose(runtime, "hip", "_meta/no")
        (vault / "Uno").mkdir()
        (vault / "Dos").mkdir()
        (vault / "Uno" / "nota.md").write_text("---\ntype: note\n---\n\nuno\n", encoding="utf-8")
        (vault / "Dos" / "nota.md").write_text("---\ntype: note\n---\n\ndos\n", encoding="utf-8")
        with pytest.raises(PolicyDeniedError, match="más de una nota"):
            _propose(runtime, "nota", "otra", kind="note")
        assert runtime.list_pending_cards() == ()
    finally:
        _close(runtime)


def test_optimistic_conflict_touches_nothing(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    vault = tmp_path / "vault"
    try:
        _write_area(vault)
        command = _propose(runtime, "hip", "AGIP")
        target = vault / "HIP" / "Referencias" / "a.md"
        original = target.read_text(encoding="utf-8")
        target.write_text(original + "\ncambió\n", encoding="utf-8")
        record = runtime.approve_card(command, "tester")
        assert record.status is MutationStatus.REJECTED_NO_EFFECT
        assert target.read_text(encoding="utf-8") == original + "\ncambió\n"
        assert not (vault / "AGIP").exists()
    finally:
        _close(runtime)


def test_disk_failure_restores_the_first_file(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    vault = tmp_path / "vault"
    try:
        _write_area(vault)
        original = (vault / "HIP" / "Referencias" / "a.md").read_bytes()
        command = _propose(runtime, "hip", "AGIP")

        class Fault:
            def __init__(self) -> None:
                self.writes = 0

            def on_write(self, relative: str) -> None:
                self.writes += 1
                if self.writes == 2:
                    raise OSError("disco lleno")

            def on_restore(self, relative: str) -> None:
                return None

        runtime.approvals.rename_fault = Fault()
        record = runtime.approve_card(command, "tester")
        assert record.status is MutationStatus.REJECTED_NO_EFFECT
        assert (vault / "HIP" / "Referencias" / "a.md").read_bytes() == original
        assert not (vault / "AGIP" / "Referencias" / "a.md").exists()
        assert not (vault / "AGIP" / "_index.md").exists()
    finally:
        _close(runtime)


def test_two_rename_cards_on_the_same_task_both_apply(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    vault = tmp_path / "vault"
    try:
        _write(
            vault / "_meta" / "schema.md",
            "---\ntype: index\n---\n\n## Alfa\n\n#alfa\n\n[[Alfa/_index]]\n\n## Beta\n\n#beta\n\n[[Beta/_index]]\n",
        )
        for folder, slug in (("Alfa", "alfa"), ("Beta", "beta")):
            _write(
                vault / folder / "_index.md",
                f"---\ntype: index\ntitle: {folder}\nscope: {slug}\n---\n\nmanual\n",
            )
        first = _propose(runtime, "Alfa", "Uno")
        second = _propose(runtime, "Beta", "Dos")
        runtime.approve_card(first, "tester")
        runtime.approve_card(second, "tester")
        assert (vault / "Uno" / "_index.md").is_file()
        assert (vault / "Dos" / "_index.md").is_file()
        assert not (vault / "Alfa").exists()
        assert not (vault / "Beta").exists()
        schema = (vault / "_meta" / "schema.md").read_text(encoding="utf-8")
        assert "## Uno" in schema
        assert "## Dos" in schema
        assert runtime.store.get_mutation(first).status is MutationStatus.SUCCEEDED
        assert runtime.store.get_mutation(second).status is MutationStatus.SUCCEEDED
    finally:
        _close(runtime)


def test_failed_rollback_leaves_the_mutation_uncertain(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    vault = tmp_path / "vault"
    try:
        _write_area(vault)
        command = _propose(runtime, "hip", "AGIP")

        class Fault:
            def on_write(self, relative: str) -> None:
                if relative.endswith("a.md") and relative.startswith("AGIP"):
                    raise OSError("disco lleno")

            def on_restore(self, relative: str) -> None:
                raise OSError("no pude restaurar")

        runtime.approvals.rename_fault = Fault()
        with pytest.raises(UncertainMutationError):
            runtime.approve_card(command, "tester")
        record = runtime.store.get_mutation(command)
        assert record.status is MutationStatus.UNCERTAIN
        assert runtime.store.blocking_mutations("HIP/Referencias/a.md")
    finally:
        _close(runtime)


def test_rename_rejects_unsafe_targets_and_keeps_edge_text(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    vault = tmp_path / "vault"
    try:
        _write_area(vault)
        _write(
            vault / "suelta.md",
            "---\ntype: note\ntitle: Otro\n---\n\n# Suelta\n\n[[suelta]]\n",
        )
        _write(
            vault / "HIP" / "suelto.md",
            "---\ntype: note\n---\n\n# Suelto en la raíz\n",
        )
        _write(
            vault / "marca.md",
            "---\ntags: west-fear\n---\n\n# Marca\n",
        )
        _write(vault / "roto.md", "---\n: [\n---\n\ntexto\n")
        _write(vault / "lista.md", "---\n- uno\n---\n\ntexto\n")
        (vault / ".oculto").mkdir()
        _write(vault / ".oculto" / "nota.md", "---\ntype: note\n---\n\noculto\n")
        index = vault / "HIP" / "_index.md"
        index.write_text(
            "---\ntype: index\ntitle: HIP\nscope: hip\n---\n\ntexto manual\n",
            encoding="utf-8",
        )
        outside = vault / "Otra" / "fuera.md"
        outside.write_text(
            outside.read_text(encoding="utf-8")
            + "\n[web](https://ejemplo.test/a.md)\n\n[sale](../../fuera.md)\n\n~~~\n[[HIP/Referencias/a]]\n",
            encoding="utf-8",
        )
        for new_name, message in (
            ("", "vacío"),
            ("../secreto", "seguro"),
            ("/abs", "relativo"),
            ("nota#ancla", "delimitador"),
            ("nota@mio", "delimitador"),
            (".oculto", "oculto"),
            (".assistant/no", "oculto"),
            ("_meta/no", "reservado"),
        ):
            with pytest.raises(PolicyDeniedError, match=message):
                _propose(runtime, "hip", new_name)
        with pytest.raises(PolicyDeniedError, match="kind desconocido"):
            _propose(runtime, "hip", "AGIP", kind="carpeta")
        with pytest.raises(PolicyDeniedError, match="no hay un área"):
            _propose(runtime, "ausente", "Nueva", kind="area")
        with pytest.raises(PolicyDeniedError, match="no hay una nota"):
            _propose(runtime, "ausente", "nueva", kind="note")
        with pytest.raises(PolicyDeniedError, match="no hay un tag"):
            _propose(runtime, "ausente", "nuevo", kind="tag")
        with pytest.raises(PolicyDeniedError, match="no encontré"):
            _propose(runtime, "ausente", "nuevo")
        with pytest.raises(PolicyDeniedError, match="tag nuevo está vacío"):
            _propose(runtime, "hip", "!!!", kind="tag")
        with pytest.raises(PolicyDeniedError, match="no sirve como área"):
            _propose(runtime, "hip", "!!!", kind="area")
        with pytest.raises(PolicyDeniedError, match="ya existe"):
            _propose(runtime, "HIP/Referencias/a.md", "Otra/fuera.md", kind="note")
        assert paths_in_rename_payload("no") == ()
        assert paths_in_rename_payload({}) == ()
        assert paths_in_rename_payload({"plan": "no"}) == ()
        assert paths_in_rename_payload({"plan": {}}) == ()
        assert runtime.list_pending_cards() == ()
        runtime.approve_card(_propose(runtime, "hip", "AGIP"), "tester")
        index_text = (vault / "AGIP" / "_index.md").read_text(encoding="utf-8")
        assert "texto manual" in index_text
        assert "## Raíz" in index_text
        assert "Suelto en la raíz" in index_text
        kept = (vault / "Otra" / "fuera.md").read_text(encoding="utf-8")
        assert "[web](https://ejemplo.test/a.md)" in kept
        assert "[sale](../../fuera.md)" in kept
        assert "~~~\n[[HIP/Referencias/a]]" in kept
        assert (vault / "roto.md").read_text(encoding="utf-8").startswith("---\n: [")
        assert (vault / "lista.md").read_text(encoding="utf-8").startswith("---\n- uno")
    finally:
        _close(runtime)


def test_note_stem_case_and_folder_without_schema(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    vault = tmp_path / "vault"
    try:
        _write(
            vault / "Notas" / "Tema.md",
            "---\ntype: note\ntitle: Tema\ntags:\n- hip\n- agip\n---\n\n# Tema\n",
        )
        _write(
            vault / "Notas" / "_index.md",
            "---\ntype: index\ntitle: Notas\nscope: notas\n---\n\nmanual\n",
        )
        command = _propose(runtime, "Tema", "tema")
        runtime.approve_card(command, "tester")
        names = sorted(path.name for path in (vault / "Notas").iterdir())
        assert "tema.md" in names
        assert "Tema.md" not in names
        body = (vault / "Notas" / "tema.md").read_text(encoding="utf-8")
        assert "title: tema" in body
        assert "agip" in body
        plan = build_rename_plan(vault, "Notas/tema.md", "raiz")
        assert plan.new_name == "Notas/raiz.md"
        _write(vault / "suelta.md", "---\ntype: note\ntitle: Suelta\n---\n\n# Suelta\n")
        root_plan = build_rename_plan(vault, "suelta.md", "otra")
        assert root_plan.new_name == "otra.md"
        _write(vault / "Libre" / "_index.md", "---\ntype: index\ntitle: Libre\nscope: libre\n---\n\n")
        _write(vault / "Libre" / "nota.md", "---\ntype: note\n---\n\n# Nota libre\n")
        area = build_rename_plan(vault, "Libre", "Campo", kind="area")
        assert area.kind.value == "area"
        assert any(item.new_path == "Campo/_index.md" for item in area.file_moves)
        missing = build_rename_plan(vault, "Notas/tema.md", "Notas/final.md")
        (vault / "Notas" / "tema.md").unlink()
        with pytest.raises(VaultConflictError, match="no está"):
            execute_rename_plan(vault, tmp_path / ".assistant", missing, "cmd-ausente")
    finally:
        _close(runtime)


def _propose(runtime: AssistantRuntime, old: str, new: str, kind: str = "auto") -> str:
    runtime.ensure_task("consulta", "consulta")
    token = start_turn_task("consulta")
    try:
        text = runtime.gateway.invoke(
            "propose_rename",
            {"old_name": old, "new_name": new, "kind": kind},
        )
    finally:
        finish_turn_task(token)
    return text.split()[1]


def _write_area(vault: Path) -> None:
    _write(
        vault / "_meta" / "schema.md",
        "---\ntype: index\ntags:\n- hip\n---\n\n# Esquema\n\n## HIP\n\n#hip\n\n[[HIP/_index]]\n",
    )
    _write(
        vault / "HIP" / "_index.md",
        "---\ntype: index\ntitle: HIP\nscope: hip\n---\n\ntexto manual\n\n"
        "<!-- assistant:index:start -->\n- [[HIP/Referencias/a|Parche]]\n"
        "<!-- assistant:index:end -->\n",
    )
    _write(
        vault / "HIP" / "Referencias" / "a.md",
        "---\ntype: reference\nscope: hip\ntags:\n- hip\ntitle: Parche\n---\n\n"
        "# Parche\n\nEl equipo hip revisa la hipótesis y el chip.\n",
    )
    _write(
        vault / "Otra" / "fuera.md",
        "---\ntype: note\nscope: personal\n---\n\n"
        "hipótesis y chip\n\n"
        "[[HIP/Referencias/a|alias]]\n\n"
        "[[HIP/Referencias/a#sec]]\n\n"
        "[ref](../HIP/Referencias/a.md)\n\n"
        "```\n[[HIP/Referencias/a]]\n```\n",
    )
    _write(
        vault / "_meta" / "tareas.md",
        "---\ntype: index\ntitle: Tareas\n---\n\n## hip\n"
        "- [ ] #1 Llamar a hip — nota hip\n\n[[HIP/_index]]\n\n## Historial\n"
        "- [x] #2 Cerrar hip [hip] (2026-12-18 10:00)\n\nhipótesis pendiente\n",
    )
    _write(
        vault / "_meta" / "recordatorios.md",
        "---\ntype: index\ntitle: Recordatorios\n---\n\n## Programados\n"
        "- [ ] R1 2026-12-20 10:00 — avisar a hip [hip]\n\n[[HIP/_index]]\n\n## Historial\n"
        "- [x] R2 2026-12-01 09:00 — chip y hipótesis [personal] (enviado 2026-12-01 09:00)\n",
    )


def _write_note(vault: Path) -> None:
    _write(
        vault / "AGIP" / "_index.md",
        "---\ntype: index\ntitle: AGIP\nscope: agip\n---\n\n"
        "<!-- assistant:index:start -->\n- [[AGIP/Notas/west-fear|West fear]]\n"
        "<!-- assistant:index:end -->\n",
    )
    _write(
        vault / "AGIP" / "Notas" / "west-fear.md",
        "---\ntype: note\nscope: agip\ntitle: west fear\n---\n\n# West\n",
    )
    _write(
        vault / "Otra" / "fuera.md",
        "---\ntype: note\n---\n\n[[AGIP/Notas/west-fear]]\n\n[[west-fear#sec]]\n",
    )
    _write(
        vault / "_meta" / "tareas.md",
        "---\ntype: index\ntitle: Tareas\n---\n\n## personal\n- [ ] #1 Ver west-fear\n",
    )


def _write_tag(vault: Path) -> None:
    _write(
        vault / "_meta" / "schema.md",
        "---\ntype: index\ntags:\n- west-fear\n---\n\n## AGIP\n\n#west-fear\n",
    )
    _write(
        vault / "AGIP" / "Notas" / "tema.md",
        "---\ntype: note\ntags:\n- west-fear\n---\n\n# Tema\n",
    )
    _write(
        vault / "_meta" / "tareas.md",
        "---\ntype: index\ntitle: Tareas\n---\n\n## personal\n"
        "- [ ] #1 Revisar west-fear\n\nhipótesis\n",
    )


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _runtime(tmp_path: Path) -> AssistantRuntime:
    vault = tmp_path / "vault"
    vault.mkdir()
    assistant = tmp_path / ".assistant"
    repository = VaultRepository(vault, assistant)
    return AssistantRuntime(
        vault=repository,
        memory=MemoryEngine.open(assistant / "memory.sqlite3", repository),
        store=SQLiteRuntimeStore(assistant / "runtime.sqlite3"),
        skills=SkillsLoader(SKILLS),
        model=ScriptedModel(script=[]),
        clock_fn=lambda: NOW,
        timezone_name="UTC",
    )


def _close(runtime: AssistantRuntime) -> None:
    runtime.memory.close()
    runtime.store.close()
