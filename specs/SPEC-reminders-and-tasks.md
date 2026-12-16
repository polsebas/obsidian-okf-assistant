# SPEC-reminders-and-tasks

Estado: aprobada, v2. Tres decisiones quedan cerradas:

1. La proyección offline son dos notas, `_meta/tareas.md` y `_meta/recordatorios.md`, escritas solo por Python. El modelo no las toca.
2. Las dos notas llevan el historial completo. No hay tope de días ni de ítems.
3. Esas escrituras no llaman a `sync_vault()` en cada cambio. Marcan `dirty`. Un tick periódico (`VAULT_RESYNC_INTERVAL_SECONDS`, default `300`) sincroniza el grafo solo si hubo cambios.

Google Calendar queda afuera. El modelo no inventa la hora de un aviso ni manda avisos que nadie pidió.

## Objective

Una lista de pendientes y una agenda de recordatorios por `scope`, en `.assistant/runtime.sqlite3`. El modelo usa seis tools. El despacho de un aviso es código determinista, una sola vez, con un catch-up de 24 horas.

## Tech Stack

- Python `>=3.11`. `zoneinfo.ZoneInfo` de la biblioteca estándar. Sin cliente de calendario y sin dependencia nueva.
- Pydantic v2, modelos congelados, en `agent/tasks_reminders.py`.
- Las tablas entran en el `SQLiteRuntimeStore` que ya abre `runtime.sqlite3` con WAL y foreign keys.
- El texto persistido pasa por `redact_and_truncate` de `memory/redaction.py`.
- El Ledger que ya escribe `ToolGateway` anota `TOOL_INVOKED` y `TOOL_SUCCEEDED`. No hay `ApprovalCard`.

## Commands

```bash
uv run ruff check src tests scripts
uv run mypy --strict src
uv run pytest
uv run python scripts/check_orphan_skills.py
```

TR-T3, y no antes, engancha el despacho en Telegram, el runner y la CLI.

## Project Structure

```text
src/obsidian_okf_assistant/agent/
  state_store.py         # user_tasks y reminders
  tasks_reminders.py     # modelos y TaskReminderService
  policy.py              # las seis tools, LOW o MEDIUM, sin tarjeta
  tools.py
  runtime.py             # reloj en el bloque dinámico
skills/onboarding-interview/SKILL.md
skills/task-and-reminders/SKILL.md
tests/agent/test_tasks_and_reminders.py
```

## Tablas

`user_tasks`: `id`, `title`, `scope`, `status`, `notes`, `created_at`, `completed_at`, `actor`.

`status` de una tarea: `pending`, `done`, `cancelled`.

`reminders`: `id`, `message`, `scope`, `due_at`, `timezone`, `target_channel`, `target_chat_id`, `status`, `attempts`, `created_at`, `fired_at`, `actor`.

`status` de un recordatorio: `scheduled`, `fired`, `cancelled`, `expired`, `failed`.

`due_at` y los timestamps se guardan en UTC, con el mismo formato que el resto del store. `timezone` conserva la zona con la que se interpretó el pedido. `attempts` arranca en 0.

## Servicio

`TaskReminderService` recibe el store, un `clock_fn` y `default_timezone`.

- `add_task`, `list_tasks`, `complete_task`.
- `schedule_reminder` acepta ISO-8601. Si no trae zona, se lee con `default_timezone` o con la zona explícita del pedido, y se convierte a UTC. Si el instante es `<= now_utc`, se rechaza.
- `list_reminders`, `cancel_reminder`. Solo se cancela uno que sigue `scheduled`.
- Título, notas y mensaje se redactan y se truncan antes del `INSERT`.

`claim_due_reminders(now_utc, *, target_channel="telegram", max_catchup_hours=24)` es una transacción:

1. Los `scheduled` de ese canal con `now_utc - due_at >= 24h` pasan a `expired`.
2. Devuelve los `scheduled` de ese canal con `due_at <= now_utc` y `attempts < 3`, ordenados por `due_at`.

Un atraso menor a 24 h se entrega. El texto del aviso, cuando lo arme TR-T3, tiene que decir la hora original. Esta v1 solo deja `due_at` y `timezone` en la fila para poder hacerlo.

`mark_reminder_fired` pasa a `fired` y guarda `fired_at`. Esa fila no vuelve a salir en un claim. `record_reminder_delivery_failure` suma un intento y, al llegar a 3, pasa a `failed`.

## Tools y reloj

Las seis tools ejecutan. No preparan tarjeta.

- `list_tasks` y `list_reminders`: `RiskClass.LOW`.
- `add_task`, `complete_task`, `schedule_reminder` y `cancel_reminder`: `RiskClass.MEDIUM`.

`AssistantRuntime` ya tiene reloj inyectable. Se suma `clock_fn` con el mismo papel y `timezone_name`. Si no hay zona, se usa `ASSISTANT_TIMEZONE` y, si falta, la zona local. Si ninguna sirve, `UTC`.

El prefijo estático no lleva la hora. El bloque dinámico agrega `[CURRENT_TIME: <iso_local> (<tz>)]`. Si el turno trae canal, también `[CHANNEL: target_channel=... target_chat_id=...]`, para que `schedule_reminder` entregue ahí y no invente un destino.

Cero proactividad no pedida: el modelo no ofrece ni programa un recordatorio si la persona no lo pidió.

## Skills

