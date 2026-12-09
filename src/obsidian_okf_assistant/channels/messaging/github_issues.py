"""Polling saliente de GitHub Issues. No escribe el vault."""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from obsidian_okf_assistant.agent.errors import (
    AgentError,
    ApprovalError,
    UncertainMutationError,
)
from obsidian_okf_assistant.agent.models import TurnOrigin, TurnRequest
from obsidian_okf_assistant.agent.runtime import AssistantRuntime
from obsidian_okf_assistant.channels.messaging.config import PROVENANCE, GitHubBridgeSettings
from obsidian_okf_assistant.channels.messaging.formatting import (
    BOT_MARKER,
    finish,
    format_audit,
    format_card,
    format_cards,
    format_error,
    format_sync,
    format_turn,
    sanitize_secret,
)
from obsidian_okf_assistant.channels.messaging.inbox_store import SQLiteInboxStore
from obsidian_okf_assistant.memory.errors import MemoryError
from obsidian_okf_assistant.memory.models import MemoryQuery, PruningReport
from obsidian_okf_assistant.vault.errors import VaultError

ADAPTER = "github_issues"
API_ROOT = "https://api.github.com"
PAGE_SIZE = 100
_COMMANDS = frozenset({"/sync", "/audit", "/cards", "/approve", "/reject", "/reconcile"})
_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "obsidian-okf-assistant",
}


class GitHubBridgeError(Exception):
    """GitHub no respondió como esperábamos. El texto ya no tiene el token."""

    def __init__(self, message: str, *, transient: bool) -> None:
        super().__init__(message)
        self.transient = transient


@dataclass(frozen=True)
class PollReport:
    """Cuánto miró un ``poll_once`` y cuántos comentarios publicó."""

    considered: int
    processed: int
    skipped: int
    published: int


