# SPEC-memory-engine

Estado: aprobada como contrato del Módulo 2. M2-T1 y M2-T2 pueden implementarse con esta spec. M2-T3 y M2-T4 esperan su turno.

`okf-vault` sigue siendo el dueño de las notas. Este módulo no escribe en el vault y no corre `git` adentro.

## Objective

Memoria embebida, en un solo SQLite, con dos estados aislados de `memgraphrag-core`:

- `vault_memory`: `GlobalMemoryState(tau=1)` determinista. Indexa notas del vault. No llama a un LLM.
- `session_memory`: otro `GlobalMemoryState(tau=1)`. Memoria episódica y semántica de la sesión. No comparte objetos con `vault_memory`.

Los dos persisten en `.assistant/memory.sqlite3`. El léxico de `M_pas` es BM25 real de FTS5. El Execution Ledger no se mezcla con `M_fac`.

## Tech Stack

- Python `>=3.11` y el `sqlite3` de la biblioteca estándar, compilado con FTS5.
- `memgraphrag-core` pinneado por commit de `https://github.com/polsebas/memgraphrag-core.git`, sin el extra `chroma`.
- Pydantic v2 para los modelos de este módulo.
- Prohibido instalar o importar `chromadb`, `onnxruntime` y `sentence-transformers`.
- `vault_memory` no importa ni llama proveedores de LLM. `session_memory` tampoco los llama en M2-T1 ni M2-T2.

## Commands

Puertas de calidad:

```bash
uv run ruff check
uv run mypy --strict src
uv run pytest
uv run python scripts/check_orphan_skills.py
```

API que este módulo deja estable. M2-T3 y M2-T4 completan `MemoryEngine`; M2-T2 deja el store.

- `redact_secrets(text: str) -> tuple[str, int]`
- `redact_and_truncate(text: str, max_chars: int = 4000) -> RedactionResult`
- `SQLiteMemoryStore(path: Path)`
- `SQLiteMemoryStore.verify_ledger_integrity() -> bool`
- `MemoryEngine.query(query: MemoryQuery) -> MemoryQueryResult` en M2-T4
- `MemoryEngine.sync_vault(...) -> SyncReport` en M2-T3

`ASSISTANT_DATA_DIR` apunta al directorio cuyo archivo es `memory.sqlite3`. Las funciones reciben el `Path`; no leen el entorno por su cuenta.

## Project Structure

```text
src/obsidian_okf_assistant/memory/
  errors.py       # M2-T1
  models.py       # M2-T1
  redaction.py    # M2-T1
  store.py        # M2-T2 SQLiteMemoryStore
  engine.py       # M2-T3
  sync.py         # M2-T3
  query.py        # M2-T4
tests/memory/
```

## Code Style

- `from __future__ import annotations` en cada módulo.
- Modelos Pydantic v2 con `ConfigDict(frozen=True)`.
- Tipado compatible con `mypy --strict`.
- Errores de dominio tipados. Nada de `except Exception: pass`.
- Una transacción que falla hace rollback. No queda un pasaje escrito si el ledger de esa misma transacción no se pudo escribir.

## Doble memoria

`MemoryEngine` construye:

```text
vault_memory = GlobalMemoryState(tau=1)
session_memory = GlobalMemoryState(tau=1)
```

Son instancias distintas. Un `add_passage` en una no aparece en la otra. El `namespace` de cada fila SQLite es `vault` o `session`, y coincide con cuál de los dos estados la originó.

`tau=1` es el umbral de esta aplicación: el primer esquema estable entra en `M_fac`. No se sube `tau` sin autorización del Arquitecto.

La durabilidad no está dentro de `GlobalMemoryState` (es in-memory en `memgraphrag-core`). `SQLiteMemoryStore` es la fuente durable. Al reabrir el proceso, el engine rehidrata cada estado desde las filas de su `namespace`. Esa rehidratación es M2-T3.

## Scope

- Si la nota no trae `scope` en el frontmatter, el sync guarda `scope="personal"`.
- Un `scope` presente y no vacío se conserva tal cual.
- `MemoryQuery.scopes is None`: la consulta usa todos los scopes que la sesión tiene permitidos. El motor resuelve esa lista y recién después filtra.
- `MemoryQuery.scopes == ()`: no hay scopes permitidos; el resultado de pasajes y hechos es vacío.
- En `SQLiteMemoryStore.search_bm25`, `scopes=None` significa "no filtrar scope dentro del namespace". La política de sesión no vive en el store; la aplica `query()` en M2-T4.

## Redact, Truncate, Persist

