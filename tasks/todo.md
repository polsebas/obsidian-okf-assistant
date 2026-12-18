# TODO

Plan: `tasks/plan.md`.

Módulo 1: `specs/SPEC-okf-vault.md`. Esas tareas no escriben en `memory/`, `agent/` ni `channels/`, no agregan dependencias y no corren `git` dentro de un vault de prueba.

Módulo 2: `specs/SPEC-memory-engine.md`.

Al cerrar cada tarea, además de su comando:

```bash
uv run ruff check
uv run mypy --strict src
uv run pytest
uv run python scripts/check_orphan_skills.py
```

## T1 — Modelos y fixtures

Estado: completada.

Modelos congelados y el vault de prueba en disco. Sin parsear, sin escribir, sin borrar.

Criterios de aceptación:

- `Note`, `Link`, `ConceptChunk`, `ValidationResult`, `WritePreview`, `WriteRequest`, `WriteResult`, `DeleteRequest` y `DeleteResult` son Pydantic v2 con `ConfigDict(frozen=True)`.
- `WritePreview` tiene `source_path`, `expected_sha256: str | None`, `proposed_sha256: str`, `unified_diff: str` y `payload_hash: str`.
- `WriteRequest` y `DeleteRequest` tienen `expected_sha256: str | None = None`.
- `VaultError`, `VaultPathError`, `VaultValidationError` y `VaultWriteError` existen y heredan de `VaultError` en ese orden de declaración. `VaultConflictError(VaultError)` también.
- `concept_id_from_source_path("projects/alpha.md")` devuelve `projects/alpha`. `Inbox/idea-rapida.md` devuelve `Inbox/idea-rapida`. `projects/alpha/index.md` devuelve `projects/alpha/index`.
- Un path con `#`, `@` o `..` levanta `VaultPathError`.
- Las fixtures de abajo existen como archivos UTF-8 y esta tarea no las interpreta.

Archivos:

- `src/obsidian_okf_assistant/vault/models.py`
- `src/obsidian_okf_assistant/vault/errors.py`
- `tests/vault/test_models.py`
- `tests/fixtures/vault/Inbox/idea-rapida.md` (sin frontmatter, con preámbulo y dos encabezados)
- `tests/fixtures/vault/projects/alpha.md` (`type`)
- `tests/fixtures/vault/projects/beta.md` (`tipo`)
- `tests/fixtures/vault/projects/ambos.md` (`type` y `tipo`)
- `tests/fixtures/vault/projects/con-links.md` (link Markdown, wikilink con alias y ancla, embed)
- `tests/fixtures/vault/projects/duplicado.md` (el mismo encabezado y el mismo cuerpo dos veces)

Verificación:

```bash
uv run pytest tests/vault/test_models.py
```

## T2 — Parser y chunking

Estado: completada.

Depende de T1. Lee fixtures y arma `Note` y `ConceptChunk`. No valida reglas de negocio ni escribe.

Criterios de aceptación:

- `projects/alpha.md` parsea `type` y su `concept_id` es `projects/alpha`. `projects/beta.md` parsea `tipo`. `projects/ambos.md` conserva los dos.
- `Inbox/idea-rapida.md` no tiene frontmatter: `type` queda `note`, `tipo` vacío, el resultado trae `MISSING_FRONTMATTER` y el logger `obsidian_okf_assistant.vault` emite WARNING. Los bytes del archivo no cambian.
- `con-links.md` extrae el link Markdown a nota, el wikilink sin alias ni ancla, y el embed como link de salida.
- Los `chunk_id` siguen `f"{concept_id}#{heading_slug}@{sha256_8}"` sobre el texto normalizado de la spec. No hay ordinal.
- En `duplicado.md`, el segundo cuerpo idéntico bajo el mismo encabezado termina en `-2`. El primero no lleva sufijo.
- El parser no agrega claves al frontmatter y no genera UUIDs.
- Un `#` dentro de un bloque cercado no abre un chunk.

Archivos:

- `src/obsidian_okf_assistant/vault/parse.py`
- `src/obsidian_okf_assistant/vault/chunks.py`
- `tests/vault/test_parse.py`
- `tests/vault/test_chunks.py`

Verificación:

```bash
uv run pytest tests/vault/test_parse.py tests/vault/test_chunks.py
```

## T3 — Validator y audit

Estado: completada.

Depende de T2. `ValidationEngine` acepta o rechaza. `audit_unlinked` solo lee.

Criterios de aceptación:

- Una nota que el parser marcó `type="note"` por falta de frontmatter pasa el validador.
- Rechazan: frontmatter presente pero inválido o vacío, `type` que no es string, path fuera del vault, path con `..`, `#` o `@`, archivo que no es UTF-8, byte NUL.
- El validador no escribe ni corrige la nota.
- `audit_unlinked` devuelve paths POSIX ordenados. Una nota sin links, y a la que nadie apunta, aparece. Una nota con solo wikilink de salida no aparece. Un wikilink ambiguo no cuenta como entrada del destino y sí cuenta como salida del origen.
- La auditoría no crea, no mueve y no borra. `audit_unlinked` y cualquier escaneo ignoran todo segmento de path que empiece por `.` (`.obsidian/`, `.trash/`, `.assistant/`, `.git/`, etc.).

Archivos:

- `src/obsidian_okf_assistant/vault/validate.py`
- `src/obsidian_okf_assistant/vault/audit.py`
- `tests/vault/test_validate.py`
- `tests/vault/test_audit.py`

Verificación:

```bash
uv run pytest tests/vault/test_validate.py tests/vault/test_audit.py
```

## T4 — Writer atómico y VaultRepository

Estado: completada.

Depende de T1, T2 y T3. Única tarea que muta un vault de prueba.

Criterios de aceptación:

- `write_note_atomic` publica con un temporal en el mismo directorio, `fsync` y `os.replace`. No hay `open(destino, "w")` sobre la nota.
- Si el destino existía, el backup en `.assistant/backups/` es copia byte a byte del contenido previo, y `WriteResult` trae el diff unificado. Un fallo anterior al `os.replace` deja el destino intacto.
- `VaultRepository.preview_write` valida y devuelve `WritePreview` (diff, `proposed_sha256`, `payload_hash`) sin modificar disco.
- En `WriteRequest`, `expected_sha256 is None` afirma creación (si ya existe → `VaultConflictError`) y un `str` exige el SHA-256 actual (si no existe o cambió → `VaultConflictError`). En `DeleteRequest`, un `str` exige ese SHA-256 y `None` solo exige que el archivo exista. El conflicto no toca disco ni `.trash/`.
- `VaultRepository.delete` con `command_id` válido y precondición cumplida copia la nota a `.assistant/backups/{command_id}/<source_path>`, verifica el sha256 contra el origen y mueve el archivo a `.trash/<source_path>`.
- Si el sha256 del backup no coincide, o si `.trash/<source_path>` ya existe, o si `command_id` no matchea `^[A-Za-z0-9._-]+$`, el origen sigue en su path. En el caso del sha256, no queda archivo nuevo en `.trash/`.
- El borrado no usa la papelera del sistema operativo ni comandos `git`.
- `VaultRepository` expone parseo, validación, chunks, escritura, borrado y auditoría delegando en los módulos de T2, T3 y en `write.py`. No reimplementa el parser.

