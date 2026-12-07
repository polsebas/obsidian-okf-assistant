# SPEC-okf-vault

Estado: aprobada como contrato del Módulo 1. Este bootstrap no implementa la lógica. Hace falta una tarea explícita en `tasks/` antes de escribir código de producción.

## Objective

Capa determinista del vault OKF, embebida y sin red. Responsabilidades:

- Parsear Markdown con frontmatter YAML y aceptar `type` o `tipo`.
- Extraer links Markdown `[texto](destino.md)` y wikilinks `[[...]]` (incluido el alias `[[destino|alias]]`, el ancla `[[destino#encabezado]]` y el embed `![[...]]`).
- Validar cada nota con `ValidationEngine` antes de aceptar una mutación.
- Persistir con escritura atómica, diff unificado y backup en `.assistant/backups/`.
- Emitir `ConceptChunk` con `concept_id` y `chunk_id` estables.
- Auditar notas `unlinked` sin modificar el vault.

El módulo no llama a un LLM, no indexa memoria y no abre canales.

## Tech Stack

- Python `>=3.11`.
- Pydantic `>=2.7,<3` para modelos de dominio congelados.
- `python-frontmatter` y `PyYAML` para el frontmatter.
- Biblioteca estándar para IO atómico (`tempfile`, `os.fsync`, `os.replace`) y para `sha256`.
- Pytest sobre un vault temporal. Sin red y sin Git dentro del vault.
- Fuera de este módulo: `torch`, `sentence-transformers`, `chromadb` (con o sin ONNX), Agno, Ollama y cualquier base vectorial.

## Commands

Puertas de calidad del repo (ya exigibles):

```bash
uv run ruff check
uv run mypy --strict src
uv run pytest
uv run python scripts/check_orphan_skills.py
```

API pública a implementar en `obsidian_okf_assistant.vault` cuando exista la tarea. No es un CLI: el canal de comandos es `cli-channel`.

- `parse_note(vault_root: Path, relative_path: Path) -> Note`
- `ValidationEngine.validate(note: Note) -> ValidationResult`
- `write_note_atomic(request: WriteRequest) -> WriteResult`
- `build_chunks(note: Note) -> tuple[ConceptChunk, ...]`
- `audit_unlinked(vault_root: Path) -> tuple[str, ...]`

`audit_unlinked` devuelve paths relativos al vault, en POSIX, ordenados.

Variables de entorno de desarrollo (ver `.env.example`): `OKF_VAULT_ROOT`, `ASSISTANT_DATA_DIR`. El módulo recibe esos paths como argumentos; no lee el entorno por su cuenta en las funciones de biblioteca.

## Project Structure

Bootstrap actual:

```text
src/obsidian_okf_assistant/vault/__init__.py
```

Objetivo del módulo, a crear recién con la tarea de implementación:

```text
src/obsidian_okf_assistant/vault/
  models.py      # Note, Link, ConceptChunk, WriteRequest, WriteResult
  errors.py      # VaultError y subclases
  parse.py       # parse_note
  validate.py    # ValidationEngine
  write.py       # write_note_atomic
  chunks.py      # build_chunks
  audit.py       # audit_unlinked
tests/vault/
```

## Code Style

- `from __future__ import annotations` en cada módulo.
- Modelos Pydantic v2 con `ConfigDict(frozen=True)`. Colecciones de dominio en `tuple`, no en `list` mutable.
- Tipado compatible con `mypy --strict`. Sin `Any` en las firmas públicas.
- Excepciones de dominio: `VaultError` como base, y al menos `VaultPathError`, `VaultValidationError`, `VaultWriteError`. Ningún `except Exception: pass`.
- Prohibido `open(destino, "w")` (ni `"x"`, ni `"a"`) sobre la nota de destino. La escritura atómica abre solo el temporal del mismo directorio, hace `flush` + `fsync`, y publica con `os.replace`.
- Paths de la API pública en POSIX, relativos al vault, sin `..` después de normalizar.

### Contratos de identidad

No cambiar estas fórmulas sin autorización del Arquitecto.

- `source_path`: path relativo al vault, POSIX, con sufijo `.md` (ejemplo: `Inbox/nota.md`).
- `concept_id` = `"okf:" + source_path`.
- En el Módulo 1 hay un solo chunk por nota: `ordinal = 0` y `text` es el cuerpo exacto, sin el frontmatter y sin el separador `---` inicial.
- `chunk_id` = `"chk:" + sha256` hexadecimal en minúsculas de los bytes UTF-8 de `concept_id + "\n" + str(ordinal) + "\n" + text`.
- Mismos `source_path`, `ordinal` y `text` implican los mismos ids. Un cambio de texto cambia `chunk_id` y no `concept_id`. Un renombre cambia `concept_id`: en este módulo la identidad es el path. Una identidad estable ante renombres es otro contrato y no se introduce acá.

### Parseo

