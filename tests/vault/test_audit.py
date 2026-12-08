"""T3: audit_unlinked resuelve links de forma estricta y no muta el vault."""

from __future__ import annotations

from pathlib import Path

from obsidian_okf_assistant.vault.audit import audit_unlinked


def _note(root: Path, relative: str, body: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def test_unlinked_notes_are_sorted_and_files_stay_put(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _note(vault, "b.md", "sola\n")
    _note(vault, "a.md", "sola\n")
    before = _snapshot(vault)
    assert audit_unlinked(vault) == ("a.md", "b.md")
    assert _snapshot(vault) == before


def test_outbound_wikilink_and_inbound_remove_both(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _note(vault, "b.md", "destino\n")
    _note(vault, "a.md", "ver [[b]]\n")
    assert audit_unlinked(vault) == ()


def test_embed_counts_as_outbound(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _note(vault, "b.md", "destino\n")
    _note(vault, "a.md", "embed ![[b]]\n")
    assert audit_unlinked(vault) == ()


def test_ambiguous_wikilink_is_outbound_but_not_inbound(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _note(vault, "one/note.md", "sola\n")
    _note(vault, "two/note.md", "sola\n")
    _note(vault, "c.md", "ver [[note]]\n")
    assert audit_unlinked(vault) == ("one/note.md", "two/note.md")


def test_path_qualified_wikilink_does_not_use_stem(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _note(vault, "projects/beta.md", "destino\n")
    _note(vault, "other/beta.md", "sola\n")
    _note(vault, "src.md", "ver [[projects/beta]]\n")
    assert audit_unlinked(vault) == ("other/beta.md",)


def test_stem_match_is_exact_not_a_substring(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _note(vault, "alphabet.md", "sola\n")
    _note(vault, "src.md", "ver [[alpha]]\n")
    assert audit_unlinked(vault) == ("alphabet.md",)


def test_relative_markdown_link_resolves_inside_the_vault(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _note(vault, "b.md", "destino\n")
    _note(vault, "sub/a.md", "ver [b](../b.md)\n")
    assert audit_unlinked(vault) == ()


def test_external_markdown_link_does_not_count_as_outbound(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _note(vault, "web.md", "ver [w](https://example.com/a.md)\n")
    assert audit_unlinked(vault) == ("web.md",)


def test_hidden_segments_are_ignored(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _note(vault, "visible.md", "sola\n")
    _note(vault, ".obsidian/secret.md", "sola\n")
    _note(vault, ".trash/old.md", "sola\n")
    _note(vault, ".git/note.md", "sola\n")
    _note(vault, ".assistant/cache.md", "sola\n")
    _note(vault, "notes/.secret/a.md", "sola\n")
    before = _snapshot(vault)
    assert audit_unlinked(vault) == ("visible.md",)
    assert _snapshot(vault) == before


def test_markdown_link_that_leaves_the_vault_is_only_outbound(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _note(vault, "a.md", "ver [x](../fuera.md)\n")
    assert audit_unlinked(vault) == ()


def test_non_note_markdown_link_and_blank_wikilink(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _note(vault, "blank.md", "ver [[   ]]\n")
    _note(vault, "text.md", "ver [readme](readme.txt)\n")
    _note(vault, "dot.md", "ver [x](.hidden/a.md)\n")
    _note(vault, "b.md", "destino\n")
    _note(vault, "rel.md", "ver [b](./b.md)\n")
    result = audit_unlinked(vault)
    assert "text.md" in result
    assert "blank.md" not in result
    assert "dot.md" not in result
    assert "rel.md" not in result
    assert "b.md" not in result


def test_symlink_note_outside_the_vault_is_skipped(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    outside = tmp_path / "out.md"
    outside.write_text("sola\n", encoding="utf-8")
    (vault / "link.md").symlink_to(outside)
    _note(vault, "visible.md", "sola\n")
    assert audit_unlinked(vault) == ("visible.md",)


def test_unreadable_note_is_skipped(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _note(vault, "plain.md", "sola\n")
    binary = vault / "bin.md"
    binary.write_bytes(b"\xff\xfe")
    assert audit_unlinked(vault) == ("plain.md",)
    assert binary.read_bytes() == b"\xff\xfe"