Archivos:

- `src/obsidian_okf_assistant/vault/write.py`
- `src/obsidian_okf_assistant/vault/repository.py`
- `src/obsidian_okf_assistant/vault/__init__.py` (reexportar la fachada)
- `tests/vault/test_write.py`
- `tests/vault/test_repository.py`

Verificación:

```bash
uv run pytest tests/vault/test_write.py tests/vault/test_repository.py
```

# Módulo 2 — `memory-engine`

## M2-T1 — Dependencia, modelos, errores y redacción

Estado: completada.

`memgraphrag-core` pinneado, sin extra `chroma`. Modelos congelados y redacción de secretos. Sin SQLite.

Criterios de aceptación:

- `pyproject.toml` depende de `memgraphrag-core` en el commit pinneado, sin el extra `chroma`. El entorno no instala `chromadb`, `onnxruntime` ni `sentence-transformers`.
- `MemoryError`, `MemoryPersistenceError`, `RedactionError` y `LedgerIntegrityError` heredan de `MemoryError` en paralelo.
- `SemanticCategory`, `OperationalEventType`, `EvidenceRef`, `SemanticRecord`, `OperationalEvent`, `PruningReport`, `SyncReport`, `MemoryQuery` y `MemoryQueryResult` son Pydantic v2 con `ConfigDict(frozen=True)`.
- `redact_secrets` cubre `sk-...`, `ghp_` / `github_pat_`, tokens de Telegram, `Bearer`, bloques `PRIVATE KEY` y pares `password` / `secret` / `token` / `api_key`.
- `redact_and_truncate` redacta primero y trunca después, con el marcador `...[TRUNCATED]`. Un secreto que cae sobre el borde de `max_chars` no deja texto plano.

Archivos:

- `pyproject.toml`
- `uv.lock`
- `src/obsidian_okf_assistant/memory/errors.py`
- `src/obsidian_okf_assistant/memory/models.py`
- `src/obsidian_okf_assistant/memory/redaction.py`
- `tests/memory/test_models.py`
- `tests/memory/test_redaction.py`

Verificación:

```bash
uv run pytest tests/memory/test_models.py tests/memory/test_redaction.py
```

## M2-T2 — SQLite, FTS5 y Execution Ledger

Estado: completada.

Depende de M2-T1. Persistencia durable. Sin `GlobalMemoryState` ni `query()`.

Criterios de aceptación:

- `SQLiteMemoryStore` abre `.assistant/memory.sqlite3` con `PRAGMA journal_mode = WAL` y `PRAGMA foreign_keys = ON`.
- Existen `vault_files`, `passages`, `fts_passages` (FTS5 `unicode61`), `semantic_facts` y `ledger_events` (`prev_hash`, `entry_hash`).
- Toda escritura de texto en `passages`, `fts_passages` y `ledger_events` pasa por `redact_and_truncate`.
- CRUD transaccional por `namespace` (`vault` / `session`). BM25 filtra por `namespace` y `scopes`. `scopes` vacío no devuelve filas; `None` no filtra scope.
- Los eventos operativos se listan vigentes según TTL. `verify_ledger_integrity()` recorre la cadena SHA-256 completa.
- Un fallo de SQLite al escribir `ledger_events` hace rollback y levanta `MemoryPersistenceError`. Una cadena alterada hace fallar la verificación y bloquea el siguiente append con `LedgerIntegrityError`.
- Reabrir el mismo archivo conserva pasajes, hechos y eventos.

Archivos:

- `src/obsidian_okf_assistant/memory/store.py`
- `tests/memory/test_store.py`

Verificación:

```bash
uv run pytest tests/memory/test_store.py
```

## M2-T3 — Dos memorias aisladas y sync del vault

Estado: completada.

Depende de M2-T2.

Criterios de aceptación:

- `MemoryEngine` tiene `vault_memory` y `session_memory`, dos `GlobalMemoryState(tau=1)` distintos. `vault_memory` no llama a un LLM.
- El sync lee notas con `okf-vault`. Sin campo `scope` en el frontmatter, el scope queda `personal`.
- Los renombres se reconcilian por hash de contenido contra `vault_files`. No se escribe un UUID en la nota.
- `SyncReport` cuenta altas, bajas, sin cambios y renombres.
- El sync persiste solo a través de `SQLiteMemoryStore`.

Archivos:

- `src/obsidian_okf_assistant/memory/vault_sync.py`
- `tests/memory/test_vault_sync.py`

Verificación:

```bash
uv run pytest tests/memory/test_vault_sync.py
```

## M2-T4 — Consulta, pruning y scopes de sesión

Estado: completada.

Depende de M2-T3.

Criterios de aceptación:

- `query(MemoryQuery) -> MemoryQueryResult`. `scopes=None` usa todos los scopes que la sesión permite. Una tupla vacía no devuelve nada.
- `PruningReport` informa `omitted_by_ttl`, `omitted_by_topk_facts`, `omitted_by_topk_passages` y `used_bm25_fallback`.
- El respaldo léxico de `M_pas` es el BM25 de FTS5. No se carga Chroma ni un modelo de embeddings.
- Los eventos operativos vencidos por TTL no entran en el resultado y sí entran en `omitted_by_ttl`.

Archivos:

- `src/obsidian_okf_assistant/memory/retriever.py`
- `src/obsidian_okf_assistant/memory/engine.py`
- `src/obsidian_okf_assistant/memory/__init__.py`
- `tests/memory/test_retriever.py`
- `tests/memory/test_engine.py`

Verificación:

```bash
uv run pytest tests/memory/test_retriever.py tests/memory/test_engine.py
```

# Módulo 3 — `agent-core`

Spec: `specs/SPEC-agent-core.md`.

## M3-T1 — ollama, modelos, errores y SQLiteRuntimeStore

Estado: completada.

Sin compuerta ni agente. El store valida transiciones.

Criterios de aceptación:

