"""Verifica skills de agentskills.io: frontmatter coherente y sin archivos de Nivel 3 huérfanos."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import yaml

_KEBAB = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_FRONTMATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)
_ROOT = Path(__file__).resolve().parents[1]
_SKILLS_DIR = _ROOT / "skills"


def main() -> int:
    if not _SKILLS_DIR.is_dir():
        print(f"ERROR: no existe el directorio {_SKILLS_DIR}", file=sys.stderr)
        return 1

    skill_dirs = sorted(path for path in _SKILLS_DIR.iterdir() if path.is_dir())
    errors: list[str] = []
    for skill_dir in skill_dirs:
        errors.extend(_check_skill(skill_dir))

    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        return 1

    print(f"OK: {len(skill_dirs)} skill(s) sin archivos huérfanos")
    return 0


def _check_skill(skill_dir: Path) -> list[str]:
    errors: list[str] = []
    label = f"skills/{skill_dir.name}"
    if _KEBAB.fullmatch(skill_dir.name) is None:
        errors.append(f"{label}: el directorio no es kebab-case")

    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        errors.append(f"{label}: falta SKILL.md")
        return errors

    try:
        text = skill_md.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        errors.append(f"{label}: SKILL.md no es UTF-8: {exc}")
        return errors

    data, frontmatter_error = _parse_frontmatter(text)
    if frontmatter_error is not None or data is None:
        detail = frontmatter_error or "frontmatter YAML inválido"
        errors.append(f"{label}: {detail}")
    else:
        errors.extend(_check_name(label, skill_dir.name, data))
        errors.extend(_check_version(label, data))

    errors.extend(_check_orphans(label, skill_dir, skill_md, text))
    return errors


def _parse_frontmatter(text: str) -> tuple[dict[str, object] | None, str | None]:
    match = _FRONTMATTER.match(text)
    if match is None:
        return None, "frontmatter YAML ausente o sin cierre"
    try:
        loaded: object = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        return None, f"frontmatter YAML inválido: {exc}"
    if not isinstance(loaded, dict):
        return None, "frontmatter YAML no es un mapping"
    parsed: dict[str, object] = {}
    for key, value in loaded.items():
        if not isinstance(key, str):
            return None, "frontmatter YAML tiene una clave que no es string"
        parsed[key] = value
    return parsed, None


def _check_name(label: str, folder: str, data: dict[str, object]) -> list[str]:
    name = data.get("name")
    if not isinstance(name, str) or name == "":
        return [f"{label}: el campo name es obligatorio y debe ser string"]
    if name != folder:
        return [f"{label}: name={name!r} no coincide con el directorio"]
    return []


def _check_version(label: str, data: dict[str, object]) -> list[str]:
    metadata = data.get("metadata")
    if not isinstance(metadata, dict):
        return [f"{label}: falta metadata.version"]
    version = metadata.get("version")
    if not isinstance(version, str) or version.strip() == "":
        return [f"{label}: falta metadata.version"]
    return []


def _check_orphans(label: str, skill_dir: Path, skill_md: Path, text: str) -> list[str]:
    errors: list[str] = []
    root_skill = skill_md.resolve()
    for path in sorted(skill_dir.rglob("*")):
        if not path.is_file() or path.resolve() == root_skill:
            continue
        relative = path.relative_to(skill_dir).as_posix()
        if relative in text or path.name in text:
            continue
        errors.append(f"{label}: archivo huérfano no referenciado en SKILL.md: {relative}")
    return errors


if __name__ == "__main__":
    raise SystemExit(main())
