"""M2-T4: la fachada sobrevive al reinicio y expande la evidencia."""

from __future__ import annotations

from pathlib import Path

from memgraphrag_core.domain.models import GlobalMemoryState

from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.memory.models import MemoryQuery
from obsidian_okf_assistant.vault.repository import VaultRepository


def test_reopen_keeps_memory_and_expands_evidence(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    assistant = tmp_path / ".assistant"
    vault.mkdir()
    (vault / "nota.md").write_text(
        "---\ntype: note\n---\n\nTexto estable para la evidencia.\n",
        encoding="utf-8",
    )
    db = assistant / "memory.sqlite3"
    repo = VaultRepository(vault, assistant)
    with MemoryEngine.open(db, repo) as engine:
        report = engine.sync_vault()
        assert report.added == 1
        assert engine.vault_memory is not engine.session_memory
        assert isinstance(engine.vault_memory, GlobalMemoryState)
        assert engine.vault_memory.tau == 1
        assert engine.session_memory.tau == 1
        fact_id = engine.store.list_facts("vault")[0].fact_id
        evidence = engine.expand_evidence(fact_id)
        assert "Texto estable" in evidence
    again = MemoryEngine.open(db, repo)
    try:
        result = again.query(MemoryQuery(text="evidencia", scopes=("personal",)))
        assert any("Texto estable" in item.text for item in result.passages)
        assert "Texto estable" in again.expand_evidence(fact_id)
        assert again.verify_ledger_integrity() is True
    finally:
        again.close()