- El frontmatter es un mapping YAML. `type` y `tipo`, si aparecen, son strings no vacíos. Tiene que existir al menos uno de los dos. Si están los dos, se conservan los dos; no se descarta ninguno en silencio.
- Link Markdown: se conserva el destino crudo. Cuenta como link a nota solo si el destino, sin query ni ancla, termina en `.md` y no es una URL (`http`, `https`, `mailto`, u otro esquema).
- Wikilink: se conserva el destino sin alias ni ancla. El embed `![[...]]` es un link de salida.
- Un link de salida existe por la sintaxis, aunque el destino no resuelva.

### ValidationEngine

Rechaza la nota, con `VaultValidationError` o un `ValidationResult` inválido explícito, cuando:

- el path no cae dentro del vault, no termina en `.md`, o contiene `..` tras normalizar;
- el frontmatter no parsea o no es un mapping;
- faltan `type` y `tipo`, o alguno está presente y no es un string no vacío;
- el archivo no es UTF-8 o contiene un byte NUL.

No corrige el archivo. No escribe.

### Escritura atómica

`write_note_atomic` recibe el texto completo ya validado.

1. El destino resuelve dentro del vault. Se pueden crear directorios padres que falten, solo dentro del vault.
2. Si el destino existe, se copian sus bytes actuales a `.assistant/backups/` antes del reemplazo. El nombre del backup lleva un timestamp UTC compacto y el path relativo con `/` sustituido por `__`. El backup es una copia byte a byte, no un diff.
3. Se calcula el diff unificado (texto previo, o vacío si el archivo es nuevo, contra el texto nuevo) y se devuelve en `WriteResult`. El diff no se guarda dentro de la nota.
4. Se escribe un temporal en el mismo directorio que el destino, se hace `fsync` del archivo, `os.replace` sobre el destino y, si el sistema lo permite, `fsync` del directorio padre.
5. Si el reemplazo falla, el destino previo queda intacto y el temporal no se publica.

`WriteResult` expone el destino, el path del backup (o vacío si el archivo era nuevo) y el diff.

### Auditoría `unlinked`

Una nota está `unlinked` cuando se cumplen las dos condiciones:

- no tiene ningún link Markdown a nota ni ningún wikilink;
- ninguna otra nota del vault resuelve un link hacia su path o hacia su stem.

Resolución:

- El link Markdown `.md` se resuelve relativo al directorio de la nota origen y tiene que caer dentro del vault.
- El wikilink se resuelve desde la raíz del vault por path relativo único o por stem único. Si hay más de un candidato, queda sin resolver y no cuenta como enlace hacia una nota concreta. Igual cuenta como link de salida de la nota origen, así que esa nota no entra en `unlinked` por falta de salida.
- La auditoría solo lee. No crea, no mueve y no borra archivos.

## Testing Strategy

- Tests de este módulo bajo `tests/vault/`, con `tmp_path` como vault. No usar el vault real del usuario ni la red.
- Casos mínimos, uno por criterio de éxito: frontmatter `type`, frontmatter `tipo`, ambos a la vez, link Markdown, wikilink con alias y ancla, embed, path fuera del vault, frontmatter inválido, escritura que no deja un archivo parcial, backup byte a byte, diff, estabilidad de `concept_id`/`chunk_id`, y auditoría `unlinked` con resolución ambigua.
- Ningún test ejecuta `git` dentro del vault temporal.
- El bootstrap solo exige `tests/test_smoke.py`, que importa el paquete. Los tests de arriba nacen con la tarea de implementación.

## Boundaries

- No implementar Agno, Ollama, el Ledger, `M_fac`, `M_pas`, Telegram, GitHub Issues ni el plugin de Obsidian.
- No inicializar Git ni correr comandos `git` en el vault del usuario. El vault no es un repositorio.
- No agregar dependencias fuera de las ya declaradas en `pyproject.toml` para este módulo.
- `concept_id`, `chunk_id` y los modelos de borde de esta spec son contratos públicos.
- La compuerta `PREPARED → APPROVED → DISPATCHED` vive en `agent-core`. `okf-vault` no interpreta lenguaje natural: escribe solo el payload que recibe, y lo hace de forma atómica. Quien llame a `write_note_atomic` sobre una nota existente o fuera de `Inbox/` tiene que haber pasado antes por esa compuerta.
- Ante una falla de IO a mitad de la publicación, no reintentar a ciegas: releer el destino y reconciliar.

## Success Criteria

El módulo está completo cuando, con la tarea de `tasks/` cerrada y la suite en verde:

- una nota con `type` y otra con `tipo` parsean, y faltan ambos es un rechazo de `ValidationEngine`;
- se extraen links `[texto](destino.md)` y wikilinks `[[...]]`, incluidos alias, ancla y embed;
- `write_note_atomic` publica con `os.replace`, deja backup en `.assistant/backups/` cuando el destino ya existía, y devuelve el diff;
- un `ConceptChunk` repetido sobre el mismo path, ordinal y texto produce el mismo `concept_id` y el mismo `chunk_id`;
- `audit_unlinked` lista solo las notas sin salida y sin entradas resueltas, y no modifica el vault;
- `uv run ruff check`, `uv run mypy --strict src` y `uv run pytest` quedan en verde.
