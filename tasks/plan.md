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

# Plan — Módulo 2 `memory-engine`

Spec: [`specs/SPEC-memory-engine.md`](../specs/SPEC-memory-engine.md).

```text
M2-T1 Dependencia, modelos, errores y redacción
  → M2-T2 SQLite, FTS5 y Execution Ledger
    → M2-T3 Dos memorias aisladas y sync del vault
      → M2-T4 Consulta, pruning y scopes de sesión
```

Cada tarea es un PR. No se abre la siguiente con la anterior en rojo.

## Decisiones que las tareas tienen que respetar

- Dos `GlobalMemoryState(tau=1)` separados: `vault_memory` determinista, sin LLM, y `session_memory` episódica. Los dos viven sobre un solo `.assistant/memory.sqlite3`.
- `memgraphrag-core` se pinnea por commit y no se instala el extra `chroma`.
- Una nota sin `scope` en el frontmatter queda en `personal`. `scopes=None` en `query()` significa todos los scopes que la sesión permite.
- Nada llega a `passages`, `fts_passages` ni `ledger_events` sin `Redact → Truncate → Persist`.
- El ledger es append-only, separado de `M_fac`, con cadena SHA-256. Si no puede escribirse, la transacción entera se deshace.
- El BM25 de FTS5 (`unicode61`) es el respaldo léxico de `M_pas`.

## Fuera de este módulo

- Tool Gateway, canales y el plugin de Obsidian.
- Embeddings, `chromadb`, `onnxruntime`, `sentence-transformers`.
- Git dentro del vault del usuario.

# Plan — Módulo 3 `agent-core`

Spec: [`specs/SPEC-agent-core.md`](../specs/SPEC-agent-core.md).

```text
M3-T1 ollama, modelos, errores y SQLiteRuntimeStore
  → M3-T2 SkillsLoader y ModelLadder
    → M3-T3 ToolGateway, PolicyEngine y ApprovalService
      → M3-T4 Agente universal, turnos y proactividad
```

Cada tarea es un PR. No se abre la siguiente con la anterior en rojo.

## Decisiones que las tareas tienen que respetar

- Un agente Agno. La sesión vive en `.assistant/runtime.sqlite3`, separada de `.assistant/memory.sqlite3`.
- La escalera es `router → primary → heavy`. El proveedor base es `ollama`, con factory extensible y `temperature=0.0`.
- La frontera es `ToolGateway → PolicyEngine → ApprovalService / VaultRepository → MemoryEngine`.
- `TaskStatus` y `MutationStatus` no se mezclan. `CREATED → DISPATCHED` es ilegal.
- La tarjeta se consume una vez y vence a las 24 horas (`APPROVAL_TTL_SECONDS=86400`).
- Ante `UNCERTAIN` no hay reintento ciego: el PDP bloquea el path y se reconcilia leyendo el archivo.
- El catálogo de skills de nivel 1 va ordenado alfabéticamente y no lleva timestamps.
- Presupuesto o Ledger en fallo paran el turno. No se cambia de modelo.

## Fuera de este módulo

- Canales, plugin de Obsidian y embeddings.
- Git dentro del vault del usuario.

# Plan — Módulo 4 `cli-channel`

Spec: [`specs/SPEC-cli-channel.md`](../specs/SPEC-cli-channel.md).

```text
M4-T1 rich, entrypoint, .env y CLISettings
  → M4-T2 Paneles de rich
    → M4-T3 Subcomandos, chat y REPL
```

Cada tarea es un PR. No se abre la siguiente con la anterior en rojo.

## Decisiones que las tareas tienen que respetar

- `argparse` y un lector de `.env` en la biblioteca estándar. `rich` se declara en `pyproject.toml`. No entra otro framework ni `python-dotenv`.
- El entrypoint es `assistant = obsidian_okf_assistant.channels.cli:main`.
- Aprobar, rechazar y reconciliar llaman a `AssistantRuntime`. El canal no escribe el vault.
- `assistant chat` sincroniza al entrar. `--no-sync` lo saltea.
- Una `ApprovalCard` nueva se renderiza aparte, con el `unified_diff` exacto, el `command_id` y el comando para aprobar o rechazar.
- `load_optional_assistant_config` lee `.assistant/cli.env` si existe. `assistant init` queda fuera de este módulo.