- `pyproject.toml` depende de `ollama>=0.4` y `uv.lock` queda actualizado. `.env.example` tiene `APPROVAL_TTL_SECONDS=86400`.
- `PolicyDeniedError`, `ApprovalError`, `InvalidStateTransitionError`, `BudgetExceededError`, `UncertainMutationError`, `SelfWaitError` y `SkillLoadError` heredan de `AgentError` en paralelo.
- `TaskStatus`, `MutationStatus`, `RiskClass`, `TurnOrigin`, las tablas `TASK_TRANSITIONS` y `MUTATION_TRANSITIONS`, `ApprovalCard`, `TaskRecord`, `MutationRecord`, `TurnRequest`, `TurnResult` y `RuntimeConfig` son modelos congelados. `RuntimeConfig.approval_ttl_seconds` vale 86400 y `max_autonomous_turns` vale 3.
- `CREATED → DISPATCHED` lanza `InvalidStateTransitionError` y la fila sigue en `CREATED`.
- `SQLiteRuntimeStore` usa `runtime.sqlite3` con WAL y foreign keys. Expone tarjetas pendientes, mutaciones bloqueantes por `source_path` y el conteo atómico de turnos autónomos consecutivos.
- Una tarjeta se consume una sola vez. Vencida o ya consumida, `ApprovalError`.

Archivos:

- `pyproject.toml`
- `uv.lock`
- `.env.example`
- `src/obsidian_okf_assistant/agent/errors.py`
- `src/obsidian_okf_assistant/agent/models.py`
- `src/obsidian_okf_assistant/agent/state_store.py`
- `tests/agent/test_models.py`
- `tests/agent/test_state_store.py`

Verificación:

```bash
uv run pytest tests/agent/test_models.py tests/agent/test_state_store.py
```

## M3-T2 — SkillsLoader y ModelLadder

Estado: completada.

Depende de M3-T1. Cien por ciento offline.

Criterios de aceptación:

- `SkillsLoader` exige `kebab-case`, `name` igual al directorio y `metadata.version`.
- `render_level1_catalog()` lista solo `name` y `description`, en orden alfabético, sin timestamps.
- `load_level2` devuelve el cuerpo. `load_level3_resource` rechaza `..`, un symlink que sale de la carpeta y un archivo no referenciado en `SKILL.md`.
- `ModelLadder` construye `Ollama` con `temperature=0.0` para el proveedor `ollama` y permite registrar otro proveedor.
- Timeout, conexión rechazada o HTTP 5xx abren el circuit breaker de ese peldaño y prueban el siguiente.
- `BudgetExceededError` y `MemoryPersistenceError` se propagan sin abrir el breaker ni cambiar de modelo.

Archivos:

- `src/obsidian_okf_assistant/agent/skills_loader.py`
- `src/obsidian_okf_assistant/agent/model_ladder.py`
- `tests/agent/test_skills_loader.py`
- `tests/agent/test_model_ladder.py`

Verificación:

```bash
uv run pytest tests/agent/test_skills_loader.py tests/agent/test_model_ladder.py
```

## M3-T3 — PolicyEngine, ToolGateway y ApprovalService

Estado: completada.

Depende de M3-T2.

Criterios de aceptación:

- `LOW` corre libre. `create_inbox_note` es `MEDIUM` solo si la ruta cae bajo `Inbox/` y la nota no existe (`expected_sha256` nulo). Si no, el PDP niega.
- `propose_write` y `propose_delete` son `HIGH`: preparan una tarjeta y no mutan el disco.
- El PDP niega otra mutación o propuesta si el `source_path` está en `DISPATCHED`, `UNCERTAIN` o `MANUAL_REVIEW`.
- Si el store o el Ledger fallan, el error se propaga y no se sigue.
- `approve_card` revalida `PREPARED`, el hash y el TTL. Vencida: `REJECTED_NO_EFFECT` y tarea `EXPIRED`. Consumo único. `TOOL_INVOKED` queda en el Ledger antes del disco.
- `VaultConflictError` cierra en `REJECTED_NO_EFFECT` sin escribir. Una excepción después de `DISPATCHED` deja `UNCERTAIN`, tarea `RECONCILING` y `UncertainMutationError`.
- `reconcile_uncertain` no reescribe: `SUCCEEDED`, `REJECTED_NO_EFFECT` o `MANUAL_REVIEW` según la lectura del disco, y `MANUAL_REVIEW` si el SLA venció.

Archivos:

- `src/obsidian_okf_assistant/agent/policy.py`
- `src/obsidian_okf_assistant/agent/approvals.py`
- `tests/agent/test_policy_and_approvals.py`

Verificación:

```bash
uv run pytest tests/agent/test_policy_and_approvals.py
```

## M3-T4 — Agente universal y proactividad

Estado: completada.

Depende de M3-T3.

Criterios de aceptación:

- Un `AssistantRuntime` arma un agente Agno. La sesión queda en `runtime.sqlite3` y no usa `memory.sqlite3` como sesión.
- El prefijo estático (constitución, catálogo nivel 1 y reglas de tools) es idéntico entre turnos y no lleva timestamps. El bloque dinámico trae la memoria, `active_operational_constraints` y `[MEMORY_PRUNING: ...]` cuando hay omisiones.
- El catálogo no expone `approve_card`, `reject_card`, `write_note_atomic` ni `delete`.
- Al superar `max_autonomous_turns`, `BudgetExceededError`. Si el turno autónomo espera una aprobación propia, `SelfWaitError`.
- El canal humano lista, aprueba, rechaza y reconcilia. Una aprobación exitosa resincroniza el vault.

Archivos:

- `src/obsidian_okf_assistant/agent/tools.py`
- `src/obsidian_okf_assistant/agent/runtime.py`
- `src/obsidian_okf_assistant/agent/__init__.py`
- `tests/agent/test_runtime.py`

Verificación:

```bash
uv run pytest tests/agent/test_runtime.py
```

# Módulo 4 — `cli-channel`

Spec: `specs/SPEC-cli-channel.md`.

## M4-T1 — rich, entrypoint, .env y CLISettings

Estado: completada.

Depende de M3-T4.

Criterios de aceptación:

- `pyproject.toml` depende de `rich` y declara `assistant = obsidian_okf_assistant.channels.cli:main`.
- El lector de `.env` ignora vacíos y comentarios, acepta comillas simples o dobles y no pisa una clave que ya está en el entorno.
- `CLISettings` es un modelo congelado. Carga el vault, el directorio de datos, Ollama, el TTL (`86400`) y el tope autónomo (`3`).
- `OKF_VAULT_ROOT` tiene que existir y ser un directorio. `ASSISTANT_DATA_DIR` se crea si falta.
- `load_optional_assistant_config` lee `.assistant/cli.env` si está y devuelve vacío si no. No existe `assistant init`.

