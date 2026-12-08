# Plan — Módulo 1 `okf-vault`

Spec: [`specs/SPEC-okf-vault.md`](../specs/SPEC-okf-vault.md). Checklist: [`tasks/todo.md`](todo.md).

Cuatro tareas, en este orden, cada una en su PR. Todas pertenecen a `okf-vault`. No se abre la tarea siguiente con la anterior en rojo.

```text
T1 Modelos y fixtures
  → T2 Parser y chunking
    → T3 Validator y audit
      → T4 Writer atómico y VaultRepository
```

## Decisiones que las tareas tienen que respetar

- `concept_id`: path relativo POSIX sin `.md` y sin prefijo (`projects/alpha`, `Inbox/idea-rapida`). Un renombre lo cambia. `memory-engine` sincroniza por hash. El frontmatter del usuario no recibe un UUID.
- `chunk_id`: `f"{concept_id}#{heading_slug}@{sha256_8}"` sobre el texto normalizado. Sin ordinal. Sufijo `-2`, `-3` solo en duplicados exactos bajo el mismo encabezado.
- Nota sin frontmatter: se lee, `type="note"`, `WARNING` `MISSING_FRONTMATTER`. El archivo no se toca.
- `delete`: backup verificado en `.assistant/backups/{command_id}/` y movimiento a `.trash/<source_path>` del vault.
- Concurrencia optimista: en `WriteRequest`, `None` afirma creación y un hash afirma los bytes actuales. En `DeleteRequest`, `None` solo exige que el archivo exista y un hash afirma los bytes actuales. Si no cierra, `VaultConflictError` y el disco no se toca. `preview_write` calcula `WritePreview` sin mutar.
- Todo escaneo del vault ignora los segmentos de path que empiezan con `.` (`.obsidian/`, `.trash/`, `.assistant/`, `.git/`, etc.).

## Fuera de este módulo

- Reconciliar un renombre contra el índice de memoria. `okf-vault` solo publica el `concept_id` nuevo.
- Tool Gateway, PEP/PDP y la compuerta `PREPARED → APPROVED → DISPATCHED`. `delete` recibe el `command_id`; no lo inventa.
- CLI, Telegram, GitHub Issues, plugin de Obsidian, Ollama, Agno.
- Git dentro del vault. Dependencias nuevas.

## Cierre del módulo

T4 verde, más `uv run ruff check`, `uv run mypy --strict src`, `uv run pytest` y `uv run python scripts/check_orphan_skills.py`. Los criterios de éxito de la spec quedan cubiertos por los tests de T2, T3 y T4.
