"""Runtime de prueba para el CLI. Sigue siendo el AssistantRuntime real."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections.abc import Callable
from pathlib import Path

from rich.console import Console

from obsidian_okf_assistant.agent.runtime import AssistantRuntime
from obsidian_okf_assistant.agent.skills_loader import SkillsLoader
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.channels.cli.app import main
from obsidian_okf_assistant.channels.cli.config import CLISettings
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.vault.repository import VaultRepository
from tests.channels.cli.scripted import ScriptedModel

SKILLS = Path(__file__).resolve().parents[3] / "skills"


def console() -> Console:
    return Console(record=True, no_color=True, width=120)


def environ_for(tmp_path: Path) -> dict[str, str]:
    vault = tmp_path / "vault"
    vault.mkdir(parents=True)
    (vault / "projects").mkdir(exist_ok=True)
    note = vault / "projects" / "nota.md"
    note.write_text("texto viejo\n", encoding="utf-8")
    return {
        "OKF_VAULT_ROOT": str(vault),
        "ASSISTANT_DATA_DIR": str(tmp_path / ".assistant"),
        "OKF_SKILLS_ROOT": str(SKILLS),
    }


def open_runtime(
    settings: CLISettings,
    args: argparse.Namespace,
    model: ScriptedModel,
    *,
    vault: VaultRepository | None = None,
) -> AssistantRuntime:
    repository = vault or VaultRepository(settings.vault_root, settings.assistant_data_dir)
    memory = MemoryEngine.open(settings.assistant_data_dir / "memory.sqlite3", repository)
    store = SQLiteRuntimeStore(settings.assistant_data_dir / "runtime.sqlite3")
    return AssistantRuntime(
        vault=repository,
        memory=memory,
        store=store,
        skills=SkillsLoader(settings.skills_root),
        model=model,
        timezone_name=settings.timezone_name,
        session_id=str(getattr(args, "session_id", "cli-default")),
    )


def tool_call(name: str, arguments: dict[str, object]) -> dict[str, object]:
    return {
        "id": name,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


def propose_edit(tmp_path: Path, *, content: str = "texto nuevo token-edit-88\n") -> list[dict[str, object]]:
    note = tmp_path / "vault" / "projects" / "nota.md"
    expected = hashlib.sha256(note.read_bytes()).hexdigest()
    return [
        {
            "tool_calls": [
                tool_call(
                    "propose_write",
                    {
                        "task_id": "cli-default",
                        "source_path": "projects/nota.md",
                        "content": content,
                        "summary": "actualizar la nota",
                        "expected_sha256": expected,
                    },
                )
            ]
        },
        {"content": "propuesta lista"},
    ]


def run(
    tmp_path: Path,
    argv: list[str],
    *,
    model: ScriptedModel | None = None,
    vault: VaultRepository | None = None,
    read_line: Callable[[], str] | None = None,
    environ: dict[str, str] | None = None,
    runtime: AssistantRuntime | None = None,
) -> tuple[int, str, AssistantRuntime]:
    screen = console()
    scripted = model or ScriptedModel(script=[{"content": "listo"}])
    holder: dict[str, AssistantRuntime] = {}

    def factory(settings: CLISettings, args: argparse.Namespace) -> AssistantRuntime:
        if runtime is not None:
            return runtime
        if "runtime" not in holder:
            holder["runtime"] = open_runtime(settings, args, scripted, vault=vault)
        return holder["runtime"]

    code = main(
        argv,
        console=screen,
        runtime_factory=factory,
        cwd=tmp_path,
        environ=environ if environ is not None else environ_for(tmp_path),
        read_line=read_line,
    )
    if runtime is not None:
        return code, screen.export_text(), runtime
    return code, screen.export_text(), holder["runtime"]