Archivos:

- `pyproject.toml`
- `uv.lock`
- `src/obsidian_okf_assistant/channels/cli/config.py`
- `tests/channels/cli/test_config.py`

Verificación:

```bash
uv run pytest tests/channels/cli/test_config.py
```

## M4-T2 — Paneles

Estado: completada.

Depende de M4-T1.

Criterios de aceptación:

- `render.py` recibe un `Console` y no abre el runtime.
- Una `ApprovalCard` se dibuja con `Syntax(card.unified_diff, "diff")`, el `command_id` y los comandos de aprobar y rechazar.
- Hay paneles para la lista de pendientes y de reconciliación, el `SyncReport`, las notas sueltas, el catálogo de skills y el error.
- Sin `debug`, el error no incluye la traza. El texto pasa por la redacción de secretos.

Archivos:

- `src/obsidian_okf_assistant/channels/cli/render.py`
- `tests/channels/cli/test_render.py`

Verificación:

```bash
uv run pytest tests/channels/cli/test_render.py
```

## M4-T3 — Subcomandos, chat y REPL

Estado: completada.

Depende de M4-T2.

Criterios de aceptación:

- Existen `sync`, `audit`, `skills`, `cards` (`list`, `show`, `approve`, `reject`, `reconcile`) y `chat`.
- `chat` sincroniza al entrar salvo `--no-sync`, acepta `--message` y un REPL con `/help`, `/sync`, `/audit`, `/cards`, `/approve`, `/reject`, `/reconcile` y `/exit`.
- Una tarjeta generada en el turno se ve en un panel separado.
- Salida `0` en éxito, `1` en error de dominio o configuración, `2` en argumentos inválidos.
- Los tests usan `Console(record=True, no_color=True)` y un modelo scripted. No hay Ollama en vivo.

Archivos:

- `src/obsidian_okf_assistant/channels/cli/app.py`
- `src/obsidian_okf_assistant/channels/cli/__init__.py`
- `tests/channels/cli/test_cli_commands.py`
- `tests/channels/cli/test_cli_chat.py`

Verificación:

```bash
uv run pytest tests/channels/cli/test_cli_commands.py tests/channels/cli/test_cli_chat.py
```

# Módulo 6 — `obsidian-plugin`

Spec: `specs/SPEC-obsidian-plugin.md`.

`messaging-bridge` queda para después. M6-T3 y M6-T4 no se implementan en el turno de la API.

## M6-T1 — fastapi, fixtures, schemas y auth

Estado: completada.

Depende de M4-T3.

Criterios de aceptación:

- `pyproject.toml` depende de `fastapi>=0.115` y `uvicorn>=0.32`. `uv.lock` queda actualizado.
- `.env.example` tiene `LOCAL_API_HOST`, `LOCAL_API_PORT` y `ASSISTANT_API_TOKEN`.
- `shared/fixtures/` tiene `approval_card.json`, `turn_response.json`, `sync_report.json` y `error_response.json`.
- Los DTOs de `schemas.py` son modelos congelados y los cuatro fixtures deserializan contra ellos.
- `validate_loopback_host` solo acepta `127.0.0.1` y `localhost`.
- El token, si está definido y no está vacío, se exige con `hmac.compare_digest`.

Archivos:

- `pyproject.toml`
- `uv.lock`
- `.env.example`
- `shared/fixtures/*.json`
- `src/obsidian_okf_assistant/channels/local_api/schemas.py`
- `src/obsidian_okf_assistant/channels/local_api/auth.py`
- `tests/channels/local_api/test_contract_fixtures.py`

Verificación:

```bash
uv run pytest tests/channels/local_api/test_contract_fixtures.py
```

## M6-T2 — API local

Estado: completada.

Depende de M6-T1.

Criterios de aceptación:

- `create_app` expone `/health` sin token y los `/v1/` de sync, auditoría, turno, tarjetas, aprobar, rechazar y reconciliar.
- El turno devuelve respuesta, tarjetas nuevas, fuentes y poda.
- `PolicyDeniedError` es `403`, lo inexistente es `404`, `ApprovalError` y `VaultConflictError` son `409`, `BudgetExceededError` es `429` y `UncertainMutationError` es `503` con `code` `MUTATION_UNCERTAIN`.
- `__main__` reutiliza `CLISettings` y no llama a uvicorn si el host no es loopback.
- Los tests usan `TestClient` y un modelo scripted. No hay Ollama en vivo.

Archivos:

- `src/obsidian_okf_assistant/channels/local_api/app.py`
- `src/obsidian_okf_assistant/channels/local_api/__main__.py`
- `src/obsidian_okf_assistant/channels/local_api/__init__.py`
- `tests/channels/local_api/test_local_api.py`

Verificación:

```bash
uv run pytest tests/channels/local_api/test_local_api.py
```

## M6-T3 — Plugin TypeScript y vitest

Estado: completada.

Depende de M6-T2.

Criterios de aceptación:

- `plugins/obsidian/` carga los cuatro fixtures con vitest.
- El cliente HTTP usa `requestUrl` y manda `X-Assistant-Token` solo si hay token.

## M6-T4 — UI del plugin

Estado: completada.

Depende de M6-T3.

Criterios de aceptación:

- La UI crea nodos con `createEl` y `textContent`.
- No hay `innerHTML` ni `app.vault.modify` ni `app.vault.delete`.
- Aprobar y rechazar llaman a la API local.

# Módulo 5 — `messaging-bridge`

Spec: `specs/SPEC-messaging-bridge.md`.

Alcance v1: solo GitHub Issues. Telegram no entra en estas tareas.

## M5-T1 — Configuración fail-closed y bandeja SQLite

Estado: completada.

Depende del núcleo del agente.

Criterios de aceptación:

- `pyproject.toml` declara `httpx>=0.27`. `.env.example` tiene el token, el repo, los autores, los scopes y el intervalo.
- `GitHubBridgeSettings` rechaza token vacío, autores vacíos y un repo que no sea `owner/repo`.
- `SQLiteInboxStore` usa `messaging.sqlite3` con WAL. El cursor y los eventos procesados siguen ahí después de cerrar y reabrir.

Archivos:

- `pyproject.toml`
- `uv.lock`
- `.env.example`
- `src/obsidian_okf_assistant/channels/messaging/config.py`
- `src/obsidian_okf_assistant/channels/messaging/inbox_store.py`
- `tests/channels/messaging/test_inbox_store.py`

Verificación:

```bash
uv run pytest tests/channels/messaging/test_inbox_store.py
```

## M5-T2 — GitHubIssuesBridge

Estado: completada.

Depende de M5-T1.

Criterios de aceptación:

- El cliente manda Bearer, `Accept: application/vnd.github+json` y `X-GitHub-Api-Version: 2022-11-28`, con timeout.
- Ignora pull requests, autores fuera de la allowlist y comentarios con el marcador del bot.
- Un issue permitido corre `run_turn` con `scopes=("work",)` y publica la respuesta y cada tarjeta en un comentario con bloque `diff`.
- El puente no escribe el vault por su cuenta.

Archivos:

- `src/obsidian_okf_assistant/channels/messaging/formatting.py`
- `src/obsidian_okf_assistant/channels/messaging/github_issues.py`
- `tests/channels/messaging/test_github_issues_bridge.py`

Verificación:

```bash
uv run pytest tests/channels/messaging/test_github_issues_bridge.py
```

## M5-T3 — Loop, comandos y secreto

Estado: completada.

Depende de M5-T2.

Criterios de aceptación:

- `/sync`, `/audit`, `/cards`, `/approve`, `/reject` y `/reconcile` no llaman al modelo.
- `/approve` aplica la mutación. Un segundo `poll_once` no repite el issue ya procesado.
- `--once` hace una pasada. `SIGINT` y `SIGTERM` cortan el loop.
- Un 5xx o un error de red reintenta con backoff de 2 a 60 segundos.
- Si el error contiene el token, el log y los comentarios publicados muestran `[REDACTED]`.

Archivos:

- `src/obsidian_okf_assistant/channels/messaging/__main__.py`
- `src/obsidian_okf_assistant/channels/messaging/__init__.py`
- `tests/channels/messaging/test_runner.py`

Verificación:

```bash
uv run pytest tests/channels/messaging/test_runner.py
```

# Onboarding

Spec: `specs/SPEC-onboarding.md`.

El historial de M1–M6 queda como está. Estas tareas no reabren esos módulos.

## OB-T1 — Modelos, borrador y compilación

Estado: completada.

Depende del núcleo del agente.

Criterios de aceptación:

- Los seis bloques, la rigidez y el estado son modelos congelados.
- Un patch puede completar varios bloques y el cursor cae en el primer incompleto.
- La segunda repregunta cierra el bloque con defaults.
- `onboarding_state` sobrevive a reabrir `runtime.sqlite3`.
- La compilación es determinista: cuatro `_meta/*.md`, tres YAML y un hash estable.
- El compilador no copia secretos del entorno.

Archivos:

- `src/obsidian_okf_assistant/agent/onboarding.py`
- `src/obsidian_okf_assistant/agent/state_store.py`
- `tests/agent/test_onboarding_models.py`

Verificación:

```bash
uv run pytest tests/agent/test_onboarding_models.py
```

## OB-T2 — Tarjeta única, tools y skill

Estado: completada.

Depende de OB-T1.

Criterios de aceptación:

- `INFRA_READY` más un turno `USER` pasa a `INTERVIEW_IN_PROGRESS` sin cambiar el prefijo estático.
- `save_onboarding_progress` solo toca SQLite. `propose_onboarding_commit` solo crea la tarjeta.
- Aprobar escribe el lote, proyecta hechos por `scope` y marca `COMPLETED`.
- Rechazar vuelve a `INTERVIEW_IN_PROGRESS` con el borrador intacto.
- Una captura en Inbox durante la entrevista no mueve el checkpoint.

Archivos:

- `src/obsidian_okf_assistant/agent/approvals.py`
- `src/obsidian_okf_assistant/agent/models.py`
- `src/obsidian_okf_assistant/agent/policy.py`
- `src/obsidian_okf_assistant/agent/tools.py`
- `src/obsidian_okf_assistant/agent/runtime.py`
- `skills/onboarding-interview/SKILL.md`
- `tests/agent/test_onboarding_runtime.py`

Verificación:

```bash
uv run pytest tests/agent/test_onboarding_runtime.py
```

## OB-T3 — `assistant init`

Estado: completada.

Depende de OB-T2.

Criterios de aceptación:

- `init_wizard.py` prepara `.assistant/` y deja `INFRA_READY` sin llamar al modelo.
- No escribe `_meta/*.md`. El perfil base puede quedar en `governance.yaml`.
- `.env` se escribe atómico, en `0600`, y el token no sale por la consola.

## OB-T4 — Comando en el CLI

Estado: completada.

Depende de OB-T3.

Criterios de aceptación:

- `uv run assistant init` queda registrado.
- Un vault nuevo termina en `INFRA_READY` sin un turno del modelo.
- El ciclo init → entrevista → tarjeta única → approve cierra en `COMPLETED`.

## OB2-T1 — Esquema, normalización y estado tolerante

Estado: completada.

Depende de OB-T4. Reemplaza el borrador de seis bloques.

Criterios de aceptación:

- No existe `skills/onboarding-interview/`.
- `OnboardingStatus` se conserva. Se suma `OnboardingPhase`.
- `normalize_slug` y `normalize_schema_draft` deduplican, descartan autoenlaces y relaciones huérfanas, y respetan los topes.
- `render_schema_tree` no usa jerga de vault, frontmatter ni slug.
- `compile_onboarding_bundle` arma `_meta/schema.md` con `type: index` y `tags`, y fija tono directo y proactividad reactiva.
- Un JSON viejo de seis bloques no lanza: si no estaba `COMPLETED`, queda `INFRA_READY` / `capturing`.

Archivos:

- `src/obsidian_okf_assistant/agent/onboarding.py`
- `src/obsidian_okf_assistant/agent/state_store.py`
- `tests/agent/test_onboarding_models.py`

Verificación:

```bash
uv run pytest tests/agent/test_onboarding_models.py
```

## OB2-T2 — Conductor, tarjeta y desvío

Estado: completada.

Depende de OB2-T1.

Criterios de aceptación:

- El LLM no tiene `save_onboarding_progress` ni `propose_onboarding_commit`.
- En `capturing` y `reviewing` hay una sola llamada JSON, con un reintento si el JSON no sirve.
- `side_task` corre el turno de tools sin cambiar el borrador.
- `approve_card` escribe `_meta/schema.md` y `assistant.yaml`, corre `sync_vault()` y marca `COMPLETED`.
- `reject_card` vuelve a `reviewing` con el mismo borrador.
- El prefijo estático no cambia entre turnos.

Archivos:

- `src/obsidian_okf_assistant/agent/approvals.py`
- `src/obsidian_okf_assistant/agent/policy.py`
- `src/obsidian_okf_assistant/agent/tools.py`
- `src/obsidian_okf_assistant/agent/runtime.py`

Verificación:

```bash
uv run pytest tests/agent/test_onboarding_runtime.py
```

## OB2-T3 — Tests offline de punta a punta

Estado: completada.

Depende de OB2-T2.

Criterios de aceptación:

- Saludo, propuesta, corrección, confirmación, desvío, JSON roto, approve, reject y reapertura quedan cubiertos sin red.
- Ningún archivo del esquema se escribe antes de `approve_card`.
- Los tests que citaban la skill o los seis bloques quedan alineados.

Archivos:

- `tests/agent/test_onboarding_models.py`
- `tests/agent/test_onboarding_runtime.py`
- `tests/channels/cli/test_onboarding_e2e.py`
- `tests/channels/cli/test_init_wizard.py`
- `tests/channels/messaging/test_telegram_bridge.py`
- `tests/agent/test_policy_and_approvals.py`

Verificación:

```bash
uv run pytest tests/agent/test_onboarding_models.py tests/agent/test_onboarding_runtime.py
```

# Telegram Bridge

Spec: `specs/SPEC-telegram-bridge.md`.

El historial de M1–M6 y de Onboarding queda como está. Estas tareas no reabren esos módulos. TG-T3 no se implementa junto con TG-T1 y TG-T2.

## TG-T1 — Extra `voice`, settings, formato y transcripción

Estado: completada.

Depende del puente de GitHub Issues.

Criterios de aceptación:

- `pyproject.toml` declara `voice = ["faster-whisper>=1.1"]` en `optional-dependencies`. No entra en `dependencies`.
- `.env.example` tiene el token, la allowlist, los scopes vacíos, el timeout, el modelo de voz, el idioma y los topes de audio.
- `TelegramBridgeSettings` rechaza token vacío y una allowlist vacía o con ids `<= 0`. `TELEGRAM_SCOPES` vacío deja `scopes=None`.
- `sanitize_secret` redacta el token y `/bot<token>/`.
- `format_telegram_reply` y `format_telegram_card` no pasan de 4096 caracteres. El diff largo cierra con `...[DIFF TRUNCATED]`.
- `build_telegram_card_keyboard` usa `ap:` / `rj:` y, si `uncertain=True`, `rc:`. Cada `callback_data` mide como máximo 64 bytes.
- `voice.py` se importa sin `faster-whisper`. Si falta el extra, `FasterWhisperTranscriber.transcribe` lanza `VoiceUnavailableError` e indica `uv sync --extra voice`.
- `validate_voice_limits` corre antes de la descarga. `transcribe_temp_audio` borra el temporal en `finally`, también si `transcribe` falla.

Archivos:

- `pyproject.toml`
- `uv.lock`
- `.env.example`
- `src/obsidian_okf_assistant/channels/messaging/config.py`
- `src/obsidian_okf_assistant/channels/messaging/formatting.py`
- `src/obsidian_okf_assistant/channels/messaging/voice.py`
- `tests/channels/messaging/test_voice.py`

Verificación:

```bash
uv run pytest tests/channels/messaging/test_voice.py
```

## TG-T2 — `TelegramBridge`

Estado: completada.

Depende de TG-T1.

Criterios de aceptación:

- `poll_once` lee `getUpdates` con el offset de `SQLiteInboxStore` (`adapter="telegram"`) y deja el cursor en `max_update_id + 1`.
- Un usuario fuera de la allowlist no dispara `getFile`, ni `sendMessage`, ni el runtime.
- Un audio autorizado se transcribe y corre `run_turn` con `session_id=tg-{chat_id}`, `scopes=None` por defecto y `provenance="telegram_bridge"`. Si el alta está en `INFRA_READY`, el turno la pasa a `INTERVIEW_IN_PROGRESS`.
- Cada tarjeta `PREPARED` sale con teclado `ap:` / `rj:`. Aprobar aplica la mutación. El segundo click avisa que ya se usó, sin excepción.
- `rj:` rechaza. Si aprobar cae en `UNCERTAIN`, la respuesta trae `rc:`. Ese botón reconcilia.
- El mismo `update_id` o el mismo `callback_query.id` no se reprocesa al reabrir la bandeja.
- Un `httpx.HTTPError` con `/bot<token>/getUpdates` no deja el token en el log.
- `__main__.py` e `init_wizard.py` no se modifican en esta tarea.

Archivos:

- `src/obsidian_okf_assistant/channels/messaging/telegram.py`
- `tests/channels/messaging/test_telegram_bridge.py`

Verificación:

```bash
uv run pytest tests/channels/messaging/test_telegram_bridge.py
```

## TG-T3 — Loop y `assistant init`

Estado: completada.

Depende de TG-T2.

Criterios de aceptación:

- `python -m obsidian_okf_assistant.channels.messaging.telegram` hace long-polling. `--once` hace una pasada. `SIGINT` y `SIGTERM` cortan el loop.
- El entry de GitHub Issues sigue en su módulo.
- `assistant init` puede guardar el token, la allowlist y los scopes vacíos en `.env`, atómico y en `0600`, sin imprimir el token.
- Un 5xx, un timeout o un error de red se reintenta con backoff. El log pasa por el sanitizador.

Archivos:

- `src/obsidian_okf_assistant/channels/messaging/telegram.py` (solo el entry, si no quedó en TG-T2)
- `src/obsidian_okf_assistant/channels/cli/init_wizard.py`
- tests del loop y del wizard

Verificación:

```bash
uv run pytest tests/channels/messaging/ tests/channels/cli/test_init_wizard.py
```

# Tareas y recordatorios locales

Spec: `specs/SPEC-reminders-and-tasks.md`.

El historial de M1–M6, Onboarding y Telegram queda como está. Estas tareas no reabren esos módulos. TR-T3 no se implementa junto con TR-T1 y TR-T2.

## TR-T1 — Tablas y servicio

Estado: completada.

Depende del runtime SQLite.

Criterios de aceptación:

- `user_tasks` y `reminders` viven en `runtime.sqlite3`.
- El CRUD filtra por `scope`. Una hora naive pasa a UTC. Una hora ya pasada se rechaza.
- Título, notas y mensaje se redactan antes de guardar.
- Un atraso menor a 24 h sigue entregable. Uno de 24 h o más queda `expired`.
- `mark_reminder_fired` no lo devuelve de nuevo. Al tercer fallo queda `failed`.

Archivos:

- `src/obsidian_okf_assistant/agent/state_store.py`
- `src/obsidian_okf_assistant/agent/tasks_reminders.py`
- `tests/agent/test_tasks_and_reminders.py`