class GitHubIssuesBridge:
    """Lee issues abiertos y publica el resultado como comentario."""

    def __init__(
        self,
        settings: GitHubBridgeSettings,
        runtime: AssistantRuntime,
        store: SQLiteInboxStore,
        *,
        client: httpx.Client | None = None,
    ) -> None:
        self.settings = settings
        self.runtime = runtime
        self.store = store
        self._owns_client = client is None
        self._client = client or httpx.Client(base_url=API_ROOT, timeout=httpx.Timeout(30.0))

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def poll_once(self) -> PollReport:
        params: dict[str, str] = {
            "state": "open",
            "sort": "updated",
            "direction": "asc",
            "per_page": str(PAGE_SIZE),
        }
        cursor = self.store.get_cursor(ADAPTER)
        if cursor is not None:
            params["since"] = cursor
        issues = self._pages(f"/repos/{self.settings.full_name}/issues", params)
        considered = processed = skipped = published = 0
        for issue in issues:
            if "pull_request" in issue:
                skipped += 1
                continue
            number = issue.get("number")
            issue_id = issue.get("id")
            if not isinstance(number, int) or not isinstance(issue_id, int):
                skipped += 1
                continue
            session_id = f"gh-{self.settings.owner}-{self.settings.repo}-issue-{number}"
            events = [(f"issue-body-{issue_id}", _login(issue), _text(issue))]
            comments = self._pages(
                f"/repos/{self.settings.full_name}/issues/{number}/comments",
                {"per_page": str(PAGE_SIZE)},
            )
            for comment in comments:
                comment_id = comment.get("id")
                if not isinstance(comment_id, int):
                    skipped += 1
                    continue
                events.append((f"comment-{comment_id}", _login(comment), _text(comment)))
            for event_id, author, text in events:
                considered += 1
                outcome = self._take(number, session_id, event_id, author, text)
                if outcome is None:
                    skipped += 1
                    continue
                published += outcome
                processed += 1
            updated = issue.get("updated_at")
            if isinstance(updated, str) and updated != "":
                self.store.set_cursor(ADAPTER, updated)
        return PollReport(
            considered=considered,
            processed=processed,
            skipped=skipped,
            published=published,
        )

    def _take(
        self,
        number: int,
        session_id: str,
        event_id: str,
        author: str,
        text: str,
    ) -> int | None:
        if self.store.is_processed(ADAPTER, event_id):
            return None
        if author == "" or not self._allowed(author) or BOT_MARKER in text or text.strip() == "":
            return None
        try:
            bodies = self._handle(session_id, author, text)
        except (AgentError, MemoryError, VaultError) as exc:
            bodies = [format_error(str(exc), secret=self.settings.token)]
        for body in bodies:
            self._publish(number, body)
        self.store.mark_processed(ADAPTER, event_id)
        return len(bodies)

    def _handle(self, session_id: str, login: str, text: str) -> list[str]:
        command = _parse(text)
        if command is None:
            return self._conversation(session_id, text)
        name, rest = command
        actor = f"github:{login}"
        if name == "/sync":
            return [format_sync(self.runtime.sync_vault())]
        if name == "/audit":
            return [format_audit(self.runtime.vault.audit_unlinked())]
        if name == "/cards":
            return [
                format_cards(
                    self.runtime.list_pending_cards(),
                    self.runtime.list_reconciling_mutations(),
                )
            ]
        if name == "/approve":
            return [self._approve(rest, actor)]
        if name == "/reject":
            return [self._reject(rest, actor)]
        return [self._reconcile(rest)]

    def _conversation(self, session_id: str, text: str) -> list[str]:
        before = {card.command_id for card in self.runtime.list_pending_cards()}
        self.runtime.session_id = session_id
        self.runtime.ensure_task(session_id, PROVENANCE)
        result = self.runtime.run_turn(
            TurnRequest(
                task_id=session_id,
                origin=TurnOrigin.USER,
                text=text,
                scopes=self.settings.scopes,
            )
        )
        sources, pruning = self._sources(text)
        bodies = [format_turn(result.reply, sources, pruning)]
        for card in self.runtime.list_pending_cards():
            if card.command_id in before:
                continue
            source = self.runtime.store.get_mutation(card.command_id).source_path
            bodies.append(format_card(card, source))
        return bodies

    def _sources(self, text: str) -> tuple[tuple[tuple[str | None, str], ...], PruningReport]:
        try:
            found = self.runtime.memory.query(
                MemoryQuery(text=text, scopes=self.settings.scopes)
            )
        except (MemoryError, AgentError):
            return (), PruningReport()
        cited = tuple((item.source_path, item.text[:160]) for item in found.passages[:5])
        return cited, found.report

    def _approve(self, rest: str, actor: str) -> str:
        command_id = rest.strip()
        if command_id == "":
            return format_error("falta command_id", secret=self.settings.token)
        try:
            record = self.runtime.approve_card(command_id, actor)
        except UncertainMutationError as exc:
            source = self.runtime.store.get_mutation(command_id).source_path
            detail = sanitize_secret(str(exc), self.settings.token)
            return finish(
                f"error: {detail}\n\nMutación incierta en `{source}`.\n\n/reconcile {command_id}"
            )
        except ApprovalError as exc:
            return format_error(str(exc), secret=self.settings.token)
        return finish(f"Aprobado `{record.command_id}`: {record.status.value}.")

    def _reject(self, rest: str, actor: str) -> str:
        command_id, _, reason = rest.strip().partition(" ")
        if command_id == "":
            return format_error("falta command_id", secret=self.settings.token)
        try:
            record = self.runtime.reject_card(command_id, actor, reason.strip())
        except ApprovalError as exc:
            return format_error(str(exc), secret=self.settings.token)
        return finish(f"Rechazado `{record.command_id}`: {record.status.value}.")

    def _reconcile(self, rest: str) -> str:
        command_id = rest.strip()
        if command_id == "":
            return format_error("falta command_id", secret=self.settings.token)
        try:
            record = self.runtime.reconcile_uncertain(command_id)
        except ApprovalError as exc:
            return format_error(str(exc), secret=self.settings.token)
        return finish(f"Reconciliado `{record.command_id}`: {record.status.value}.")

    def _allowed(self, login: str) -> bool:
        folded = login.casefold()
        return any(author.casefold() == folded for author in self.settings.allowed_authors)

    def _publish(self, number: int, body: str) -> None:
        clean = sanitize_secret(body, self.settings.token)
        self._request(
            "POST",
            f"/repos/{self.settings.full_name}/issues/{number}/comments",
            json_body={"body": clean if clean.endswith("\n") else f"{clean}\n"},
        )

    def _pages(self, path: str, params: dict[str, str]) -> list[dict[str, object]]:
        found: list[dict[str, object]] = []
        page = 1
        while page <= 10:
            current = dict(params)
            current["page"] = str(page)
            response = self._request("GET", path, params=current)
            try:
                payload = response.json()
            except ValueError as exc:
                detail = sanitize_secret(str(exc), self.settings.token)
                raise GitHubBridgeError(detail, transient=False) from None
            rows = _rows(payload)
            found.extend(rows)
            if len(rows) < PAGE_SIZE:
                return found
            page += 1
        return found

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, str] | None = None,
    ) -> httpx.Response:
        headers = dict(_HEADERS)
        headers["Authorization"] = f"Bearer {self.settings.token}"
        try:
            response = self._client.request(
                method,
                path,
                params=params,
                json=json_body,
                headers=headers,
                timeout=httpx.Timeout(30.0),
            )
        except httpx.HTTPError as exc:
            raise GitHubBridgeError(
                sanitize_secret(str(exc), self.settings.token),
                transient=True,
            ) from None
        if response.status_code >= 500:
            detail = sanitize_secret(response.text, self.settings.token)
            raise GitHubBridgeError(f"github {response.status_code}: {detail}", transient=True)
        if response.status_code >= 400:
            detail = sanitize_secret(response.text, self.settings.token)
            raise GitHubBridgeError(f"github {response.status_code}: {detail}", transient=False)
        return response


def _parse(text: str) -> tuple[str, str] | None:
    raw = text.strip()
    if not raw.startswith("/"):
        return None
    head, _, rest = raw.partition(" ")
    command = head.casefold()
    if command not in _COMMANDS:
        return None
    return command, rest.strip()


def _login(node: dict[str, object]) -> str:
    user = node.get("user")
    if not isinstance(user, dict):
        return ""
    login = user.get("login")
    return login if isinstance(login, str) else ""


def _text(node: dict[str, object]) -> str:
    body = node.get("body")
    return body if isinstance(body, str) else ""


def _rows(payload: object) -> list[dict[str, object]]:
    if not isinstance(payload, list):
        raise GitHubBridgeError("respuesta de github inesperada", transient=False)
    rows: list[dict[str, object]] = []
    for item in payload:
        if isinstance(item, dict):
            rows.append({str(key): value for key, value in item.items()})
    return rows