Orden fijo, sin atajos:

1. `redact_secrets` reemplaza el secreto completo por `[REDACTED]` (o `Bearer [REDACTED]` / `clave=[REDACTED]` cuando el patrón conserva el nombre).
2. Si el texto ya redactado supera `max_chars` (default 4000), se corta a `max_chars` y se le agrega `...[TRUNCATED]`.
3. Solo ese string entra en `passages.text`, en el índice `fts_passages` y en `ledger_events.text`.

Patrones mínimos de `redact_secrets`:

- claves `sk-` seguidas de al menos 8 caracteres de token;
- GitHub `ghp_` y `github_pat_`;
- Telegram `\d+:[A-Za-z0-9_-]{35}`;
- un header `Bearer` más el token;
- un bloque `-----BEGIN ... PRIVATE KEY-----` hasta su `END`;
- asignaciones `password=`, `secret=`, `token=` y `api_key=`.

`redact_secrets` devuelve el texto y la cantidad de reemplazos. Un secreto partido por el límite de caracteres no puede sobrevivir en claro: la redacción ocurre sobre el texto entero, antes del corte.

`max_chars < 1` levanta `RedactionError`.

## Esquema SQLite

Archivo: `{ASSISTANT_DATA_DIR}/memory.sqlite3`.

En cada conexión:

```sql
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
```

Tablas:

- `vault_files`: identidad durable de un archivo del vault. Clave `(namespace, source_path)`. Guarda `concept_id`, `scope`, `content_hash` y `updated_at`. Sirve para detectar renombres por hash en M2-T3. No guarda el cuerpo.
- `passages`: `M_pas`. `passage_id` único, `namespace`, `scope`, `source_path`, `concept_id`, `chunk_id`, `text` ya redactado, `content_hash`, `created_at`.
- `fts_passages`: tabla virtual FTS5 `tokenize = 'unicode61'`, contenido externo en `passages` (`content_rowid` = id de `passages`). El texto indexado es el mismo `text` ya redactado.
- `semantic_facts`: `M_fac`. Clave `(namespace, fact_id)`. `category`, `scope`, `text` redactado, `evidence_json`, `source_path`, `created_at`. No tiene `prev_hash`.
- `ledger_events`: append-only. `namespace`, `event_type`, `text` redactado, `created_at`, `ttl_seconds` nullable, `prev_hash`, `entry_hash`. Orden de la cadena: `id` ascendente, una sola cadena para toda la tabla.

`entry_hash` es el SHA-256 hexadecimal de `prev_hash + "\n" + canonical`. `canonical` junta `namespace`, `event_type`, `text` redactado, `created_at` y `ttl_seconds`. El primer evento usa `prev_hash` de 64 ceros.

`verify_ledger_integrity()` recorre esa cadena y devuelve `bool`. No reescribe filas. Si la cadena ya está rota, `append_event` levanta `LedgerIntegrityError` y no inserta.

Triggers `BEFORE UPDATE` y `BEFORE DELETE` en `ledger_events` abortan la sentencia. El store no ofrece update ni delete de eventos.

## BM25

`search_bm25(namespace, query, scopes, limit)` une `passages` con `fts_passages` y ordena por `bm25(fts_passages)`.

- Filtra siempre por `namespace`.
- `scopes=None`: no agrega predicado de scope.
- `scopes=()`: devuelve vacío sin consultar FTS.
- Una tupla no vacía: `scope IN (...)`.

La consulta FTS usa tokens unicode, no una subcadena cruda. El texto secreto original no es buscable, porque nunca se indexó.

## Execution Ledger

Eventos operativos, no hechos semánticos:

- `TOOL_INVOKED`, `TOOL_SUCCEEDED`, `TOOL_REJECTED`, `TOOL_FAILED`, `TOOL_TIMEOUT`.

`append_event` redacta, calcula los hashes y escribe en una transacción. Si SQLite falla, `rollback` y `MemoryPersistenceError`. Quien llamó no observa un evento a medias ni un pasaje escrito en la misma transacción.

`list_active_events(namespace, now)` devuelve eventos del namespace cuyo TTL no venció. `ttl_seconds is None` no vence. La comparación es contra `created_at` en UTC.

## Modelos

Todos congelados.

