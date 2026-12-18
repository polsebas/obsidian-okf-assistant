"""Fachada de la memoria: sync, ledger, consulta y evidencia."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Self

from memgraphrag_core.domain.models import GlobalMemoryState

from obsidian_okf_assistant.memory.errors import MemoryError
from obsidian_okf_assistant.memory.models import (
    MemoryQuery,
    MemoryQueryResult,
    Namespace,
    OperationalEvent,
    OperationalEventType,
    SemanticRecord,
    SyncReport,
)
from obsidian_okf_assistant.memory.retriever import query_memory
from obsidian_okf_assistant.memory.store import SQLiteMemoryStore
from obsidian_okf_assistant.memory.vault_sync import rebuild_projection, sync_vault
from obsidian_okf_assistant.vault.repository import VaultRepository


class MemoryEngine:
    """Abre un SQLite y reconstruye las dos memorias aisladas."""

    def __init__(
        self,
        store: SQLiteMemoryStore,
        vault_repo: VaultRepository | None = None,
    ) -> None:
        self.store = store
        self.vault_repo = vault_repo
        self._vault = rebuild_projection(store, "vault")
        self._session = rebuild_projection(store, "session")

    @classmethod
    def open(
        cls,
        path: Path,
        vault_repo: VaultRepository | None = None,
    ) -> MemoryEngine:
        return cls(SQLiteMemoryStore(path), vault_repo)

    def close(self) -> None:
        self.store.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    @property
    def vault_memory(self) -> GlobalMemoryState:
        return self._vault.memory

    @property
    def session_memory(self) -> GlobalMemoryState:
        return self._session.memory

    def sync_vault(self) -> SyncReport:
        if self.vault_repo is None:
            raise MemoryError("sync_vault necesita un VaultRepository")
        report = sync_vault(self.store, self.vault_repo)
        self._vault = rebuild_projection(self.store, "vault")
        return report

    def rename_session_scope(self, old_scope: str, new_scope: str) -> int:
        changed = self.store.rename_session_scope(old_scope, new_scope)
        if changed:
            self._replace("session")
        return changed

    def record_semantic(self, record: SemanticRecord) -> SemanticRecord:
        stored = self.store.upsert_fact(record)
        self._replace(record.namespace)
        return stored

    def record_tool_event(
        self,
        *,
        namespace: Namespace,
        event_type: OperationalEventType,
        text: str,
        created_at: datetime | None = None,
        ttl_seconds: int | None = None,
    ) -> OperationalEvent:
        return self.store.append_event(
            namespace=namespace,
            event_type=event_type,
            text=text,
            created_at=created_at or datetime.now(UTC),
            ttl_seconds=ttl_seconds,
        )

    def query(self, request: MemoryQuery) -> MemoryQueryResult:
        return query_memory(self.store, self._vault, self._session, request)

    def expand_evidence(self, fact_id: str) -> str:
        for projection in (self._vault, self._session):
            try:
                return str(projection.memory.expand_fact_evidence(fact_id))
            except KeyError:
                continue
        raise MemoryError(f"no hay evidencia para {fact_id}")

    def verify_ledger_integrity(self) -> bool:
        return self.store.verify_ledger_integrity()

    def _replace(self, namespace: Namespace) -> None:
        rebuilt = rebuild_projection(self.store, namespace)
        if namespace == "vault":
            self._vault = rebuilt
        else:
            self._session = rebuilt
