"""Memoria durable: redacción, SQLite FTS5 y ledger."""

from __future__ import annotations

from obsidian_okf_assistant.memory.engine import MemoryEngine as MemoryEngine
from obsidian_okf_assistant.memory.errors import LedgerIntegrityError as LedgerIntegrityError
from obsidian_okf_assistant.memory.errors import MemoryError as MemoryError
from obsidian_okf_assistant.memory.errors import MemoryPersistenceError as MemoryPersistenceError
from obsidian_okf_assistant.memory.errors import RedactionError as RedactionError
from obsidian_okf_assistant.memory.models import EvidenceRef as EvidenceRef
from obsidian_okf_assistant.memory.models import MemoryQuery as MemoryQuery
from obsidian_okf_assistant.memory.models import MemoryQueryResult as MemoryQueryResult
from obsidian_okf_assistant.memory.models import OperationalEvent as OperationalEvent
from obsidian_okf_assistant.memory.models import OperationalEventType as OperationalEventType
from obsidian_okf_assistant.memory.models import PruningReport as PruningReport
from obsidian_okf_assistant.memory.models import SemanticCategory as SemanticCategory
from obsidian_okf_assistant.memory.models import SemanticRecord as SemanticRecord
from obsidian_okf_assistant.memory.models import StoredPassage as StoredPassage
from obsidian_okf_assistant.memory.models import SyncReport as SyncReport
from obsidian_okf_assistant.memory.redaction import redact_and_truncate as redact_and_truncate
from obsidian_okf_assistant.memory.redaction import redact_secrets as redact_secrets
from obsidian_okf_assistant.memory.store import SQLiteMemoryStore as SQLiteMemoryStore
from obsidian_okf_assistant.memory.vault_sync import rebuild_projection as rebuild_projection
from obsidian_okf_assistant.memory.vault_sync import sync_vault as sync_vault

__all__ = [
    "EvidenceRef",
    "LedgerIntegrityError",
    "MemoryEngine",
    "MemoryError",
    "MemoryPersistenceError",
    "MemoryQuery",
    "MemoryQueryResult",
    "OperationalEvent",
    "OperationalEventType",
    "PruningReport",
    "RedactionError",
    "SQLiteMemoryStore",
    "SemanticCategory",
    "SemanticRecord",
    "StoredPassage",
    "SyncReport",
    "rebuild_projection",
    "redact_and_truncate",
    "redact_secrets",
    "sync_vault",
]
