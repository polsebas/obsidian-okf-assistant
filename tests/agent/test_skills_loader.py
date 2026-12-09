"""M3-T2: catálogo estable y recursos que no salen de la skill."""

from __future__ import annotations

from pathlib import Path

import pytest

from obsidian_okf_assistant.agent.errors import SkillLoadError
from obsidian_okf_assistant.agent.skills_loader import SkillsLoader

_ALPHA = """---
name: alpha-skill
description: Primera skill de captura.
metadata:
  version: "0.1.0"
---

Cuerpo alpha.

Ver notes/extra.md
"""

_ZEBRA = """---
name: zebra-skill
description: |
  Segunda
  skill.
metadata:
  version: "0.2.0"
---

Cuerpo zebra.
"""


def _write(root: Path, name: str, text: str) -> Path:
    folder = root / name
    folder.mkdir(parents=True)
    skill = folder / "SKILL.md"
    skill.write_text(text, encoding="utf-8")
    return folder


def test_level1_is_alphabetical_and_has_no_clock(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    _write(root, "zebra-skill", _ZEBRA)
    _write(root, "alpha-skill", _ALPHA)
    catalog = SkillsLoader(root).render_level1_catalog()
    assert catalog.index("alpha-skill") < catalog.index("zebra-skill")
    assert catalog == "- alpha-skill: Primera skill de captura.\n- zebra-skill: Segunda skill."
    assert "0.1.0" not in catalog


def test_level2_returns_the_body(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    _write(root, "alpha-skill", _ALPHA)
    document = SkillsLoader(root).load_level2("alpha-skill")
    assert document.version == "0.1.0"
    assert document.body.strip().startswith("Cuerpo alpha.")


def test_level3_reads_a_referenced_file_and_blocks_escape(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    folder = _write(root, "alpha-skill", _ALPHA)
    notes = folder / "notes"
    notes.mkdir()
    (notes / "extra.md").write_text("detalle\n", encoding="utf-8")
    (folder / "suelto.md").write_text("no citado\n", encoding="utf-8")
    loader = SkillsLoader(root)
    assert loader.load_level3_resource("alpha-skill", "notes/extra.md") == "detalle\n"
    with pytest.raises(SkillLoadError):
        loader.load_level3_resource("alpha-skill", "suelto.md")
    with pytest.raises(SkillLoadError):
        loader.load_level3_resource("alpha-skill", "../fuera.md")
    outside = tmp_path / "secreto.txt"
    outside.write_text("no\n", encoding="utf-8")
    (folder / "enlace.txt").symlink_to(outside)
    leaked = _ALPHA.replace("Ver notes/extra.md", "Ver notes/extra.md y enlace.txt")
    (folder / "SKILL.md").write_text(leaked, encoding="utf-8")
    with pytest.raises(SkillLoadError):
        loader.load_level3_resource("alpha-skill", "enlace.txt")


def test_invalid_skill_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    folder = root / "NoEsKebab"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: NoEsKebab\n---\n", encoding="utf-8")
    with pytest.raises(SkillLoadError):
        SkillsLoader(root).render_level1_catalog()
