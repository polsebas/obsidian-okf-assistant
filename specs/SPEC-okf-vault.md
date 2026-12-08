# SPEC-okf-vault

Estado: aprobada como contrato del Módulo 1. Las cuatro decisiones del Arquitecto (identidad, chunks, notas sin frontmatter y `delete`) quedan fijadas acá. El código de producción entra al ejecutar `tasks/todo.md`, en orden. Esta actualización no implementa ese código.

## Objective

Capa determinista del vault OKF, embebida y sin red. Responsabilidades:

- Parsear Markdown con frontmatter YAML y aceptar `type` o `tipo`. Una nota ya existente, sin frontmatter, se lee igual: `type="note"` implícito y un `WARNING`.
- Extraer links Markdown `[texto](destino.md)` y wikilinks `[[...]]` (incluido el alias `[[destino|alias]]`, el ancla `[[destino#encabezado]]` y el embed `![[...]]`).
- Validar cada nota con `ValidationEngine` antes de aceptar una mutación.
- Persistir con escritura atómica, diff unificado y backup en `.assistant/backups/`.
- Borrar recién después de un backup verificado en `.assistant/backups/{command_id}/`, moviendo el archivo a `.trash/` del vault.
- Emitir `ConceptChunk` con `concept_id` y `chunk_id` según las fórmulas de esta spec.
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

API pública a implementar en `obsidian_okf_assistant.vault`. No es un CLI: el canal de comandos es `cli-channel`. `VaultRepository` es la fachada.

- `parse_note(vault_root: Path, relative_path: Path) -> Note`
- `ValidationEngine.validate(note: Note) -> ValidationResult`
- `build_chunks(note: Note) -> tuple[ConceptChunk, ...]`
- `write_note_atomic(request: WriteRequest) -> WriteResult`
- `VaultRepository.preview_write(request: WriteRequest) -> WritePreview`
- `VaultRepository.delete(request: DeleteRequest) -> DeleteResult`
- `audit_unlinked(vault_root: Path) -> tuple[str, ...]`

`audit_unlinked` devuelve paths relativos al vault, en POSIX, ordenados.

Variables de entorno de desarrollo (ver `.env.example`): `OKF_VAULT_ROOT`, `ASSISTANT_DATA_DIR`. El módulo recibe esos paths como argumentos; no lee el entorno por su cuenta en las funciones de biblioteca.

## Project Structure

Bootstrap actual:

```text
src/obsidian_okf_assistant/vault/__init__.py
```

Objetivo del módulo, a crear con las tareas de `tasks/todo.md`:

```text
src/obsidian_okf_assistant/vault/
  models.py       # Note, Link, ConceptChunk, WritePreview, requests y results
  errors.py       # VaultError, VaultConflictError y el resto
  parse.py        # parse_note
  chunks.py       # build_chunks
  validate.py     # ValidationEngine
  audit.py        # audit_unlinked
  write.py        # write_note_atomic y delete
  repository.py   # VaultRepository
tests/vault/
tests/fixtures/vault/
```

## Code Style

- `from __future__ import annotations` en cada módulo.
- Modelos Pydantic v2 con `ConfigDict(frozen=True)`. Colecciones de dominio en `tuple`, no en `list` mutable.
- Tipado compatible con `mypy --strict`. Sin `Any` en las firmas públicas.
- Excepciones de dominio: `VaultError` como base, y al menos `VaultPathError`, `VaultValidationError`, `VaultWriteError` y `VaultConflictError(VaultError)`. Ningún `except Exception: pass`.
- Prohibido `open(destino, "w")` (ni `"x"`, ni `"a"`) sobre la nota de destino. La escritura atómica abre solo el temporal del mismo directorio, hace `flush` + `fsync`, y publica con `os.replace`.
- Paths de la API pública en POSIX, relativos al vault, sin `..` después de normalizar.

### Contratos de identidad

Decisiones del Arquitecto. No cambiar estas fórmulas sin una autorización nueva.

