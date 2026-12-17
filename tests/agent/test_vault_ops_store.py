"""Notas operativas editables. Sin red y sin SQLite como fuente de verdad."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

from obsidian_okf_assistant.agent.vault_ops_store import (
    REMINDERS_PATH,
    TASKS_PATH,
    ReminderSeed,
    TaskSeed,
    VaultOpsStore,
)
from obsidian_okf_assistant.vault.validate import ValidationEngine

NOW = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
ZONE = "America/Argentina/Buenos_Aires"


def test_crud_round_trip_is_valid_and_keeps_the_whole_history(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    ops = VaultOpsStore(vault, ZONE, clock_fn=lambda: NOW)
    first = ops.add_task(title="Comprar café", scope="personal", notes="molido")
    second = ops.add_task(title="Llamar", scope="trabajo", notes="")
    assert first.number == 1
    assert second.number == 2
    done = ops.complete_task(1, "2026-12-16 12:00")
    assert done is not None
    assert done.status == "done"
    assert [item.status for item in ops.list_tasks()] == ["done", "pending"]
    reminder = ops.add_reminder(message="Hornear", scope="personal", due_local="2026-12-20 09:30")
    assert reminder.number == 1
    cancelled = ops.set_reminder_status(1, "cancelled", None)
    assert cancelled is not None
    assert cancelled.status == "cancelled"
    seeds = [
        TaskSeed(title=f"vieja {index}", scope="personal", status="done", completed_at=NOW.isoformat())
        for index in range(55)
    ]
    fresh = tmp_path / "historial"
    fresh.mkdir()
    history = VaultOpsStore(fresh, "UTC", clock_fn=lambda: NOW)
    history.import_tasks(seeds)
    text = (fresh / TASKS_PATH).read_text(encoding="utf-8")
    assert text.count("- [x] ") == 55
    assert "vieja 54" in text
    engine = ValidationEngine()
    assert engine.validate_file(vault, Path(TASKS_PATH)).valid
    assert engine.validate_file(vault, Path(REMINDERS_PATH)).valid
    names = [path.name for path in (vault / "_meta").iterdir()]
    assert all(not name.endswith(".tmp") for name in names)
    assert not (vault / ".assistant" / "backups").exists()


def test_manual_edits_are_kept_and_numbered(
    tmp_path: Path,
    caplog: logging.LogCaptureFixture,
) -> None:
    vault = tmp_path / "vault"
    meta = vault / "_meta"
    meta.mkdir(parents=True)
    (meta / "tareas.md").write_text(
        "---\ntype: index\ntitle: Tareas\n---\n\n"
        "nota suelta\n\n## personal\n- [ ] Comprar leche\n- [x] #4 Ya estaba\n",
        encoding="utf-8",
    )
    (meta / "recordatorios.md").write_text(
        "---\ntype: index\ntitle: Recordatorios\n---\n\n## Programados\n"
        "- [ ] R3 2026-12-18 10:00 — Hola [personal]\n"
        "- [ ] 32/13/2026 99:99 — roto\n"
        "un comentario\n",
        encoding="utf-8",
    )
    ops = VaultOpsStore(vault, ZONE, clock_fn=lambda: NOW)
    tasks = ops.list_tasks()
    assert [item.title for item in tasks] == ["Ya estaba", "Comprar leche"]
    assert tasks[0].status == "done"
    assert tasks[0].number == 4
    assert tasks[1].number == 5
    with caplog.at_level(logging.WARNING):
        reminders = ops.list_reminders()
    assert "fecha inválida" in caplog.text
    assert len(reminders) == 1
    assert reminders[0].due_local == "2026-12-18 10:00"
    (meta / "recordatorios.md").write_text(
        (meta / "recordatorios.md").read_text(encoding="utf-8").replace("10:00", "11:30"),
        encoding="utf-8",
    )
    assert ops.list_reminders()[0].due_local == "2026-12-18 11:30"
    ops.add_task(title="Nueva", scope="personal", notes="")
    ops.normalize()
    tasks_text = (meta / "tareas.md").read_text(encoding="utf-8")
    reminders_text = (meta / "recordatorios.md").read_text(encoding="utf-8")
    assert "nota suelta" in tasks_text
    assert "#4 Ya estaba" in tasks_text
    assert "#5 Comprar leche" in tasks_text
    assert "#6 Nueva" in tasks_text
    assert "## Historial" in tasks_text
    assert "32/13/2026" in reminders_text
    assert "un comentario" in reminders_text
    assert "R3" in reminders_text
    assert not (vault / ".assistant" / "backups").exists()
    assert all(not path.name.endswith(".tmp") for path in meta.iterdir())


def test_bad_reminder_line_warns_and_stays(tmp_path: Path, caplog: logging.LogCaptureFixture) -> None:
    vault = tmp_path / "vault"
    meta = vault / "_meta"
    meta.mkdir(parents=True)
    (meta / "recordatorios.md").write_text(
        "---\ntype: index\ntitle: Recordatorios\n---\n\n## Programados\n- [ ] mañana a la noche — nada\n",
        encoding="utf-8",
    )
    ops = VaultOpsStore(vault, "UTC", clock_fn=lambda: NOW)
    with caplog.at_level(logging.WARNING):
        assert ops.list_reminders() == ()
    assert "fecha inválida" in caplog.text
    ops.normalize()
    assert "mañana a la noche" in (meta / "recordatorios.md").read_text(encoding="utf-8")


def test_maybe_sync_waits_and_sees_a_manual_edit(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    ops = VaultOpsStore(vault, "UTC", clock_fn=lambda: NOW)
    calls: list[int] = []

    def sync() -> None:
        calls.append(1)

    assert ops.maybe_sync_vault(sync, now=NOW, interval_seconds=300) is False
    ops.add_task(title="una", scope="personal", notes="")
    assert ops.maybe_sync_vault(sync, now=NOW, interval_seconds=300) is True
    ops.add_task(title="dos", scope="personal", notes="")
    assert ops.maybe_sync_vault(sync, now=NOW + timedelta(seconds=10), interval_seconds=300) is False
    assert ops.maybe_sync_vault(sync, now=NOW + timedelta(seconds=300), interval_seconds=300) is True
    path = vault / TASKS_PATH
    path.write_text(path.read_text(encoding="utf-8") + "\ncomentario manual\n", encoding="utf-8")
    assert ops.maybe_sync_vault(sync, now=NOW + timedelta(seconds=310), interval_seconds=300) is False
    assert ops.maybe_sync_vault(sync, now=NOW + timedelta(seconds=600), interval_seconds=300) is True
    assert ops.maybe_sync_vault(sync, now=NOW + timedelta(seconds=601), interval_seconds=300, force=True) is True
    assert calls == [1, 1, 1, 1]


def test_claim_uses_the_last_chat_or_waits(tmp_path: Path, caplog: logging.LogCaptureFixture) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    ops = VaultOpsStore(vault, "UTC", clock_fn=lambda: NOW)
    ops.add_reminder(message="solo", scope="personal", due_local="2026-12-16 14:00")
    ops.add_reminder(message="viejo", scope="personal", due_local="2026-12-15 10:00")
    with caplog.at_level(logging.WARNING):
        waiting = ops.claim_due(
            NOW,
            meta_for=lambda _ref: None,
            last_chat=lambda: None,
        )
    assert waiting == ()
    assert "sin chat autorizado" in caplog.text
    assert ops.list_reminders()[0].status == "scheduled"
    assert ops.list_reminders()[1].status == "expired"
    ready = ops.claim_due(
        NOW,
        meta_for=lambda ref: ("telegram", "42", 3) if ref == "R1" else None,
        last_chat=lambda: "7",
    )
    assert ready == ()
    statuses = {item.message: item.status for item in ops.list_reminders()}
    assert statuses["solo"] == "failed"
    assert statuses["viejo"] == "expired"


def test_import_reminders_does_not_overwrite(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    meta = vault / "_meta"
    meta.mkdir(parents=True)
    (meta / "recordatorios.md").write_text(
        "---\ntype: index\ntitle: Recordatorios\n---\n\n## Programados\n- [ ] R1 2026-12-20 09:00 — Manual [personal]\n\n## Historial\n",
        encoding="utf-8",
    )
    ops = VaultOpsStore(vault, "UTC", clock_fn=lambda: NOW)
    ops.import_reminders(
        (
            ReminderSeed(
                message="sqlite",
                due_at="2026-12-20T12:00:00+00:00",
                status="scheduled",
                timezone="UTC",
            ),
        )
    )
    text = (meta / "recordatorios.md").read_text(encoding="utf-8")
    assert "Manual" in text
    assert "sqlite" not in text