Verificación:

```bash
uv run pytest tests/agent/test_tasks_and_reminders.py
```

## TR-T2 — Tools, reloj y skills

Estado: completada.

Depende de TR-T1.

Criterios de aceptación:

- Las seis tools ejecutan sin tarjeta. Listar es `LOW`. El resto operativo es `MEDIUM`.
- El Ledger anota `TOOL_INVOKED` y `TOOL_SUCCEEDED`.
- El bloque dinámico trae `[CURRENT_TIME: ...]` y, si hay canal, el destino del aviso.
- Dos turnos con distinta hora comparten el prefijo estático byte a byte.
- La entrevista acepta una meta operativa. Existe `skills/task-and-reminders`.
- No se toca `telegram.py`, `__main__.py` ni la CLI.

Archivos:

- `src/obsidian_okf_assistant/agent/policy.py`
- `src/obsidian_okf_assistant/agent/tools.py`
- `src/obsidian_okf_assistant/agent/runtime.py`
- `src/obsidian_okf_assistant/agent/models.py`
- `skills/onboarding-interview/SKILL.md`
- `skills/task-and-reminders/SKILL.md`
- `tests/agent/test_tasks_and_reminders.py`

Verificación:

```bash
uv run pytest tests/agent/test_tasks_and_reminders.py tests/agent/test_runtime.py
```

## TR-T3 — Despacho, runner y CLI

Estado: completada.

Depende de TR-T2.

Criterios de aceptación:

- El puente de Telegram reclama los avisos vencidos, aclara la hora original si el atraso es menor a 24 h, marca `fired` o suma un fallo.
- Hay subcomandos de CLI para listar y completar, sin escribir el vault.
- No hay proyección a `_meta/tasks.md` ni cliente de Google Calendar.

Archivos:

- `src/obsidian_okf_assistant/channels/messaging/telegram.py`
- `src/obsidian_okf_assistant/channels/messaging/__main__.py`
- `src/obsidian_okf_assistant/channels/cli/app.py`
- tests del despacho y de la CLI

Verificación:

```bash
uv run pytest tests/agent/test_tasks_and_reminders.py tests/channels/messaging/test_telegram_bridge.py tests/channels/cli/
```

## TR2-T1 — Vault-First y resync

Estado: completada.

Depende de TR-T3.

Criterios de aceptación:

- `_meta/tareas.md` y `_meta/recordatorios.md` son la fuente de verdad, con historial completo y frontmatter que pasa `ValidationEngine`.
- Una línea manual sin `#N` o `RN` recibe el próximo número. El texto libre y una fecha inválida se conservan.
- No se crean backups en `.assistant/backups/` ni queda un `.tmp`.
- `maybe_sync_vault` sincroniza con `dirty` o con un cambio de `mtime`, recién cuando pasa el intervalo.

Archivos:

- `src/obsidian_okf_assistant/agent/vault_ops_store.py`
- `tests/agent/test_vault_ops_store.py`

Verificación:

```bash
uv run pytest tests/agent/test_vault_ops_store.py
```

## TR2-T2 — Día sin hora y skill

Estado: completada.

Depende de TR2-T1.

Criterios de aceptación:

- `pending_reminders` guarda un día sin hora, con TTL de 30 minutos.
- Las tareas y los avisos viven en el vault. SQLite legacy se migra una sola vez si la nota no existe.
- El turno siguiente con una hora futura agenda el aviso sin llamar al modelo ni duplicar la tarea.
- Cancelar u hora ya pasada no agenda. La skill no inventa la hora.

Archivos:

- `src/obsidian_okf_assistant/agent/state_store.py`
- `src/obsidian_okf_assistant/agent/tasks_reminders.py`
- `src/obsidian_okf_assistant/agent/runtime.py`
- `skills/task-and-reminders/SKILL.md`
- `tests/agent/test_tasks_and_reminders.py`

Verificación:

```bash
uv run pytest tests/agent/test_tasks_and_reminders.py
```

## TR2-T3 — Voz, Telegram y tick

Estado: completada.

Depende de TR2-T2.

Criterios de aceptación:

- Un audio "Subtítulos por la comunidad de Amara.org" no llama al runtime.
- Whisper usa `vad_filter=True` y `condition_on_previous_text=False`.
- El despacho actualiza `_meta/recordatorios.md`. Un aviso escrito a mano sale al último chat autorizado.
- El runner resincroniza con `dirty` o un cambio manual, cuando se cumple el intervalo.
- `VAULT_RESYNC_INTERVAL_SECONDS` está en config y en `.env.example`, mínimo 10, default 300.

Archivos:

- `src/obsidian_okf_assistant/channels/messaging/voice.py`
- `src/obsidian_okf_assistant/channels/messaging/telegram.py`
- `src/obsidian_okf_assistant/channels/messaging/__main__.py`
- `src/obsidian_okf_assistant/channels/cli/config.py`
- `.env.example`
- `tests/channels/messaging/test_voice.py`
- `tests/channels/messaging/test_telegram_reminders.py`

Verificación:

```bash
uv run pytest tests/channels/messaging/test_voice.py tests/channels/messaging/test_telegram_reminders.py
```

## NO-T1 — Catálogo y andamiaje

Estado: completada.

Depende de la spec de orquestación.

Criterios de aceptación:

- `SchemaCatalog.load` lee `_meta/schema.md` generado o editado a mano. Sin archivo, el catálogo queda vacío.
- Aprobar el esquema, o arrancar con el archivo ya presente, crea `<AreaFolder>/` y `_index.md` sin pisar texto manual.
- `refresh_area_index` solo cambia el bloque entre marcadores y no crea backups.
- Una nota bajo `<Area>/<Tipo>/` no aparece en `audit_unlinked` cuando el índice la enlaza.

Archivos:

- `src/obsidian_okf_assistant/agent/schema_catalog.py`
- `src/obsidian_okf_assistant/agent/approvals.py`
- `src/obsidian_okf_assistant/agent/runtime.py`
- `tests/agent/test_schema_catalog.py`

Verificación:

```bash
uv run pytest tests/agent/test_schema_catalog.py
```

## NO-T2 — Ruteo y capture_note

Estado: completada.

Depende de NO-T1.

Criterios de aceptación:

- Confianza alta crea `<Area>/<Tipo>/<slug>.md`, el índice la lista y la auditoría no la marca suelta.
- Un tag nuevo se guarda normalizado y sale en `new_tags`.
- Confianza baja o JSON roto cae en `Inbox/` sin perder el texto.
- Un wikilink o un `target_concept_id` inventado no se escribe.
- `append` y el perfil `strict` generan `ApprovalCard` y no tocan el disco hasta aprobar.
- `/organize` arma una tarjeta por nota accionable. Aprobar mueve o fusiona con backup y `.trash/`. Rechazar deja `Inbox/` igual.

