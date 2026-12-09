"""Carga de skills en tres niveles, con catálogo estable para el prompt."""

from __future__ import annotations

import re
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict

from obsidian_okf_assistant.agent.errors import SkillLoadError

_KEBAB = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_FRONTMATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)


class SkillDocument(BaseModel):
    """Skill descubierta. El nivel 2 es el cuerpo, sin el frontmatter."""

    model_config = ConfigDict(frozen=True)

    name: str
    description: str
    version: str
    body: str


class SkillsLoader:
    """Lee ``skills/<name>/SKILL.md`` sin seguir paths que salgan de esa carpeta."""

    def __init__(self, skills_root: Path) -> None:
        self.skills_root = skills_root

    def render_level1_catalog(self) -> str:
        """Solo ``name`` y ``description``, orden alfabético, sin timestamps."""
        lines = [
            f"- {skill.name}: {_one_line(skill.description)}"
            for skill in self._documents()
        ]
        return "\n".join(lines)

    def load_level2(self, name: str) -> SkillDocument:
        """Cuerpo de ``SKILL.md`` bajo demanda."""
        return self._load(name)

    def load_level3_resource(self, name: str, relative_path: str) -> str:
        """Lee un recurso solo si está adentro de la skill y citado en ``SKILL.md``."""
        document = self._load(name)
        skill_dir = self._skill_dir(name)
        if any(part == ".." for part in Path(relative_path).parts):
            raise SkillLoadError(f"path fuera de la skill: {relative_path}")
        candidate = (skill_dir / relative_path).resolve()
        try:
            relative = candidate.relative_to(skill_dir.resolve())
        except ValueError as exc:
            raise SkillLoadError(f"path fuera de la skill: {relative_path}") from exc
        if not candidate.is_file():
            raise SkillLoadError(f"no existe el recurso {relative.as_posix()}")
        pointer = relative.as_posix()
        if pointer not in document.body and candidate.name not in document.body:
            raise SkillLoadError(f"{pointer} no está referenciado en SKILL.md")
        return candidate.read_text(encoding="utf-8")

    def _documents(self) -> tuple[SkillDocument, ...]:
        if not self.skills_root.is_dir():
            return ()
        documents = [self._load(path.name) for path in sorted(self.skills_root.iterdir()) if path.is_dir()]
        return tuple(sorted(documents, key=lambda item: item.name))

    def _load(self, name: str) -> SkillDocument:
        if _KEBAB.fullmatch(name) is None:
            raise SkillLoadError(f"{name} no es kebab-case")
        skill_md = self._skill_dir(name) / "SKILL.md"
        if not skill_md.is_file():
            raise SkillLoadError(f"{name} no tiene SKILL.md")
        text = skill_md.read_text(encoding="utf-8")
        metadata, body = _frontmatter(text, name)
        skill_name = metadata.get("name")
        if not isinstance(skill_name, str) or skill_name != name:
            raise SkillLoadError(f"name no coincide con el directorio {name}")
        description = metadata.get("description")
        if not isinstance(description, str) or description.strip() == "":
            raise SkillLoadError(f"{name} no tiene description")
        version = _version(metadata.get("metadata"), name)
        return SkillDocument(
            name=name,
            description=description.strip(),
            version=version,
            body=body,
        )

    def _skill_dir(self, name: str) -> Path:
        return self.skills_root / name


def _one_line(description: str) -> str:
    return " ".join(description.split())


def _frontmatter(text: str, name: str) -> tuple[dict[str, object], str]:
    match = _FRONTMATTER.match(text)
    if match is None:
        raise SkillLoadError(f"{name} no tiene frontmatter")
    try:
        loaded: object = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        raise SkillLoadError(f"frontmatter inválido en {name}") from exc
    if not isinstance(loaded, dict):
        raise SkillLoadError(f"frontmatter inválido en {name}")
    parsed: dict[str, object] = {}
    for key, value in loaded.items():
        if not isinstance(key, str):
            raise SkillLoadError(f"clave inválida en {name}")
        parsed[key] = value
    return parsed, text[match.end() :]


def _version(metadata: object, name: str) -> str:
    if not isinstance(metadata, dict):
        raise SkillLoadError(f"{name} no tiene metadata.version")
    version = metadata.get("version")
    if not isinstance(version, str) or version.strip() == "":
        raise SkillLoadError(f"{name} no tiene metadata.version")
    return version