## Fuera de este módulo

- `assistant init`, `messaging-bridge` y `obsidian-plugin`.
- Git dentro del vault del usuario.
- Dependencias nuevas además de declarar `rich`.

# Plan — Módulo 6 `obsidian-plugin`

Spec: [`specs/SPEC-obsidian-plugin.md`](../specs/SPEC-obsidian-plugin.md).

`messaging-bridge` sigue pendiente. Este módulo arranca después de `cli-channel` porque el plugin necesita la API local.

```text
M6-T1 fastapi, fixtures, schemas y auth
  → M6-T2 API local loopback
    → M6-T3 Plugin TypeScript y vitest de los fixtures
      → M6-T4 UI del plugin, sin escribir el vault
```

Cada tarea es un PR. No se abre la siguiente con la anterior en rojo. M6-T3 y M6-T4 no se implementan junto con M6-T1 y M6-T2.

## Decisiones que las tareas tienen que respetar

- `fastapi` y `uvicorn` van en `dependencies`, sin extra opcional.
- El servidor solo arranca en `127.0.0.1` o `localhost`.
- `ASSISTANT_API_TOKEN` vacío deja `/v1/` abierto en loopback. Si tiene valor, el header `X-Assistant-Token` se compara con `hmac.compare_digest`.
- `shared/fixtures/*.json` es el contrato. Python lo valida ya. Vitest entra en M6-T3.
- El plugin usa `requestUrl`, `createEl` y `textContent`. No usa `innerHTML` ni `app.vault.modify` / `delete`.

## Fuera de este módulo

- `messaging-bridge`.
- Git dentro del vault del usuario.
- Escritura directa del vault desde el plugin.

# Plan — Módulo 5 `messaging-bridge`

Spec: [`specs/SPEC-messaging-bridge.md`](../specs/SPEC-messaging-bridge.md).

Esta versión es solo GitHub Issues. Telegram queda afuera.

```text
M5-T1 Configuración fail-closed y SQLiteInboxStore
  → M5-T2 GitHubIssuesBridge y comentarios
    → M5-T3 Loop de polling, comandos y deduplicación
```

Cada tarea es un PR. No se abre la siguiente con la anterior en rojo.

## Decisiones que las tareas tienen que respetar

- Polling HTTPS saliente con `httpx`. Sin webhooks, sin puerto público y sin `PyGithub`.
- El proceso no arranca si faltan el token, el repo `owner/repo` o la lista de autores.
- Solo autores de la allowlist. Los comentarios con `<!-- obsidian-okf-assistant -->` se ignoran.
- Scopes por defecto `("work",)`, `provenance="github_bridge"` y `actor=github:{login}`.
- Una tarjeta `PREPARED` es un comentario aparte, con bloque `diff` y los comandos `/approve` y `/reject`.
- `messaging.sqlite3` recuerda el cursor y los eventos ya procesados.
- El token no aparece en logs ni en comentarios. El repo no es destino de secretos ni de datos confidenciales.

## Fuera de este módulo

- Telegram.
- Escritura directa del vault.
- Git dentro del vault del usuario.

# Plan — Onboarding

Spec: [`specs/SPEC-onboarding.md`](../specs/SPEC-onboarding.md) v2.

OB-T1 a OB-T4 quedaron cerradas con el cuestionario de seis bloques. La v2 lo reemplaza por tres pasos para un modelo local de 8B/9B. La mutación final sigue siendo una sola tarjeta `onboarding_commit`.

```text
OB-T1 … OB-T4 (cerradas, cuestionario de seis bloques)
OB2-T1 Modelos del esquema, normalización y lectura tolerante
  → OB2-T2 Conductor en el runtime, tarjeta y desvío side_task
    → OB2-T3 Tests offline de punta a punta
```

## Decisiones que las tareas tienen que respetar