Archivos:

- `src/obsidian_okf_assistant/agent/note_orchestration.py`
- `src/obsidian_okf_assistant/agent/approvals.py`
- `src/obsidian_okf_assistant/agent/policy.py`
- `src/obsidian_okf_assistant/agent/tools.py`
- `src/obsidian_okf_assistant/agent/runtime.py`
- `skills/vault-inbox-capture/SKILL.md`
- `tests/agent/test_note_orchestration.py`

Verificación:

```bash
uv run pytest tests/agent/test_note_orchestration.py
```

## NO-T3 — CLI y Telegram

Estado: completada.

Depende de NO-T2.

Criterios de aceptación:

- `assistant organize --dry-run` muestra el plan y no crea tarjetas.
- Sin `--dry-run`, hay una tarjeta por nota accionable.
- `/organize` con `Inbox/` vacío responde que no hay notas. Con notas, manda una tarjeta `ap:`/`rj:` por cada accionable.

Archivos:

- `src/obsidian_okf_assistant/channels/cli/app.py`
- `src/obsidian_okf_assistant/channels/messaging/telegram.py`
- `tests/channels/cli/test_cli_organize.py`
- `tests/channels/messaging/test_telegram_organize.py`

Verificación:

```bash
uv run pytest tests/channels/cli/test_cli_organize.py tests/channels/messaging/test_telegram_organize.py
```

## VR-T1 — Plan de renombre

Estado: completada.

Depende de la spec de renombre.

Criterios de aceptación:

- `auto` resuelve área, nota única o tag. La ambigüedad y el destino ocupado no arman un plan.
- El plan reescribe links y frontmatter, y la palabra completa en tareas y recordatorios, sin tocar la prosa de las notas.
- `rename_session_scope` y `rename_pending_reminder_scope` actualizan el scope. El ledger no se toca.

Archivos:

- `src/obsidian_okf_assistant/agent/vault_rename.py`
- `src/obsidian_okf_assistant/memory/store.py`
- `src/obsidian_okf_assistant/memory/engine.py`
- `src/obsidian_okf_assistant/agent/state_store.py`

Verificación:

```bash
uv run pytest tests/agent/test_vault_rename.py
```

## VR-T2 — Tarjeta única

Estado: completada.

Depende de VR-T1.

Criterios de aceptación:

- `propose_rename` siempre prepara una sola tarjeta `rename`.
- Aprobar verifica todos los hashes antes de escribir, respalda en `.assistant/backups/{command_id}/` y sincroniza el vault al cerrar.
- Un fallo de disco restaura el backup. Si el rollback falla, la mutación queda `UNCERTAIN`.

Archivos:

- `src/obsidian_okf_assistant/agent/approvals.py`
- `src/obsidian_okf_assistant/agent/policy.py`
- `src/obsidian_okf_assistant/agent/tools.py`
- `src/obsidian_okf_assistant/agent/runtime.py`
- `skills/vault-inbox-capture/SKILL.md`

Verificación:

```bash
uv run pytest tests/agent/test_vault_rename.py tests/channels/local_api/test_contract_fixtures.py
```

## VR-T3 — Pruebas del circuito

Estado: completada.

Depende de VR-T2.

Criterios de aceptación:

- Área, nota y tag quedan cubiertos, incluido un PDF que impide borrar la carpeta vieja.
- `hipótesis` y `chip` no cambian. Un bloque cercado tampoco.
- El conflicto optimista no toca el disco. El rollback restaura el primer archivo. El rollback fallido deja `UNCERTAIN`.

Archivos:

- `tests/agent/test_vault_rename.py`

Verificación:

```bash
uv run pytest tests/agent/test_vault_rename.py
```

## QS-T1 — Mensaje de alta y embeddings

Estado: completada.

Depende de la spec de quickstart.

Criterios de aceptación:

- El saludo de `capturing` describe trabajos, obligaciones, varios proyectos y temas personales, sin jerga.
- `ask_more` repregunta corto y no repite ese bloque.
- `is_embedding_model` deja afuera `nomic-embed-text` y, si solo hay embeddings, el init cae en `qwen3:8b` y muestra `ollama pull qwen3:8b`.

Archivos:

- `src/obsidian_okf_assistant/agent/onboarding.py`
- `src/obsidian_okf_assistant/agent/runtime.py`
- `src/obsidian_okf_assistant/channels/cli/init_wizard.py`
- `tests/agent/test_onboarding_runtime.py`
- `tests/channels/cli/test_init_wizard.py`

Verificación:

```bash
uv run pytest tests/agent/test_onboarding_runtime.py tests/channels/cli/test_init_wizard.py
```

## QS-T2 — assistant start

Estado: completada.

Depende de QS-T1.

Criterios de aceptación:

- `assistant start` hace preflight fail-fast, resuelve `--channel auto` y, por defecto, escucha el canal y la API en `127.0.0.1` con el mismo runtime.
- `--check-only` no arranca nada. `--no-api` omite la API.
- `./start.sh` solo prepara `uv` y delega.
- Los tests no filtran `TELEGRAM_BOT_TOKEN`, `GITHUB_BRIDGE_TOKEN` ni `ASSISTANT_API_TOKEN`.

Archivos:

- `src/obsidian_okf_assistant/channels/cli/start.py`
- `src/obsidian_okf_assistant/channels/cli/app.py`
- `src/obsidian_okf_assistant/channels/local_api/app.py`
- `start.sh`
- `tests/channels/cli/test_start.py`

Verificación:

```bash
uv run pytest tests/channels/cli/test_start.py
uv run assistant start --help
bash -n start.sh
```

## QS-T3 — Documentación

Estado: completada.

Depende de QS-T2.

Criterios de aceptación:

- `.gitignore` excluye `.coverage`, `.env.live-test` y `.env.*-test`, y no excluye `.env.example`.
- `.env.example` cubre las variables que lee el código, con el default real.
- `README.md`, `docs/QUICKSTART.md` y `CAPABILITY_MAP.md` describen el cierre v0.1-beta y el comando `./start.sh`.

Archivos:

- `.gitignore`
- `.env.example`
- `README.md`
- `docs/QUICKSTART.md`
- `CAPABILITY_MAP.md`

Verificación:

```bash
uv run ruff check src tests scripts
uv run mypy --strict src
uv run pytest
uv run python scripts/check_orphan_skills.py
```
