"""M2-T3: indexación determinista, idempotencia, edición, renombre y borrado."""

from __future__ import annotations

from pathlib import Path

from obsidian_okf_assistant.memory.store import SQLiteMemoryStore
from obsidian_okf_assistant.memory.vault_sync import rebuild_projection, sync_vault
from obsidian_okf_assistant.vault.repository import VaultRepository

_FIRST = """---
type: project
tags:
  - alpha
---

# Titulo

El detalle zxqdetalle77 vive solo en el cuerpo.
"""

_SECOND = """---
type: note
---

Ver [[primera]]
"""


def _world(tmp_path: Path) -> tuple[VaultRepository, Path, SQLiteMemoryStore]:
    vault = tmp_path / "vault"
    assistant = tmp_path / ".assistant"
    vault.mkdir()
    (vault / "primera.md").write_text(_FIRST, encoding="utf-8")
    (vault / "segunda.md").write_text(_SECOND, encoding="utf-8")
    return VaultRepository(vault, assistant), vault, SQLiteMemoryStore(assistant / "memory.sqlite3")


def _snapshot(vault: Path) -> dict[str, bytes]:
    return {
        path.relative_to(vault).as_posix(): path.read_bytes()
        for path in vault.rglob("*.md")
        if path.is_file()
    }


def test_first_sync_is_deterministic_and_second_is_unchanged(tmp_path: Path) -> None:
    repo, vault, store = _world(tmp_path)
    before = _snapshot(vault)
    first = sync_vault(store, repo)
    assert first.added == 2
    assert first.updated == 0
    assert first.deleted == 0
    assert _snapshot(vault) == before
    facts = store.list_facts("vault")
    assert any(item.relation == "HAS_TYPE" and item.tail_entity == "project" for item in facts)
    assert any(item.relation == "TAGGED_WITH" and item.tail_entity == "alpha" for item in facts)
    assert any(item.relation == "LINKS_TO" and item.tail_entity == "primera" for item in facts)
    assert any(item.scope == "personal" for item in store.list_passages("vault"))
    second = sync_vault(store, repo)
    assert second.added == 0
    assert second.updated == 0
    assert second.deleted == 0
    assert second.unchanged == 2
    store.close()


def test_edit_rename_and_delete_leave_no_orphans(tmp_path: Path) -> None:
    repo, vault, store = _world(tmp_path)
    sync_vault(store, repo)
    target = vault / "primera.md"
    target.write_text(_FIRST.replace("zxqdetalle77", "zxqdetalle88"), encoding="utf-8")
    edited = sync_vault(store, repo)
    assert edited.updated == 1
    assert edited.added == 0
    assert edited.deleted == 0
    assert "zxqdetalle88" in " ".join(item.text for item in store.list_passages("vault"))
    assert "zxqdetalle77" not in " ".join(item.text for item in store.list_passages("vault"))

    (vault / "segunda.md").rename(vault / "movida.md")
    renamed = sync_vault(store, repo)
    assert renamed.deleted == 1
    assert renamed.added == 1
    paths = {item.source_path for item in store.list_passages("vault")}
    assert "segunda.md" not in paths
    assert "movida.md" in paths
    _assert_no_orphans(store)

    (vault / "movida.md").unlink()
    removed = sync_vault(store, repo)
    assert removed.deleted == 1
    paths = {item.source_path for item in store.list_passages("vault")}
    assert "movida.md" not in paths
    _assert_no_orphans(store)
    store.close()


def _assert_no_orphans(store: SQLiteMemoryStore) -> None:
    view = rebuild_projection(store, "vault")
    passages = set(view.memory.passages)
    for fact in view.memory.facts.values():
        for passage_id in fact.passage_ids:
            assert passage_id in passages
        source = str(fact.metadata.get("source_path", ""))
        assert source not in {"segunda.md", "movida.md"} or source in {
            item.source_path for item in store.list_passages("vault")
        }
    for passage in view.memory.passages.values():
        source = str(passage.metadata.get("source_path", ""))
        assert source in {item.source_path for item in store.list_passages("vault")}