- Fase A sin LLM: deja `INFRA_READY` y no escribe `_meta/schema.md`.
- Fase B: `capturing` → `reviewing` → `AWAITING_CONFIRMATION` → `COMPLETED`.
- Python guarda el texto y normaliza slugs. El modelo solo devuelve JSON, sin tools, en esa llamada.
- `side_task` usa las tools normales y no cambia `OnboardingState`.
- Un solo `approve_card` escribe `_meta/schema.md`, actualiza `assistant.yaml` y corre `sync_vault()`.
- No hay taxonomía nueva, ni alias, ni aristas distintas de las que el sync ya proyecta.
- El prefijo estático no cambia entre turnos y no lleva el estado del alta.
- Cero secretos hacia el modelo.

## Fuera de este plan

- Telegram.
- Git dentro del vault del usuario.
- Cambios a `concept_id`, `chunk_id` o `shared/fixtures`.

# Plan — Telegram Bridge

Spec: [`specs/SPEC-telegram-bridge.md`](../specs/SPEC-telegram-bridge.md).

El Módulo 5 queda como está: solo GitHub Issues. Telegram es otra tanda, al lado, con el mismo `SQLiteInboxStore`.

```text
TG-T1 Extra voice, settings, formato y transcripción
  → TG-T2 TelegramBridge, voz y tarjetas
    → TG-T3 Loop y alta en assistant init
```

Cada tarea es un PR. No se abre la siguiente con la anterior en rojo. TG-T3 no se implementa junto con TG-T1 y TG-T2.

## Decisiones que las tareas tienen que respetar

- Long-polling saliente con `httpx`. Sin webhooks, sin puerto y sin SDK de Telegram.
- `faster-whisper>=1.1` vive en el extra `voice`. `VoiceTranscriber` es el protocolo. El import de `faster_whisper` es perezoso.
- `TELEGRAM_ALLOWED_USER_IDS` vacío o inválido no arranca. `TELEGRAM_SCOPES` vacío deja `scopes=None`.
- `from.id` se verifica antes de bajar audio, llamar al runtime o responder.
- `/start`, `/help`, `/sync`, `/audit` y `/cards` no llaman al modelo.
- Una tarjeta `PREPARED` es un mensaje aparte. `ap:` y `rj:` caben en 64 bytes. `rc:` aparece si la mutación queda `UNCERTAIN`.
- El texto de Telegram no pasa de 4096 caracteres.
- `update:{update_id}` y `cb:{callback_query_id}` no se reprocesan después de un reinicio.
- El token y `/bot<token>/` no aparecen en logs ni en mensajes.
- El archivo temporal del audio se borra en `finally`.

## Fuera de TG-T1 y TG-T2

- `__main__.py` y `init_wizard.py` (TG-T3).
- Git dentro del vault del usuario.
- Cambios a `concept_id`, `chunk_id` o `shared/fixtures`.

# Plan — Tareas y recordatorios locales

Spec: [`specs/SPEC-reminders-and-tasks.md`](../specs/SPEC-reminders-and-tasks.md) v2.

TR-T1 a TR-T3 quedaron cerradas en SQLite. La v2 es vault-first: las dos notas son la fuente de verdad y SQLite queda para la fontanería.

```text
TR-T1 … TR-T3 (cerradas, solo SQLite)
TR2-T1 Vault-First y resync periódico
  → TR2-T2 Día sin hora, pending_reminder y skill
    → TR2-T3 Filtro de voz, Telegram y tick del runner
```

## Decisiones que las tareas tienen que respetar

- Catch-up de 24 h: se entrega si el atraso es menor; si llega a 24 h, `expired`.
- `claim_due_reminders` es at-most-once después de `fired`. Tres fallos pasan a `failed`.
- Hora naive se interpreta en la zona pedida o en `default_timezone`, se guarda en UTC y se rechaza si ya pasó.
- Título, notas y mensaje pasan por `redact_and_truncate` antes de persistir.
- Seis tools, sin `ApprovalCard`. Listar es `LOW`. Crear, completar, programar y cancelar es `MEDIUM`.
- La hora va en el bloque dinámico. El prefijo estático no cambia entre turnos.
- Un recordatorio solo se programa si la persona lo pidió.
- `_meta/tareas.md` y `_meta/recordatorios.md` son la fuente de verdad, editables a mano, con historial completo y sin backups.
- El grafo se resincroniza con `dirty` o con un cambio manual, y `VAULT_RESYNC_INTERVAL_SECONDS` (default 300).
- Un audio que `sanitize_transcript` descarta no entra al runtime.

