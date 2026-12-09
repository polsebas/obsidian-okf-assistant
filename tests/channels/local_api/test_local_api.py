"""M6-T2: API local offline, con TestClient y modelo scripted."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from obsidian_okf_assistant.agent.errors import PolicyDeniedError
from obsidian_okf_assistant.agent.runtime import AssistantRuntime
from obsidian_okf_assistant.agent.skills_loader import SkillsLoader
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.channels.cli.config import CLISettings
from obsidian_okf_assistant.channels.local_api.__main__ import launch, main, resolve_bind
from obsidian_okf_assistant.channels.local_api.app import create_app
from obsidian_okf_assistant.channels.local_api.auth import validate_loopback_host
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.vault.errors import VaultConflictError
from obsidian_okf_assistant.vault.models import WriteRequest, WriteResult
from obsidian_okf_assistant.vault.repository import VaultRepository
from tests.channels.cli.harness import propose_edit
from tests.channels.cli.scripted import ScriptedModel

SKILLS = Path(__file__).resolve().parents[3] / "skills"


def test_loopback_guard_and_bind() -> None:
    assert validate_loopback_host("127.0.0.1") == "127.0.0.1"
    assert validate_loopback_host(" localhost ") == "localhost"
    with pytest.raises(ValueError):
        validate_loopback_host("0.0.0.0")
    with pytest.raises(ValueError):
        validate_loopback_host("10.0.0.8")
    host, port, token = resolve_bind({"LOCAL_API_HOST": "localhost", "ASSISTANT_API_TOKEN": ""})
    assert (host, port, token) == ("localhost", 18421, None)
    secured = resolve_bind({"LOCAL_API_HOST": "127.0.0.1", "ASSISTANT_API_TOKEN": "secret"})
    assert secured[2] == "secret"
    with pytest.raises(ValueError):
        resolve_bind({"LOCAL_API_HOST": "0.0.0.0"})
    with pytest.raises(ValueError, match="LOCAL_API_PORT"):
        resolve_bind({"LOCAL_API_HOST": "127.0.0.1", "LOCAL_API_PORT": "no"})
    with pytest.raises(ValueError, match="LOCAL_API_PORT"):
        resolve_bind({"LOCAL_API_HOST": "127.0.0.1", "LOCAL_API_PORT": "0"})


def test_main_uses_settings_and_the_process_environ(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def fake_load(*, cwd: Path) -> str:
        del cwd
        return "settings"

    def fake_launch(settings: object, environ: object) -> None:
        seen["settings"] = settings
        seen["environ"] = environ

    monkeypatch.setattr(
        "obsidian_okf_assistant.channels.local_api.__main__.CLISettings.load",
        fake_load,
    )
    monkeypatch.setattr(
        "obsidian_okf_assistant.channels.local_api.__main__.launch",
        fake_launch,
    )
    monkeypatch.setenv("LOCAL_API_HOST", "127.0.0.1")
    main()
    assert seen["settings"] == "settings"
    assert seen["environ"] is not None


def test_launch_stops_before_uvicorn_when_the_host_is_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    settings = CLISettings(
        vault_root=vault,
        assistant_data_dir=tmp_path / ".assistant",
        skills_root=SKILLS,
    )
    calls: list[str] = []

    def fake_run(app: object, **kwargs: object) -> None:
        calls.append(str(kwargs.get("host")))
        runtime = getattr(getattr(app, "state", None), "runtime", None)
        if isinstance(runtime, AssistantRuntime):
            runtime.memory.close()
            runtime.store.close()

    monkeypatch.setattr(
        "obsidian_okf_assistant.channels.local_api.__main__.uvicorn.run",
        fake_run,
    )
    with pytest.raises(ValueError):
        launch(settings, {"LOCAL_API_HOST": "0.0.0.0"})
    assert calls == []
    launch(settings, {"LOCAL_API_HOST": "127.0.0.1", "ASSISTANT_API_TOKEN": ""})
    assert calls == ["127.0.0.1"]


def test_token_is_optional_until_it_is_set(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path, ScriptedModel(script=[{"content": "listo"}]))
    try:
        open_api = TestClient(create_app(runtime, api_token=None))
        assert open_api.get("/health").status_code == 200
        assert open_api.get("/health").json() == {"status": "ok", "version": "0.1.0"}
        assert open_api.get("/v1/cards").status_code == 200
        locked = TestClient(create_app(runtime, api_token="secret"))
        assert locked.get("/health").status_code == 200
        assert locked.get("/v1/cards").status_code == 401
        assert locked.get("/v1/cards", headers={"X-Assistant-Token": "no"}).status_code == 401
        allowed = locked.get("/v1/cards", headers={"X-Assistant-Token": "secret"})
        assert allowed.status_code == 200
        assert allowed.json()["pending"] == []
        body = locked.get("/v1/cards").json()
        assert body["code"] == "UNAUTHORIZED"
        assert "secret" not in body["message"]
    finally:
        _close(runtime)


def test_sync_chat_approve_and_second_approve_conflicts(tmp_path: Path) -> None:
    _prepare(tmp_path)
    model = ScriptedModel(script=propose_edit(tmp_path))
    runtime = _runtime(tmp_path, model)
    try:
        client = TestClient(create_app(runtime))
        synced = client.post("/v1/sync")
        assert synced.status_code == 200
        assert synced.json()["added"] == 1
        audit = client.get("/v1/audit/unlinked")
        assert audit.status_code == 200
        assert "projects/nota.md" in audit.json()["paths"]
        turn = client.post(
            "/v1/chat/turns",
            json={"session_id": "cli-default", "text": "proponé el cambio"},
        )
        assert turn.status_code == 200
        payload = turn.json()
        assert payload["reply"] == "propuesta lista"
        assert payload["cards"]
        assert "token-edit-88" in payload["cards"][0]["unified_diff"]
        assert payload["sources"][0]["source_path"] == "projects/nota.md"
        assert payload["pruning"]["omitted_by_topk_passages"] >= 0
        command_id = payload["cards"][0]["command_id"]
        listed = client.get("/v1/cards")
        assert listed.status_code == 200
        assert listed.json()["pending"][0]["command_id"] == command_id
        note = tmp_path / "vault" / "projects" / "nota.md"
        assert note.read_text(encoding="utf-8") == "texto viejo\n"
        approved = client.post(f"/v1/cards/{command_id}/approve", json={"actor": "obsidian"})
        assert approved.status_code == 200
        assert approved.json()["status"] == "SUCCEEDED"
        assert "token-edit-88" in note.read_text(encoding="utf-8")
        again = client.post(f"/v1/cards/{command_id}/approve", json={"actor": "obsidian"})
        assert again.status_code == 409
        assert again.json()["code"] == "CONFLICT"
    finally:
        _close(runtime)


def test_reject_reconcile_and_error_map(tmp_path: Path) -> None:
    _prepare(tmp_path)
    model = ScriptedModel(script=propose_edit(tmp_path, content="queda igual\n"))
    runtime = _runtime(tmp_path, model)
    try:
        client = TestClient(create_app(runtime))
        turn = client.post(
            "/v1/chat/turns",
            json={"session_id": "cli-default", "text": "proponé"},
        )
        command_id = turn.json()["cards"][0]["command_id"]
        rejected = client.post(
            f"/v1/cards/{command_id}/reject",
            json={"actor": "obsidian", "reason": "mejor no"},
        )
        assert rejected.status_code == 200
        assert rejected.json()["status"] == "REJECTED_NO_EFFECT"
        assert (tmp_path / "vault" / "projects" / "nota.md").read_text(encoding="utf-8") == (
            "texto viejo\n"
        )
        missing = client.post("/v1/cards/no-existe/approve", json={"actor": "obsidian"})
        assert missing.status_code == 404
        assert missing.json()["code"] == "NOT_FOUND"

        def denied() -> object:
            raise PolicyDeniedError("bloqueado")

        runtime.sync_vault = denied  # type: ignore[method-assign]
        forbidden = client.post("/v1/sync")
        assert forbidden.status_code == 403
        assert forbidden.json()["code"] == "POLICY_DENIED"

        def conflict(command_id: str, actor: str) -> None:
            del command_id, actor
            raise VaultConflictError("sha256 distinto")

        runtime.approve_card = conflict  # type: ignore[method-assign]
        collided = client.post("/v1/cards/write-1/approve", json={"actor": "obsidian"})
        assert collided.status_code == 409
        assert collided.json()["code"] == "CONFLICT"
    finally:
        _close(runtime)


def test_budget_and_uncertain_mutation(tmp_path: Path) -> None:
    runtime = _runtime(
        tmp_path,
        ScriptedModel(script=[{"content": "uno"}, {"content": "dos"}, {"content": "tres"}]),
    )
    try:
        client = TestClient(create_app(runtime))
        for _step in range(3):
            ok = client.post(
                "/v1/chat/turns",
                json={"session_id": "auto", "text": "sigo", "origin": "AUTONOMOUS"},
            )
            assert ok.status_code == 200
        limited = client.post(
            "/v1/chat/turns",
            json={"session_id": "auto", "text": "sigo", "origin": "AUTONOMOUS"},
        )
        assert limited.status_code == 429
        assert limited.json()["code"] == "BUDGET_EXCEEDED"
    finally:
        _close(runtime)

    class CutVault(VaultRepository):
        def write_note_atomic(self, request: WriteRequest) -> WriteResult:
            raise OSError(f"corte {request.source_path}")

    root = tmp_path / "corte"
    _prepare(root)
    uncertain = _runtime(root, ScriptedModel(script=propose_edit(root)), vault=CutVault)
    try:
        client = TestClient(create_app(uncertain))
        turn = client.post(
            "/v1/chat/turns",
            json={"session_id": "cli-default", "text": "proponé", "scopes": ["personal"]},
        )
        assert turn.status_code == 200
        command_id = turn.json()["cards"][0]["command_id"]
        failed = client.post(f"/v1/cards/{command_id}/approve", json={"actor": "obsidian"})
        assert failed.status_code == 503
        assert failed.json()["code"] == "MUTATION_UNCERTAIN"
        waiting = client.get("/v1/cards")
        assert waiting.json()["reconciling"][0]["command_id"] == command_id
        reconciled = client.post(f"/v1/cards/{command_id}/reconcile")
        assert reconciled.status_code == 200
        assert reconciled.json()["status"] == "REJECTED_NO_EFFECT"
    finally:
        _close(uncertain)


def _runtime(
    tmp_path: Path,
    model: ScriptedModel,
    *,
    vault: type[VaultRepository] | None = None,
) -> AssistantRuntime:
    root = tmp_path / "vault"
    root.mkdir(parents=True, exist_ok=True)
    projects = root / "projects"
    projects.mkdir(exist_ok=True)
    note = projects / "nota.md"
    if not note.exists():
        note.write_text("texto viejo\n", encoding="utf-8")
    assistant = tmp_path / ".assistant"
    assistant.mkdir(parents=True, exist_ok=True)
    repository = (
        VaultRepository(root, assistant)
        if vault is None
        else vault(root, assistant)
    )
    return AssistantRuntime(
        vault=repository,
        memory=MemoryEngine.open(assistant / "memory.sqlite3", repository),
        store=SQLiteRuntimeStore(assistant / "runtime.sqlite3"),
        skills=SkillsLoader(SKILLS),
        model=model,
        session_id="cli-default",
    )


def _prepare(tmp_path: Path) -> None:
    note = tmp_path / "vault" / "projects" / "nota.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    if not note.exists():
        note.write_text("texto viejo\n", encoding="utf-8")


def _close(runtime: AssistantRuntime) -> None:
    runtime.memory.close()
    runtime.store.close()
