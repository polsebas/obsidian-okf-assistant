"""M4-T3: subcomandos, códigos de salida y la tarjeta fuera del chat."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from rich.console import Console

from obsidian_okf_assistant.agent.errors import AgentError
from obsidian_okf_assistant.channels.cli.app import main
from obsidian_okf_assistant.channels.cli.config import CLISettings
from obsidian_okf_assistant.vault.models import WriteRequest, WriteResult
from obsidian_okf_assistant.vault.repository import VaultRepository
from tests.channels.cli.harness import ScriptedModel, environ_for, propose_edit, run

_APPROVE = re.compile(r"assistant cards approve (\S+) --actor")


def test_help_and_invalid_arguments(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--help"]) == 0
    captured = capsys.readouterr()
    assert "sync" in captured.out
    assert "cards" in captured.out
    assert "chat" in captured.out
    assert main(["cards", "approve"]) == 2


def test_missing_vault_is_a_config_error(tmp_path: Path) -> None:
    screen = Console(record=True, no_color=True, width=80)
    code = main(
        ["sync"],
        console=screen,
        cwd=tmp_path,
        environ={
            "OKF_VAULT_ROOT": str(tmp_path / "no-esta"),
            "ASSISTANT_DATA_DIR": str(tmp_path / "datos"),
        },
    )
    assert code == 1
    assert "OKF_VAULT_ROOT" in screen.export_text()
    assert not (tmp_path / "datos").exists()


def test_sync_audit_skills_and_cards_list(tmp_path: Path) -> None:
    env = environ_for(tmp_path)
    code, text, runtime = run(tmp_path, ["sync"], environ=env)
    try:
        assert code == 0
        assert "Sync: +1" in text
        audit_code, audit, runtime = run(tmp_path, ["audit"], environ=env, runtime=runtime)
        assert audit_code == 0
        assert "projects/nota.md" in audit
        skills_code, skills, runtime = run(tmp_path, ["skills"], environ=env, runtime=runtime)
        assert skills_code == 0
        assert "vault-inbox-capture" in skills
        list_code, listing, _runtime = run(tmp_path, ["cards", "list"], environ=env, runtime=runtime)
        assert list_code == 0
        assert "Pendientes" in listing
        assert "Reconciliación" in listing
    finally:
        runtime.memory.close()
        runtime.store.close()


def test_chat_card_approve_once_and_the_second_time_fails(tmp_path: Path) -> None:
    env = environ_for(tmp_path)
    model = ScriptedModel(script=propose_edit(tmp_path))
    code, text, runtime = run(
        tmp_path,
        ["chat", "--message", "proponé el cambio", "--no-sync"],
        model=model,
        environ=env,
    )
    try:
        assert code == 0
        assert "Sync:" not in text
        assert "token-edit-88" in text
        assert "propuesta lista" in text
        command_id = _APPROVE.search(text)
        assert command_id is not None
        note = tmp_path / "vault" / "projects" / "nota.md"
        assert note.read_text(encoding="utf-8") == "texto viejo\n"
        shown, panel, runtime = run(
            tmp_path,
            ["cards", "show", command_id.group(1)],
            environ=env,
            runtime=runtime,
        )
        assert shown == 0
        assert f"ApprovalCard {command_id.group(1)}" in panel
        assert "token-edit-88" in panel
        approved, result, runtime = run(
            tmp_path,
            ["cards", "approve", command_id.group(1), "--actor", "cli-user"],
            environ=env,
            runtime=runtime,
        )
        assert approved == 0
        assert "SUCCEEDED" in result
        assert "token-edit-88" in note.read_text(encoding="utf-8")
        again, failure, _runtime = run(
            tmp_path,
            ["cards", "approve", command_id.group(1)],
            environ=env,
            runtime=runtime,
        )
        assert again == 1
        assert "ApprovalError" in failure
        assert "Traceback" not in failure
    finally:
        runtime.memory.close()
        runtime.store.close()


def test_reject_and_reconcile(tmp_path: Path) -> None:
    env = environ_for(tmp_path)
    model = ScriptedModel(script=propose_edit(tmp_path, content="no deberia escribirse\n"))
    code, text, runtime = run(
        tmp_path,
        ["chat", "--message", "proponé", "--no-sync", "--scope", "personal"],
        model=model,
        environ=env,
    )
    try:
        command_id = _APPROVE.search(text)
        assert command_id is not None
        assert code == 0
        rejected, body, runtime = run(
            tmp_path,
            ["cards", "reject", command_id.group(1), "--reason", "mejor no", "--actor", "revisor"],
            environ=env,
            runtime=runtime,
        )
        assert rejected == 0
        assert "REJECTED_NO_EFFECT" in body
        note = tmp_path / "vault" / "projects" / "nota.md"
        assert note.read_text(encoding="utf-8") == "texto viejo\n"
    finally:
        runtime.memory.close()
        runtime.store.close()

    class CutVault(VaultRepository):
        def write_note_atomic(self, request: WriteRequest) -> WriteResult:
            raise OSError(f"corte {request.source_path}")

    env = environ_for(tmp_path / "otro")
    cut = CutVault(tmp_path / "otro" / "vault", tmp_path / "otro" / ".assistant")
    uncertain = ScriptedModel(script=propose_edit(tmp_path / "otro"))
    chat_code, chat_text, runtime = run(
        tmp_path / "otro",
        ["chat", "--message", "proponé", "--no-sync"],
        model=uncertain,
        environ=env,
        vault=cut,
    )
    try:
        command_id = _APPROVE.search(chat_text)
        assert chat_code == 0
        assert command_id is not None
        failed, error, runtime = run(
            tmp_path / "otro",
            ["cards", "approve", command_id.group(1)],
            environ=env,
            runtime=runtime,
        )
        assert failed == 1
        assert "UncertainMutationError" in error
        reconciled, done, runtime = run(
            tmp_path / "otro",
            ["cards", "reconcile", command_id.group(1)],
            environ=env,
            runtime=runtime,
        )
        assert reconciled == 0
        assert "REJECTED_NO_EFFECT" in done
        listed, listing, _runtime = run(
            tmp_path / "otro",
            ["cards", "list"],
            environ=env,
            runtime=runtime,
        )
        assert listed == 0
        assert "REJECTED_NO_EFFECT" not in listing or "Reconciliación" in listing
    finally:
        runtime.memory.close()
        runtime.store.close()


def test_debug_redacts_the_trace(tmp_path: Path) -> None:
    env = environ_for(tmp_path)

    def boom(settings: CLISettings, args: object) -> object:
        del settings, args
        raise AgentError("token=super-secret-value")

    screen = Console(record=True, no_color=True, width=100)
    code = main(
        ["--debug", "sync"],
        console=screen,
        cwd=tmp_path,
        environ=env,
        runtime_factory=boom,
    )
    text = screen.export_text()
    assert code == 1
    assert "Traceback" in text
    assert "super-secret-value" not in text
