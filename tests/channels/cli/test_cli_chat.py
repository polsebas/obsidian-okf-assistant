"""M4-T3: chat one-shot, auto-sync y la sesión REPL."""

from __future__ import annotations

import re
from pathlib import Path

from obsidian_okf_assistant.vault.models import WriteRequest, WriteResult
from obsidian_okf_assistant.vault.repository import VaultRepository
from tests.channels.cli.harness import ScriptedModel, environ_for, propose_edit, run

_APPROVE = re.compile(r"assistant cards approve (\S+) --actor")


def test_chat_syncs_unless_asked_not_to(tmp_path: Path) -> None:
    env = environ_for(tmp_path)
    model = ScriptedModel(script=[{"content": "listo"}, {"content": "sin sync"}])
    synced, with_sync, runtime = run(
        tmp_path,
        ["chat", "--message", "hola"],
        model=model,
        environ=env,
    )
    try:
        assert synced == 0
        assert "Sync: +1" in with_sync
        assert "listo" in with_sync
        quiet, without, runtime = run(
            tmp_path,
            ["chat", "--message", "de nuevo", "--no-sync"],
            model=model,
            environ=env,
            runtime=runtime,
        )
        assert quiet == 0
        assert "Sync:" not in without
        assert "sin sync" in without
    finally:
        runtime.memory.close()
        runtime.store.close()


def test_repl_lists_commands_and_approves(tmp_path: Path) -> None:
    env = environ_for(tmp_path)
    model = ScriptedModel(script=propose_edit(tmp_path))
    proposed, card_text, runtime = run(
        tmp_path,
        ["chat", "--message", "proponé", "--no-sync"],
        model=model,
        environ=env,
    )
    try:
        assert proposed == 0
        found = _APPROVE.search(card_text)
        assert found is not None
        command_id = found.group(1)
        model.script.append({"content": "respuesta repl"})
        lines = iter(
            [
                "/help",
                "/sync",
                "/audit",
                "/cards",
                "   ",
                "seguimos",
                "/no-existe",
                f"/approve {command_id}",
                "/exit",
            ]
        )
        code, text, runtime = run(
            tmp_path,
            ["chat", "--no-sync"],
            model=model,
            environ=env,
            runtime=runtime,
            read_line=lines.__next__,
        )
        assert code == 0
        assert "/exit" in text
        assert "Sync:" in text
        assert "projects/nota.md" in text
        assert "Pendientes" in text
        assert "respuesta repl" in text
        assert "comando local desconocido" in text
        assert "SUCCEEDED" in text
        assert "token-edit-88" in (tmp_path / "vault" / "projects" / "nota.md").read_text(
            encoding="utf-8"
        )
    finally:
        runtime.memory.close()
        runtime.store.close()


def test_repl_reject_and_reconcile(tmp_path: Path) -> None:
    env = environ_for(tmp_path)
    code, text, runtime = run(
        tmp_path,
        ["chat", "--message", "proponé", "--no-sync"],
        model=ScriptedModel(script=propose_edit(tmp_path, content="queda igual\n")),
        environ=env,
    )
    try:
        found = _APPROVE.search(text)
        assert code == 0
        assert found is not None
        lines = iter([f"/reject {found.group(1)} mejor no", "/exit"])
        rejected, body, runtime = run(
            tmp_path,
            ["chat", "--no-sync"],
            environ=env,
            runtime=runtime,
            read_line=lines.__next__,
        )
        assert rejected == 0
        assert "REJECTED_NO_EFFECT" in body
        assert (tmp_path / "vault" / "projects" / "nota.md").read_text(encoding="utf-8") == (
            "texto viejo\n"
        )
    finally:
        runtime.memory.close()
        runtime.store.close()

    class CutVault(VaultRepository):
        def write_note_atomic(self, request: WriteRequest) -> WriteResult:
            raise OSError(f"corte {request.source_path}")

    root = tmp_path / "corte"
    cut_env = environ_for(root)
    cut = CutVault(root / "vault", root / ".assistant")
    opened, shown, runtime = run(
        root,
        ["chat", "--message", "proponé", "--no-sync"],
        model=ScriptedModel(script=propose_edit(root)),
        environ=cut_env,
        vault=cut,
    )
    try:
        found = _APPROVE.search(shown)
        assert opened == 0
        assert found is not None
        failed, _error, runtime = run(
            root,
            ["cards", "approve", found.group(1)],
            environ=cut_env,
            runtime=runtime,
        )
        assert failed == 1
        lines = iter([f"/reconcile {found.group(1)}", "/exit"])
        reconciled, done, _runtime = run(
            root,
            ["chat", "--no-sync"],
            environ=cut_env,
            runtime=runtime,
            read_line=lines.__next__,
        )
        assert reconciled == 0
        assert "REJECTED_NO_EFFECT" in done
    finally:
        runtime.memory.close()
        runtime.store.close()


def test_repl_ends_on_eof(tmp_path: Path) -> None:
    env = environ_for(tmp_path)

    def read_line() -> str:
        raise EOFError

    code, _text, runtime = run(
        tmp_path,
        ["chat", "--no-sync"],
        environ=env,
        read_line=read_line,
    )
    runtime.memory.close()
    runtime.store.close()
    assert code == 0
