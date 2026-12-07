# obsidian-okf-assistant

Template de asistente personal multi-tarea para Obsidian. Corre embebido y portable, sobre Agno, Ollama, OKF y MemGraphRAG. El vault del usuario no se versiona y no se inicializa con Git.

Este repositorio es el bootstrap del entorno: reglas de Cursor, contratos de Spec-Driven Development, esqueleto del paquete, plantilla de Agent Skills y CI. La lógica de cada módulo entra después, con una spec aprobada en `specs/` y una tarea explícita en `tasks/`.

El orden de construcción está en [`CAPABILITY_MAP.md`](CAPABILITY_MAP.md). El primer módulo es `okf-vault` ([`specs/SPEC-okf-vault.md`](specs/SPEC-okf-vault.md)).

## Desarrollo

Hace falta Python 3.11+ y [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run ruff check src tests scripts
uv run mypy --strict src
uv run pytest
uv run python scripts/check_orphan_skills.py
```

Copiar `.env.example` a `.env` para el vault local, el directorio de datos y los modelos de Ollama. `.env` no se commitea.

Las skills viven en `skills/<nombre>/SKILL.md`. `scripts/check_orphan_skills.py` exige que el directorio sea `kebab-case`, que coincida con `name`, que exista `metadata.version`, y que todo archivo extra de la skill esté referenciado en su `SKILL.md`.

## Límites

- Las garantías de seguridad y de negocio van en código (Tool Gateway, PEP/PDP, ValidationEngine), no solo en el prompt.
- Toda mutación fuera de `Inbox/` o sobre una nota existente sigue `PREPARED → APPROVED → DISPATCHED`.
- No se ejecutan comandos `git` dentro del vault.
- No se agregan `torch`, `sentence-transformers` ni `chromadb`.