El alta v2 no pregunta metas ni tono. El default de `assistant.yaml` es tono `directo` y proactividad `reactive`: el modelo no ofrece ni programa un recordatorio si la persona no lo pidió.

`skills/task-and-reminders`: `name` igual al directorio. Pendientes con `add_task`, `list_tasks` y `complete_task`. `schedule_reminder` solo ante un pedido explícito. Si el pedido trae un día y no una hora, la tool recibe solo `YYYY-MM-DD`, no inventa la hora y no la esconde en `notes`. El runtime pregunta una sola vez: "¿A qué hora te aviso?".

## Despacho y comandos

TR-T3. Cada `poll_once` de Telegram, también dentro de `--adapter all` y bajo el mismo candado del runtime, llama a `dispatch_due_reminders`.

- Manda un solo `sendMessage` al `target_chat_id`.
- Si el atraso es de al menos un minuto y menor a 24 h, el texto dice la hora original: `Recordatorio (de las 10:00): ...`.
- Si el envío sale bien, la fila pasa a `fired` y el Ledger anota `TOOL_SUCCEEDED`.
- Si falla la red, suma un intento. Al tercero queda `failed`. El log no muestra el token ni `/bot<token>/`.
- Un atraso de 24 h o más no se manda: el claim lo deja `expired`.

El turno de texto o de voz lleva `target_channel="telegram"` y `target_chat_id` del chat. `/tasks`, `/done`, `/reminders` y `/cancel` son código, sin LLM, y un usuario fuera de la allowlist no los dispara. La CLI tiene `assistant tasks` y `assistant reminders` con el mismo criterio. `ASSISTANT_TIMEZONE` vacío usa la zona local.

## Proyección v2

`VaultOperationProjector` renderiza las dos notas con frontmatter `type: index`, `title`, `generated_by: obsidian-okf-assistant`, `readonly_projection: true` y `updated_at` local. El cuerpo avisa que se regeneran desde `.assistant/runtime.sqlite3`.

`_meta/tareas.md`: pendientes agrupados por `scope`, con `- [ ] #N Título`. Historial completo de `done` y `cancelled`, de más reciente a más antiguo, sin recorte: `- [x]` y `- [-]`.

`_meta/recordatorios.md`: programados por `due_at` ascendente, en hora local (`- ⏰ R1 YYYY-MM-DD HH:MM — Mensaje [scope]`). Historial completo de `fired`, `cancelled`, `expired` y `failed`, de más reciente a más antiguo.

La escritura valida con `ValidationEngine`, resuelve el path dentro del vault y, si el cuerpo cambió, reemplaza el archivo en forma atómica dentro de `_meta/` con `fsync` y `os.replace`. No crea `.assistant/backups/`. Un error de disco no toca SQLite y la proyección devuelve `False`. Si el texto no cambió, no reescribe.

`add_task` y `complete_task` proyectan tareas y marcan `dirty`. `schedule_reminder`, `cancel_reminder` y el despacho (`fired`, `expired`, `failed`) proyectan recordatorios y marcan `dirty`. Al abrir el runtime, `reconcile_projections()` escribe las notas si SQLite ya tiene filas. `maybe_sync_vault` llama a `sync_vault()` solo con `dirty` y el intervalo cumplido, o con `force=True`.

## Día sin hora

Si `due_at` es `YYYY-MM-DD` y esa fecha es hoy o después en la zona del asistente, se guarda un `pending_reminder` (TTL 30 minutos, mensaje redactado) con clave `(actor, target_chat_id)`. La tool no crea el aviso definitivo. El turno siguiente, antes del modelo y fuera del alta:

- "cancelá", "dejá", "olvidate" o "no importa" borra el pendiente;
- una hora reconocida (`9`, `a las 9`, `9:30`, `09:15`, `a las 14hs`, `18:00`, `9 de la mañana`, `3 de la tarde`, `8 de la noche`, `mediodía`, `medianoche`) arma `YYYY-MM-DDTHH:MM:00` en esa zona;
- si esa hora ya pasó, el pendiente sigue y se pide otra hora futura;
- si es futura, se agenda, se limpia el pendiente, se proyecta la nota y se confirma sin llamar al modelo ni duplicar la tarea.

## Voz

`FasterWhisperTranscriber` transcribe con `vad_filter=True` y `condition_on_previous_text=False`. `sanitize_transcript` descarta vacío, menos de dos caracteres alfanuméricos, alucinaciones conocidas (incluida "Subtítulos por la comunidad de Amara.org") y una palabra o frase corta repetida cuatro veces o más que ocupe al menos el 80 % del texto. Telegram, si el filtro devuelve `None`, pide repetir el audio y no llama al runtime.

## Boundaries

- No Google Calendar, no OAuth y ninguna red para esto.
- El modelo no escribe `_meta/tareas.md` ni `_meta/recordatorios.md`.
- No cambiar `concept_id`, `chunk_id` ni `shared/fixtures`.

## Success Criteria

TR-T1 y TR-T2 están completos cuando:

- un alta filtra por `scope`, convierte una hora naive a UTC y rechaza un instante pasado;
- un secreto en el título o en el mensaje no queda en SQLite;
- un atraso menor a 24 h sigue `scheduled` y uno de 24 h o más queda `expired`;
- después de `fired`, el claim no lo devuelve; al tercer fallo queda `failed`;
- las seis tools anotan el Ledger y no crean tarjeta;
- dos turnos con distinta hora comparten el prefijo estático byte a byte y el bloque dinámico muestra la hora nueva.
