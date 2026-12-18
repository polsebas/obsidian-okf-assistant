"""Catálogo del esquema y el índice de cada área. Sin red."""

from __future__ import annotations

from pathlib import Path

from obsidian_okf_assistant.agent.onboarding import (
    SchemaArea,
    SchemaDraft,
    compile_onboarding_bundle,
)
from obsidian_okf_assistant.agent.schema_catalog import (
    SchemaCatalog,
    materialize_area_scaffolding,
    refresh_area_index,
    safe_folder_name,
)
from obsidian_okf_assistant.vault.audit import audit_unlinked
from obsidian_okf_assistant.vault.validate import ValidationEngine


def test_load_reads_generated_and_hand_edited_schema(tmp_path: Path) -> None:
    assert SchemaCatalog.load(tmp_path).areas == ()
    bundle = compile_onboarding_bundle(
        SchemaDraft(
            areas=(
                SchemaArea(id="trabajo", label="Trabajo", tags=("desarrollo",)),
                SchemaArea(id="personal", label="Personal", tags=("casa",)),
            )
        )
    )
    meta = tmp_path / "_meta"
    meta.mkdir()
    (meta / "schema.md").write_text(bundle.schema_markdown, encoding="utf-8")
    loaded = SchemaCatalog.load(tmp_path)
    assert [area.id for area in loaded.areas] == ["trabajo", "personal"]
    assert loaded.areas[0].folder_name == "Trabajo"
    assert "desarrollo" in loaded.all_tags
    (meta / "schema.md").write_text(
        "---\ntype: index\ntitle: Esquema\ntags:\n  - extra\n---\n\n"
        "nota suelta\n\n## Mi área\n- #casa\n#familia\n\n## Relaciones\n#casa se relaciona con [[familia]].\n",
        encoding="utf-8",
    )
    edited = SchemaCatalog.load(tmp_path)
    assert edited.areas[0].label == "Mi área"
    assert edited.areas[0].tags == ("casa", "familia")
    assert "extra" in edited.all_tags
    assert edited.area_by_id("relaciones") is None
    assert safe_folder_name("Trabajo/../#x", "area") == "Trabajo x"


def test_materialize_and_refresh_keep_manual_text(tmp_path: Path) -> None:
    meta = tmp_path / "_meta"
    meta.mkdir()
    (meta / "schema.md").write_text(
        "---\ntype: index\ntags: [desarrollo]\n---\n\n## Trabajo\n#desarrollo\n\n[[Trabajo/_index]]\n",
        encoding="utf-8",
    )
    catalog = SchemaCatalog.load(tmp_path)
    created = materialize_area_scaffolding(tmp_path, catalog)
    assert "Trabajo/" in created
    assert "Trabajo/_index.md" in created
    index = tmp_path / "Trabajo" / "_index.md"
    index.write_text(
        index.read_text(encoding="utf-8").replace(
            "<!-- assistant:index:start -->",
            "enlace manual [[manual|Manual]]\n\n<!-- assistant:index:start -->\nviejo",
        ),
        encoding="utf-8",
    )
    assert materialize_area_scaffolding(tmp_path, catalog) == ()
    note = tmp_path / "Trabajo" / "Notas"
    note.mkdir()
    (note / "idea.md").write_text(
        "---\ntype: note\ntitle: Idea\n---\n\n# Idea\n\ntexto\n",
        encoding="utf-8",
    )
    assert refresh_area_index(tmp_path, catalog.areas[0]) is True
    text = index.read_text(encoding="utf-8")
    assert "enlace manual [[manual|Manual]]" in text
    assert "viejo" not in text
    assert "[[Trabajo/Notas/idea|Idea]]" in text
    assert ValidationEngine().validate_file(tmp_path, Path("Trabajo/_index.md")).valid
    assert audit_unlinked(tmp_path) == ()
    assert not (tmp_path / ".assistant" / "backups").exists()
    assert refresh_area_index(tmp_path, catalog.areas[0]) is False


def test_catalog_tolerates_collisions_and_a_hand_index(tmp_path: Path) -> None:
    assert safe_folder_name("...", "respaldo") == "respaldo"
    assert safe_folder_name(".oculto", "area") == "oculto"
    meta = tmp_path / "_meta"
    meta.mkdir()
    (meta / "schema.md").write_text(
        "---\n: [\n---\n\n## Trabajo\n#casa\n#casa\n- no-es-tag\n## Trabajo\n#otro\n## ###\n",
        encoding="utf-8",
    )
    catalog = SchemaCatalog.load(tmp_path)
    assert [area.id for area in catalog.areas] == ["trabajo", "trabajo-2"]
    assert catalog.areas[0].tags == ("casa",)
    assert catalog.areas[1].folder_name == "Trabajo 2"
    assert catalog.area_for_path("Trabajo/Notas/a.md") == catalog.areas[0]
    assert refresh_area_index(tmp_path, catalog.areas[0]) is False
    folder = tmp_path / "Trabajo"
    folder.mkdir()
    (folder / "_index.md").write_text(
        "---\ntype: index\ntitle: Trabajo\nscope: trabajo\n---\n\ntexto previo\n",
        encoding="utf-8",
    )
    (folder / "suelta.md").write_text("# Sin front\n", encoding="utf-8")
    assert refresh_area_index(tmp_path, catalog.areas[0]) is True
    text = (folder / "_index.md").read_text(encoding="utf-8")
    assert text.startswith("---\ntype: index")
    assert "texto previo" in text
    assert "[[Trabajo/suelta|Sin front]]" in text
    assert "<!-- assistant:index:start -->" in text