- `source_path`: path relativo al vault, POSIX, con sufijo `.md` (ejemplo: `Inbox/idea-rapida.md`).
- `concept_id`: ese path sin el sufijo `.md`, sin prefijo `okf:`. Ejemplos: `projects/alpha`, `Inbox/idea-rapida`. Una nota en la raíz `nota.md` tiene `concept_id` `nota`. `index.md` no se colapsa: `projects/alpha/index.md` es `projects/alpha/index`.
- Un renombre cambia el `concept_id`. Este módulo no escribe un UUID ni otra clave `id` en el frontmatter del usuario. La sincronización del renombre, por hash del contenido, pertenece a `memory-engine`.
- El path relativo no contiene `#` ni `@`: son los delimitadores de `chunk_id`. Si aparecen, es `VaultPathError`.
- Los chunks se parten por encabezados ATX (`#` a `######`). Una línea `#` dentro de un bloque cercado no abre chunk. El cuerpo de un chunk es el texto que sigue al encabezado hasta el próximo ATX, sin la línea del encabezado. El texto anterior al primer encabezado es el preámbulo.
- `heading_slug`: casefold Unicode del texto del encabezado; espacios y `_` pasan a `-`; se quitan los caracteres que no son letras, números o `-`; se colapsan los `-` repetidos y se recortan los de los extremos. El preámbulo usa slug vacío.
- Se emite un chunk por cada encabezado, aunque el cuerpo quede vacío. El preámbulo se emite solo si su texto normalizado no está vacío, o si la nota no tiene ningún ATX (en ese caso es el único chunk).
- Texto normalizado: Unicode NFC, fines de línea a `\n`, sin espacios al final de cada línea, sin líneas en blanco al principio ni al final. El espacio interno se conserva.
- `sha256_8`: los primeros 8 caracteres hexadecimales, en minúsculas, del sha256 de los bytes UTF-8 del texto normalizado.
- `chunk_id` = `f"{concept_id}#{heading_slug}@{sha256_8}"`. No lleva ordinal.
- Duplicado exacto: mismo `concept_id`, mismo `heading_slug` y mismo texto normalizado, en orden de aparición dentro de la nota. El primero conserva el id. Los siguientes agregan el sufijo `-2`, `-3`, y así. No existe el sufijo `-1`. Dos textos distintos bajo el mismo encabezado no llevan sufijo.

Ejemplos:

- `Inbox/idea-rapida#contexto@ab12cd34`
- el segundo cuerpo idéntico bajo ese encabezado: `Inbox/idea-rapida#contexto@ab12cd34-2`
- preámbulo: `Inbox/idea-rapida#@ab12cd34`

### Parseo

- Si el archivo no abre con frontmatter, la lectura sigue. El parser asigna `type="note"`, deja `tipo` vacío y emite un `WARNING` de código `MISSING_FRONTMATTER`. El warning viaja en el resultado y se loguea con el logger `obsidian_okf_assistant.vault`, nivel WARNING. El archivo no se modifica.
- Un frontmatter presente es un mapping YAML. Los delimitadores con un mapping vacío cuentan como presente. `type` y `tipo`, si aparecen, son strings no vacíos, y tiene que existir al menos uno de los dos. Si están los dos, se conservan los dos; no se descarta ninguno en silencio.
- Link Markdown: se conserva el destino crudo. Cuenta como link a nota solo si el destino, sin query ni ancla, termina en `.md` y no es una URL (`http`, `https`, `mailto`, u otro esquema).
- Wikilink: se conserva el destino sin alias ni ancla. El embed `![[...]]` es un link de salida.
- Un link de salida existe por la sintaxis, aunque el destino no resuelva.

### ValidationEngine

Rechaza la nota, con `VaultValidationError` o un `ValidationResult` inválido explícito, cuando:

- el path no cae dentro del vault, no termina en `.md`, contiene `..` tras normalizar, o incluye `#` o `@`;
- el frontmatter está presente y no parsea, o no es un mapping;
- el frontmatter está presente y faltan `type` y `tipo`, o alguno está presente y no es un string no vacío;
- el archivo no es UTF-8 o contiene un byte NUL.

Una nota sin frontmatter no se rechaza: el parser ya asignó `type="note"` y registró el `WARNING`. `ValidationEngine` la acepta si el resto cierra.

No corrige el archivo. No escribe.

### Escritura atómica

`write_note_atomic` recibe el texto completo ya validado.

