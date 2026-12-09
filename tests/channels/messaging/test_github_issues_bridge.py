"""Puente de issues con transporte falso. El modelo también es falso."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import httpx
import pytest

from obsidian_okf_assistant.agent.models import (
    ApprovalCard,
    MutationStatus,
    TurnRequest,
    TurnResult,
)
from obsidian_okf_assistant.agent.runtime import AssistantRuntime
from obsidian_okf_assistant.agent.skills_loader import SkillsLoader
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.channels.messaging.config import PROVENANCE, GitHubBridgeSettings
from obsidian_okf_assistant.channels.messaging.formatting import (
    BOT_MARKER,
    format_audit,
    format_card,
    format_cards,
    format_error,
    format_reconcile_hint,
    format_sync,
    format_turn,
    sanitize_secret,
)
from obsidian_okf_assistant.channels.messaging.github_issues import (
    PAGE_SIZE,
    GitHubBridgeError,
    GitHubIssuesBridge,
)
from obsidian_okf_assistant.channels.messaging.inbox_store import SQLiteInboxStore
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.memory.errors import MemoryPersistenceError
from obsidian_okf_assistant.memory.models import PruningReport, SyncReport
from obsidian_okf_assistant.vault.models import WriteRequest
from obsidian_okf_assistant.vault.repository import VaultRepository
from tests.channels.cli.harness import tool_call
from tests.channels.cli.scripted import ScriptedModel

TOKEN = "ghp_test_token_value"
_ORIGINAL = "---\ntype: project\n---\n\n# Alpha\n"
_UPDATED = "---\ntype: project\n---\n\n# Alpha\n\n## Próximos pasos\n"
_SKILLS = Path(__file__).resolve().parents[3] / "skills"


def test_formatters_redact_truncate_and_keep_the_marker() -> None:
    assert sanitize_secret(f"falla {TOKEN}", "") == f"falla {TOKEN}"
    assert sanitize_secret(f"falla {TOKEN}", TOKEN) == "falla [REDACTED]"
    card = ApprovalCard(
        command_id="write-1",
        approved_payload_hash="abc",
        expected_sha256=None,
        unified_diff="a" * 80,
        created_at="2026-12-09T12:00:00Z",
        expires_at="2026-12-10T12:00:00Z",
    )
    rendered = format_card(card, "projects/alpha.md", diff_limit=10)
    assert "```diff" in rendered
    assert rendered.count("```") == 2
    assert "...[TRUNCATED]" in rendered
    assert "/approve write-1" in rendered
    assert "/reject write-1" in rendered
    assert rendered.rstrip().endswith(BOT_MARKER)
    turn = format_turn(
        "listo",
        (("projects/alpha.md", "Alpha"),),
        PruningReport(omitted_by_ttl=2),
    )
    assert "Fuentes:" in turn
    assert "Memoria recortada" in turn
    assert "ttl=2" in turn
    listed = format_cards((), ())
    assert "ninguna" in listed
    assert "Sync +1 ~0 -0 =2" in format_sync(SyncReport(added=1, unchanged=2))
    assert "No hay notas sueltas." in format_audit(())
    assert "projects/alpha.md" in format_audit(("projects/alpha.md",))
    assert "[REDACTED]" in format_error(f"boom {TOKEN}", secret=TOKEN)
    assert "/reconcile write-1" in format_reconcile_hint("write-1", "projects/alpha.md")


def test_poll_ignores_pull_requests_outsiders_and_its_own_comments(tmp_path: Path) -> None:
    runtime, model = _runtime(tmp_path, ScriptedModel(script=[]))
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")
    issues = [
        _issue(1, "no soy un issue", pull=True),
        _issue(2, "hola desde afuera", login="eve"),
        _issue(3, f"eco\n\n{BOT_MARKER}", login="Pablo"),
    ]
    comments = {
        3: [
            _comment(31, f"ya respondí\n\n{BOT_MARKER}", "Pablo"),
            _comment(32, "metete", "eve"),
        ]
    }
    posts: list[str] = []
    bridge = _bridge(tmp_path, runtime, store, _transport(issues, comments, posts))
    try:
        report = bridge.poll_once()
        assert report.processed == 0
        assert report.published == 0
        assert posts == []
        assert model.requests == []
        assert report.skipped >= 3
    finally:
        _close(runtime, store, bridge)


def test_issue_turn_publishes_a_card_and_the_next_polls_do_not_repeat_it(tmp_path: Path) -> None:
    note = tmp_path / "vault" / "projects" / "alpha.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(_ORIGINAL, encoding="utf-8")
    model = ScriptedModel(
        script=[
            {
                "tool_calls": [
                    tool_call(
                        "propose_write",
                        {
                            "task_id": "otro",
                            "source_path": "projects/alpha.md",
                            "content": _UPDATED,
                            "summary": "pasos",
                        },
                    )
                ]
            },
            {"content": f"listo {TOKEN}"},
        ]
    )
    runtime, model = _runtime(tmp_path, model)
    seen: list[TurnRequest] = []
    original = runtime.run_turn

    def spy(request: TurnRequest) -> TurnResult:
        seen.append(request)
        return original(request)

    runtime.run_turn = spy  # type: ignore[method-assign]
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")
    issues = [_issue(7, "Agregá próximos pasos", login="Pablo", issue_id=70)]
    comments: dict[int, list[dict[str, object]]] = {7: []}
    posts: list[str] = []
    requests: list[httpx.Request] = []
    bridge = _bridge(tmp_path, runtime, store, _transport(issues, comments, posts, requests))
    try:
        first = bridge.poll_once()
        assert first.processed == 1
        assert first.published == 2
        assert len(seen) == 1
        assert seen[0].scopes == ("work",)
        assert seen[0].task_id == "gh-acme-notes-issue-7"
        assert runtime.store.get_task("gh-acme-notes-issue-7").title == PROVENANCE
        assert requests[0].headers["Authorization"] == f"Bearer {TOKEN}"
        assert requests[0].headers["Accept"] == "application/vnd.github+json"
        assert requests[0].headers["X-GitHub-Api-Version"] == "2022-11-28"
        published = "\n".join(posts)
        assert TOKEN not in published
        assert "[REDACTED]" in published
        assert "```diff" in published
        assert BOT_MARKER in published
        assert "/approve " in published
        assert "/reject " in published
        found = re.findall(r"/approve\s+(\S+)", published)
        assert found
        command_id = found[0]
        assert note.read_text(encoding="utf-8") == _ORIGINAL
        calls = len(model.requests)
        comments[7].append(_comment(90, f"/approve {command_id}", "Pablo"))
        second = bridge.poll_once()
        assert second.processed == 1
        assert note.read_text(encoding="utf-8") == _UPDATED
        assert any("Aprobado" in post and command_id in post for post in posts)
        assert len(model.requests) == calls
        assert any("since=" in str(request.url) for request in requests)
        third = bridge.poll_once()
        assert third.processed == 0
        assert third.published == 0
        assert len(model.requests) == calls
        assert hashlib.sha256(note.read_bytes()).hexdigest()
    finally:
        _close(runtime, store, bridge)


def test_slash_commands_do_not_call_the_model(tmp_path: Path) -> None:
    runtime, model = _runtime(tmp_path, ScriptedModel(script=[]))
    queda = tmp_path / "vault" / "projects" / "queda.md"
    corte = tmp_path / "vault" / "projects" / "corte.md"
    queda.parent.mkdir(parents=True, exist_ok=True)
    queda.write_text("queda\n", encoding="utf-8")
    corte.write_text("antes\n", encoding="utf-8")
    runtime.ensure_task("gh-reject", PROVENANCE)
    runtime.ensure_task("gh-cut", PROVENANCE)
    rejected = runtime.approvals.prepare_write(
        "gh-reject",
        WriteRequest(
            source_path="projects/queda.md",
            content="no\n",
            expected_sha256=hashlib.sha256(queda.read_bytes()).hexdigest(),
        ),
        "no",
    )
    prepared = runtime.approvals.prepare_write(
        "gh-cut",
        WriteRequest(
            source_path="projects/corte.md",
            content="despues\n",
            expected_sha256=hashlib.sha256(corte.read_bytes()).hexdigest(),
        ),
        "corte",
    )

    def boom(request: WriteRequest) -> None:
        del request
        raise OSError(f"disco {TOKEN}")

    runtime.vault.write_note_atomic = boom  # type: ignore[method-assign]
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")
    issues = [
        _issue(1, "/cards"),
        _issue(2, "/sync"),
        _issue(3, "/audit"),
        _issue(4, f"/reject {rejected.command_id} no quiero"),
        _issue(5, f"/approve {prepared.command_id}"),
        _issue(6, "/approve"),
        _issue(8, "/nope"),
    ]
    comments = {5: [_comment(51, f"/reconcile {prepared.command_id}", "pablo")]}
    posts: list[str] = []
    model.script.append({"content": "eso no es un comando"})
    bridge = _bridge(tmp_path, runtime, store, _transport(issues, comments, posts))

    original_query = runtime.memory.query
    calls = {"n": 0}

    def flaky_query(query: object) -> object:
        calls["n"] += 1
        if calls["n"] == 1:
            return original_query(query)  # type: ignore[no-any-return]
        raise MemoryPersistenceError(f"memoria {TOKEN}")

    runtime.memory.query = flaky_query  # type: ignore[method-assign]
    try:
        report = bridge.poll_once()
        blob = "\n".join(posts)
        assert TOKEN not in blob
        assert rejected.command_id in blob
        assert "Sync " in blob
        assert "Notas sin enlaces" in blob or "No hay notas sueltas" in blob
        assert "Rechazado" in blob
        assert "/reconcile " in blob
        assert "Reconciliado" in blob
        assert "falta command_id" in blob
        assert "eso no es un comando" in blob
        assert queda.read_text(encoding="utf-8") == "queda\n"
        assert corte.read_text(encoding="utf-8") == "antes\n"
        assert runtime.store.get_mutation(rejected.command_id).status is MutationStatus.REJECTED_NO_EFFECT
        assert (
            runtime.store.get_mutation(prepared.command_id).status
            is MutationStatus.REJECTED_NO_EFFECT
        )
        assert report.processed == 8
        assert len(model.requests) == 1
        assert all(post.rstrip().endswith(BOT_MARKER) for post in posts)
    finally:
        _close(runtime, store, bridge)


def test_http_failures_never_publish_the_token(tmp_path: Path) -> None:
    runtime, _model = _runtime(tmp_path, ScriptedModel(script=[]))
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")
    posts: list[str] = []

    def crashed(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(500, text=f"upstream {TOKEN}")

    bridge = _bridge(tmp_path, runtime, store, httpx.MockTransport(crashed))
    try:
        with pytest.raises(GitHubBridgeError, match="REDACTED") as failure:
            bridge.poll_once()
        assert failure.value.transient is True
        assert TOKEN not in str(failure.value)
        assert posts == []
    finally:
        bridge.close()

    def offline(request: httpx.Request) -> httpx.Response:
        del request
        raise httpx.ConnectError(f"dns {TOKEN}")

    bridge = _bridge(tmp_path, runtime, store, httpx.MockTransport(offline))
    try:
        with pytest.raises(GitHubBridgeError, match="REDACTED") as failure:
            bridge.poll_once()
        assert TOKEN not in str(failure.value)
        assert posts == []
    finally:
        bridge.close()

    def missing(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(404, text=f"no {TOKEN}")

    bridge = _bridge(tmp_path, runtime, store, httpx.MockTransport(missing))
    try:
        with pytest.raises(GitHubBridgeError, match="404") as failure:
            bridge.poll_once()
        assert failure.value.transient is False
        assert TOKEN not in str(failure.value)
    finally:
        bridge.close()

    def garbage(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, text=f"not-json {TOKEN}")

    bridge = _bridge(tmp_path, runtime, store, httpx.MockTransport(garbage))
    try:
        with pytest.raises(GitHubBridgeError) as failure:
            bridge.poll_once()
        assert TOKEN not in str(failure.value)
    finally:
        bridge.close()

    def weird(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, json={"message": "no"})

    bridge = _bridge(tmp_path, runtime, store, httpx.MockTransport(weird))
    try:
        with pytest.raises(GitHubBridgeError, match="inesperada"):
            bridge.poll_once()
    finally:
        _close(runtime, store, bridge)


def test_pages_follow_until_a_short_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "obsidian_okf_assistant.channels.messaging.github_issues.PAGE_SIZE",
        1,
    )
    runtime, model = _runtime(tmp_path, ScriptedModel(script=[]))
    store = SQLiteInboxStore(tmp_path / ".assistant" / "messaging.sqlite3")
    seen_pages: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/comments"):
            return httpx.Response(200, json=[])
        page = request.url.params.get("page") or "1"
        seen_pages.append(page)
        if page == "1":
            return httpx.Response(200, json=[_issue(1, "pull", pull=True)])
        if page == "2":
            return httpx.Response(200, json=[_issue(2, "otro pull", pull=True, issue_id=2)])
        return httpx.Response(200, json=[])

    bridge = _bridge(tmp_path, runtime, store, httpx.MockTransport(handler))
    try:
        report = bridge.poll_once()
        assert report.published == 0
        assert "2" in seen_pages
        assert model.requests == []
        assert PAGE_SIZE == 100
    finally:
        _close(runtime, store, bridge)


def _runtime(tmp_path: Path, model: ScriptedModel) -> tuple[AssistantRuntime, ScriptedModel]:
    root = tmp_path / "vault"
    root.mkdir(parents=True, exist_ok=True)
    (root / "projects").mkdir(exist_ok=True)
    assistant = tmp_path / ".assistant"
    repository = VaultRepository(root, assistant)
    memory = MemoryEngine.open(assistant / "memory.sqlite3", repository)
    state = SQLiteRuntimeStore(assistant / "runtime.sqlite3")
    runtime = AssistantRuntime(
        vault=repository,
        memory=memory,
        store=state,
        skills=SkillsLoader(_SKILLS),
        model=model,
        session_id="github-bridge",
    )
    return runtime, model


def _bridge(
    tmp_path: Path,
    runtime: AssistantRuntime,
    store: SQLiteInboxStore,
    transport: httpx.BaseTransport,
) -> GitHubIssuesBridge:
    settings = GitHubBridgeSettings.load(
        cwd=tmp_path,
        base={
            "GITHUB_BRIDGE_TOKEN": TOKEN,
            "GITHUB_BRIDGE_REPO": "acme/notes",
            "GITHUB_BRIDGE_ALLOWED_AUTHORS": "pablo",
            "GITHUB_BRIDGE_SCOPES": "work",
            "ASSISTANT_DATA_DIR": str(tmp_path / ".assistant"),
        },
    )
    client = httpx.Client(transport=transport, base_url="https://api.github.com")
    return GitHubIssuesBridge(settings, runtime, store, client=client)


def _transport(
    issues: list[dict[str, object]],
    comments: dict[int, list[dict[str, object]]],
    posts: list[str],
    requests: list[httpx.Request] | None = None,
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if requests is not None:
            requests.append(request)
        if request.method == "GET" and request.url.path == "/repos/acme/notes/issues":
            return httpx.Response(200, json=issues)
        if request.method == "GET" and "/comments" in request.url.path:
            number = int(request.url.path.split("/")[-2])
            return httpx.Response(200, json=list(comments.get(number, [])))
        if request.method == "POST":
            parsed = json.loads(request.read().decode("utf-8"))
            text = str(parsed["body"])
            posts.append(text)
            number = int(request.url.path.split("/")[-2])
            comments.setdefault(number, []).append(
                _comment(1000 + len(posts), text, "obsidian-okf-assistant")
            )
            return httpx.Response(201, json={"id": len(posts)})
        return httpx.Response(404, text="ruta")

    return httpx.MockTransport(handler)


def _issue(
    number: int,
    body: str,
    *,
    login: str = "Pablo",
    pull: bool = False,
    issue_id: int | None = None,
) -> dict[str, object]:
    row: dict[str, object] = {
        "id": number if issue_id is None else issue_id,
        "number": number,
        "body": body,
        "updated_at": f"2026-12-09T12:00:{number:02d}Z",
        "user": {"login": login},
    }
    if pull:
        row["pull_request"] = {"url": "https://example.test/pull"}
    return row


def _comment(comment_id: int, body: str, login: str) -> dict[str, object]:
    return {
        "id": comment_id,
        "body": body,
        "user": {"login": login},
        "updated_at": "2026-12-09T12:30:00Z",
    }


def _close(runtime: AssistantRuntime, store: SQLiteInboxStore, bridge: GitHubIssuesBridge) -> None:
    bridge.close()
    store.close()
    runtime.memory.close()
    runtime.store.close()