## Fuera de TR-T1 y TR-T2

- El despacho en `telegram.py`, el runner y los subcomandos de la CLI (TR-T3).
- Google Calendar.
- Git dentro del vault del usuario.
- Cambios a `concept_id`, `chunk_id` o `shared/fixtures`.

# Plan — Orquestación de notas

Spec: [`specs/SPEC-note-orchestration.md`](../specs/SPEC-note-orchestration.md).

```text
NO-T1 Catálogo del esquema y andamiaje de áreas
  → NO-T2 Ruteo, capture_note y tarjetas move/merge
    → NO-T3 assistant organize y Telegram /organize
```

## Decisiones que las tareas tienen que respetar

- `<AreaFolder>/` y `<AreaFolder>/_index.md` se crean al aprobar el esquema y al arrancar si el archivo ya existe. Las subcarpetas de tipo se crean cuando entra una nota.
- El índice solo se reescribe entre los marcadores `assistant:index`. No hay backup de esa escritura.
- Un tag nuevo se acepta y se nombra en la respuesta.
- `/organize` emite una tarjeta por nota accionable. La confianza baja se queda en `Inbox/`.
- `shared/fixtures` no se toca. El prefijo estático no cambia entre turnos.

## Fuera de NO-T1 y NO-T2

- El subcomando de la CLI y `/organize` de Telegram (NO-T3).
- Git dentro del vault del usuario.
- Cambios a `concept_id`, `chunk_id` o `shared/fixtures`.

# Plan — Renombre en el vault

Spec: [`specs/SPEC-vault-rename.md`](../specs/SPEC-vault-rename.md).

```text
VR-T1 Plan de renombre y scope en SQLite
  → VR-T2 Tarjeta única propose_rename
    → VR-T3 Pruebas del circuito completo
```

## Decisiones que las tareas tienen que respetar

- Un renombre es una sola `ApprovalCard`. No se simula con escribir y borrar.
- `auto` resuelve área, después nota, después tag. La ambigüedad no emite tarjeta.
- La prosa del cuerpo de una nota normal no se reescribe. En tareas y recordatorios sí, por palabra completa.
- Los bloques de código cercados no se tocan.
- El chequeo de hashes es global y anterior a cualquier byte del vault.
- El prefijo estático no cambia entre turnos. `shared/fixtures` no se toca.
- Whisper queda afuera.

## Fuera de VR-T1 y VR-T2

- El set de pruebas de punta a punta (VR-T3).
- `voice.py` y `initial_prompt`.
- Git dentro del vault del usuario.

# Plan — Quickstart v0.1-beta

Spec: [`specs/SPEC-quickstart.md`](../specs/SPEC-quickstart.md).

```text
QS-T1 Mensaje de alta y filtro de embeddings
  → QS-T2 assistant start, API compartida y ./start.sh
    → QS-T3 Documentación y higiene del repo
```

## Decisiones que las tareas tienen que respetar

- El canal activo y la API local comparten un `AssistantRuntime` y un `threading.Lock`. `--no-api` no levanta la API.
- `./start.sh` no contiene lógica de arranque. Delega en `assistant start`.
- El preflight no imprime tokens. Un modelo de embeddings no puede quedar como modelo de chat.
- La API solo escucha en loopback.
- El primer mensaje de `capturing` es el texto descriptivo de la spec. `ask_more` no lo repite entero.
- Whisper y `initial_prompt` quedan afuera.

## Fuera de QS-T1 y QS-T2

- El cierre de README, quickstart y `.gitignore` (QS-T3).
- Git dentro del vault del usuario.