1. El destino resuelve dentro del vault y no cae bajo `.trash/` ni bajo `.assistant/`. Se pueden crear directorios padres que falten, solo dentro del vault.
2. Si el destino existe, se copian sus bytes actuales a `.assistant/backups/` antes del reemplazo. El nombre del backup lleva un timestamp UTC compacto y el path relativo con `/` sustituido por `__`. El backup es una copia byte a byte, no un diff.
3. Se calcula el diff unificado (texto previo, o vacío si el archivo es nuevo, contra el texto nuevo) y se devuelve en `WriteResult`. El diff no se guarda dentro de la nota.
4. Se escribe un temporal en el mismo directorio que el destino, se hace `fsync` del archivo, `os.replace` sobre el destino y, si el sistema lo permite, `fsync` del directorio padre.
5. Si el reemplazo falla, el destino previo queda intacto y el temporal no se publica.

`WriteResult` expone el destino, el path del backup (o vacío si el archivo era nuevo) y el diff.

### Precondición optimista y preview

Puente para Approval-Gated Execution en `agent-core`. `WriteRequest` y `DeleteRequest` llevan `expected_sha256: str | None = None`.

- En `WriteRequest`, `None` afirma creación nueva. Si el archivo ya existe, `write_note_atomic` y `preview_write` levantan `VaultConflictError`. Un string exige el SHA-256 hexadecimal de los bytes actuales. Si el archivo no existe o el hash no coincide, `VaultConflictError`.
- En `DeleteRequest`, `None` solo exige que el archivo exista. Un string exige el SHA-256 hexadecimal de los bytes actuales. Si no existe o no coincide, `VaultConflictError`.
- El control corre antes de cualquier mutación. Un conflicto no crea temporales, no escribe backups y no toca `.trash/`.

`WritePreview` es Pydantic v2 con `ConfigDict(frozen=True)` y los campos `source_path`, `expected_sha256: str | None`, `proposed_sha256: str`, `unified_diff: str` y `payload_hash: str`.

`VaultRepository.preview_write(request: WriteRequest) -> WritePreview` valida y calcula el diff y los hashes sin modificar disco. Aplica la misma precondición: si no cierra, `VaultConflictError`.

- `expected_sha256` del preview es el de la request.
- `proposed_sha256`: SHA-256 hexadecimal de los bytes UTF-8 del texto propuesto.
- `unified_diff`: diff unificado del texto actual (vacío si el archivo no existe) contra el propuesto.
- `payload_hash`: SHA-256 hexadecimal de los bytes UTF-8 de `source_path + "\n" + (expected_sha256 o "") + "\n" + texto propuesto`. Es el valor que `agent-core` puede guardar como `approved_payload_hash`.

### Operación `delete`

`VaultRepository.delete` recibe un `command_id` y el path de la nota. `command_id` lo emite la compuerta de aprobación; este módulo no lo deriva del texto. Tiene que matchear `^[A-Za-z0-9._-]+$` y no ser `.` ni `..`. Si no matchea, se aborta sin tocar el origen.

1. El path resuelve dentro del vault, termina en `.md` y no apunta a `.trash/` ni a `.assistant/`.
2. Se copian los bytes actuales a `.assistant/backups/{command_id}/<source_path>`.
3. El backup queda verificado: `fsync` del archivo copiado y releída de sus bytes. El sha256 tiene que coincidir con el del origen. Si no coincide, se aborta. El origen sigue en su sitio y no aparece en `.trash/`.
4. Con la verificación cerrada, se mueve el origen a `.trash/<source_path>` (papelera nativa de Obsidian, dentro del vault). El movimiento usa `os.replace` solo cuando ese destino no existe. Si `.trash/<source_path>` ya existe, se aborta y el origen queda intacto. El backup verificado se conserva.
5. No se usa la papelera del sistema operativo. No se ejecuta `git`. No se borra el archivo en el lugar.

`DeleteResult` expone el path de origen, el path del backup, el path en `.trash/` y el sha256 verificado.

### Auditoría `unlinked`

Una nota está `unlinked` cuando se cumplen las dos condiciones:

- no tiene ningún link Markdown a nota ni ningún wikilink;
- ninguna otra nota del vault resuelve un link hacia su path o hacia su stem.

Resolución:

- El link Markdown `.md` se resuelve relativo al directorio de la nota origen y tiene que caer dentro del vault.
- El wikilink se resuelve desde la raíz del vault por path relativo único o por stem único. Si hay más de un candidato, queda sin resolver y no cuenta como enlace hacia una nota concreta. Igual cuenta como link de salida de la nota origen, así que esa nota no entra en `unlinked` por falta de salida.
- La auditoría solo lee. No crea, no mueve y no borra archivos.
- `audit_unlinked` y cualquier escaneo del vault ignoran todo segmento de path que empiece por `.`, incluidos `.obsidian/`, `.trash/`, `.assistant/` y `.git/`. Una nota dentro de esos directorios no entra en el resultado ni cuenta como origen o destino de un link.