- `SemanticCategory`: `FACT`, `USER_PREFERENCE`, `BUSINESS_CONSTRAINT`, `POLICY_CONSTRAINT`, `DECISION`.
- `OperationalEventType`: los cinco `TOOL_*` de arriba.
- `EvidenceRef`: `kind`, `ref_id`, `source_path`, `excerpt`. `kind` discrimina la evidencia; los otros campos pueden venir vacíos según el kind.
- `SemanticRecord`: `fact_id`, `namespace`, `scope`, `category`, `text`, `evidence`, `source_path`, `created_at`.
- `OperationalEvent`: `namespace`, `event_type`, `text`, `created_at`, `ttl_seconds`, `prev_hash`, `entry_hash`.
- `StoredPassage`: `passage_id`, `namespace`, `scope`, `source_path`, `concept_id`, `chunk_id`, `text`, `content_hash`, `created_at`.
- `RedactionResult`: `text`, `redaction_count`, `truncated`.
- `PruningReport`: `omitted_by_ttl`, `omitted_by_topk_facts`, `omitted_by_topk_passages`, `used_bm25_fallback`.
- `SyncReport`: altas, bajas, sin cambios y renombres.
- `MemoryQuery`: `text`, `namespace`, `scopes: tuple[str, ...] | None = None`, `top_k_facts`, `top_k_passages`.
- `MemoryQueryResult`: hechos, pasajes, eventos vigentes y un `PruningReport`.

`namespace` solo admite `vault` o `session`.

## Pruning

Lo calcula `query()` en M2-T4, no el store.

- `omitted_by_ttl`: eventos operativos dejados afuera porque vencieron.
- `omitted_by_topk_facts`: hechos que entraban al namespace y a los scopes pero quedaron bajo el corte `top_k_facts`.
- `omitted_by_topk_passages`: igual para pasajes y `top_k_passages`.
- `used_bm25_fallback`: `True` cuando el respaldo léxico de FTS5 aportó los pasajes. En este módulo el camino de `M_pas` es ese BM25; no hay vector store.

## Sync del vault

M2-T3. Lee con `okf-vault` y escribe solo en el namespace `vault`.

- `concept_id` y `chunk_id` salen del contrato de `okf-vault`. No se inventa otro id.
- El hash del texto redactado del chunk se guarda en `vault_files.content_hash` y en `passages.content_hash`.
- Si el hash ya existía bajo otro `source_path` y el path viejo desapareció, es un renombre: se actualiza el path y no se duplica el pasaje. `SyncReport` lo cuenta.
- Borrar una nota del vault borra sus pasajes y su fila en `vault_files` en el namespace `vault`. No borra `ledger_events`.
- El sync no modifica Markdown ni frontmatter.

## Errores

Herencia paralela desde `MemoryError`:

- `MemoryPersistenceError`: SQLite no pudo confirmar la escritura. Fail-closed.
- `RedactionError`: el pedido de redacción es inválido (`max_chars < 1`).
- `LedgerIntegrityError`: la cadena existente no verifica y por eso no se agrega otro evento.

## Testing Strategy

- `tests/memory/` con `tmp_path` como archivo SQLite. No usar `.assistant/memory.sqlite3` del desarrollador.
- M2-T1: modelos congelados, cada patrón de secreto, y un secreto cuyo cuerpo cae sobre `max_chars` de modo que truncar primero dejaría un fragmento en claro.
- M2-T2: cerrar y reabrir la misma base; BM25 con filtro de scope; `UPDATE` directo sobre `ledger_events` hace `verify_ledger_integrity() == False`; un `RAISE` de SQLite en el insert del ledger devuelve `MemoryPersistenceError` y no deja filas nuevas.
- M2-T3 y M2-T4 suman sync y `query()` cuando existan esas tareas.
- Ningún test ejecuta `git` en un vault ni descarga un modelo.

## Boundaries

- No implementar canales, el plugin ni la compuerta de aprobación. El ledger solo registra eventos que otro módulo ya decidió.
- No agregar `chromadb` ni un extra de `memgraphrag-core` que lo arrastre.
- No cambiar `concept_id` ni `chunk_id`.
- No escribir secretos en logs. El texto que sale de `redact_and_truncate` es el único que puede persistirse o devolverse en un resultado de búsqueda.

## Success Criteria

El módulo está completo cuando M2-T1 a M2-T4 están en verde y:

- importar `GlobalMemoryState` no importa `chromadb`, `onnxruntime` ni `sentence-transformers`;
- los dos estados `tau=1` no comparten hechos ni pasajes;
- una nota sin `scope` queda en `personal`;
- un secreto en el borde del truncado no aparece en `passages`, en FTS ni en el ledger;
- `search_bm25` ordena por BM25 y respeta namespace y scopes;
- la cadena del ledger detecta una fila alterada y un fallo de escritura no deja un commit parcial;
- `query()` llena `PruningReport` con los cuatro campos de esta spec.