## Testing Strategy

- Tests de este módulo bajo `tests/vault/`, con `tmp_path` como vault y las fixtures de `tests/fixtures/vault/`. No usar el vault real del usuario ni la red.
- Casos mínimos: frontmatter `type`, frontmatter `tipo`, ambos a la vez, nota sin frontmatter con `type="note"` y `WARNING`, link Markdown, wikilink con alias y ancla, embed, path fuera del vault, frontmatter inválido, escritura que no deja un archivo parcial, backup byte a byte, diff, `concept_id` sin prefijo y sin `.md`, `chunk_id` con encabezado y `sha256_8`, sufijo `-2` en duplicado exacto, `preview_write` sin tocar disco, `VaultConflictError` si `expected_sha256` no cierra (hash distinto, archivo ausente cuando se esperaba, archivo presente cuando no se esperaba), `delete` con backup verificado y movimiento a `.trash/`, abort del `delete` si la papelera de destino ya existe, auditoría `unlinked` con resolución ambigua, y escaneo que ignora directorios ocultos.
- Ningún test ejecuta `git` dentro del vault temporal.
- El bootstrap solo exige `tests/test_smoke.py`, que importa el paquete. Los tests de arriba nacen con las tareas de `tasks/todo.md`.

## Boundaries

- No implementar Agno, Ollama, el Ledger, `M_fac`, `M_pas`, Telegram, GitHub Issues ni el plugin de Obsidian.
- No inicializar Git ni correr comandos `git` en el vault del usuario. El vault no es un repositorio.
- No agregar dependencias fuera de las ya declaradas en `pyproject.toml` para este módulo.
- `concept_id`, `chunk_id` y los modelos de borde de esta spec son contratos públicos.
- Los renombres cambian el `concept_id`. `memory-engine` los reconcilia por hash. `okf-vault` no inyecta un UUID en la nota para “estabilizar” el id.
- La compuerta `PREPARED → APPROVED → DISPATCHED` vive en `agent-core`. `okf-vault` no interpreta lenguaje natural: escribe o borra solo el payload que recibe. Quien llame a `write_note_atomic` o a `delete` sobre una nota existente o fuera de `Inbox/` tiene que haber pasado antes por esa compuerta. `delete` exige el `command_id` de esa compuerta para nombrar el backup.
- Ante una falla de IO a mitad de la publicación o del borrado, no reintentar a ciegas: releer el destino y reconciliar. Si el backup del `delete` no verifica, el origen se queda donde está.

## Success Criteria

El módulo está completo cuando las cuatro tareas de `tasks/todo.md` están cerradas y la suite queda en verde:

- `projects/alpha.md` produce el `concept_id` `projects/alpha`, e `Inbox/idea-rapida.md` produce `Inbox/idea-rapida`, sin prefijo y sin `.md`;
- el `chunk_id` sigue `f"{concept_id}#{heading_slug}@{sha256_8}"`, y el segundo duplicado exacto bajo el mismo encabezado termina en `-2`;
- una nota sin frontmatter se lee con `type="note"` y un `WARNING` `MISSING_FRONTMATTER`, y el archivo queda igual;
- se extraen links `[texto](destino.md)` y wikilinks `[[...]]`, incluidos alias, ancla y embed;
- `write_note_atomic` publica con `os.replace`, deja backup en `.assistant/backups/` cuando el destino ya existía, y devuelve el diff;
- `delete` deja un backup cuyo sha256 coincide con el origen en `.assistant/backups/{command_id}/` y mueve el archivo a `.trash/<source_path>`; si la verificación no cierra, el origen sigue en su sitio;
- `preview_write` devuelve `WritePreview` sin modificar disco, y un `expected_sha256` que no cierra aborta con `VaultConflictError` antes de tocar el disco o `.trash/`;
- `audit_unlinked` lista solo las notas sin salida y sin entradas resueltas, no modifica el vault, e ignora todo segmento de path que empiece por `.`;
- un renombre cambia el `concept_id` y no agrega un UUID al frontmatter;
- `uv run ruff check`, `uv run mypy --strict src` y `uv run pytest` quedan en verde.
