# SPEC-onboarding

Estado: aprobada, v2. Tres decisiones quedan cerradas:

1. La nota semilla es `_meta/schema.md`, con frontmatter `type: index` y `tags: [...]`. Las áreas y las relaciones se escriben con `#tags` y `[[wikilinks]]` para que `sync_vault()` las indexe con lo que el repo ya consume (`HAS_TYPE`, `TAGGED_WITH`, `LINKS_TO` si el destino existe).
2. No hay skill de entrevista. `skills/onboarding-interview/` no existe.
3. Durante el alta se puede capturar en paralelo (`create_inbox_note`, `add_task` y el resto de tools) con un desvío `side_task`. Esa llamada no mezcla tools con la extracción JSON.

No se crea `vault/taxonomy.py`. No se agregan alias, `tag_pending` ni `allowed_types` al validador. No se agregan aristas nuevas al grafo.

`assistant init` no llama al modelo. Ningún secreto entra al prompt, al borrador ni a los artefactos.

## Objective

Dos fases:

- **Fase A.** `assistant init` es determinista. Deja el directorio de datos, las bases y el estado `INFRA_READY`. No escribe `_meta/schema.md` ni `.assistant/assistant.yaml`. No entrevista.
- **Fase B.** Python conduce tres pasos. El modelo local solo responde JSON en una llamada acotada, sin tools. La persona corrige un árbol. Una sola tarjeta `onboarding_commit` escribe la semilla.

## Tech Stack

- Python `>=3.11`, Pydantic v2 con modelos congelados.
- SQLite de `runtime.sqlite3` para el borrador. La memoria sigue en `memory.sqlite3`.
- Sin dependencias nuevas.
- Tests sin Ollama y sin red.

## Commands

```bash
uv run ruff check src tests scripts
uv run mypy --strict src
uv run pytest
uv run python scripts/check_orphan_skills.py
```

## Project Structure

```text
src/obsidian_okf_assistant/agent/onboarding.py
src/obsidian_okf_assistant/agent/state_store.py
src/obsidian_okf_assistant/agent/approvals.py
src/obsidian_okf_assistant/agent/policy.py
src/obsidian_okf_assistant/agent/tools.py
src/obsidian_okf_assistant/agent/runtime.py
tests/agent/test_onboarding_models.py
tests/agent/test_onboarding_runtime.py
```

## Fase B

`OnboardingStatus` se conserva: `NOT_STARTED`, `INFRA_READY`, `INTERVIEW_IN_PROGRESS`, `AWAITING_CONFIRMATION`, `COMPLETED`.

`OnboardingPhase`: `capturing`, `reviewing`.

El borrador es `SchemaDraft`: áreas (`id`, `label`, `tags`) y relaciones (`source`, `target`, `note`). `raw_inputs` guarda lo que la persona dijo, ya redactado. No hay seis bloques, ni `reask_count`, ni relleno `TBD`, ni efecto espejo, ni `save_onboarding_progress`.

Un turno `USER` con `INFRA_READY` pasa a `INTERVIEW_IN_PROGRESS` y `capturing`. Un turno `AUTONOMOUS` no cambia ese estado. El prefijo estático no se reescribe y no lleva `[ONBOARDING_STATE]`.

En `capturing`:

- El primer mensaje, y un saludo corto, es este texto. No usa el modelo y no repite lo que dijo la persona:

  ```text
  ¡Hola! Antes de empezar, armemos juntos tu espacio de trabajo en un minuto. Podés responderme con un audio corto o por texto, sin preocuparte por el orden.

  Contame brevemente cómo se reparte tu semana:
  • Qué trabajos, clientes, estudios u obligaciones fijas tenés hoy (si tenés más de un trabajo o proyecto, nombrá cada uno por separado).
  • Qué temas personales o de casa querés llevar aparte.
  • 2 o 3 cosas concretas que solés necesitar anotar o recordar (por ejemplo: pendientes de un trabajo, seguimientos, trámites, ideas o recordatorios).

  Con eso te armo un primer esquema ordenado para que lo revises y ajustemos lo que haga falta.
  ```

- Si la persona ya contestó y el modelo pide `ask_more`, o el `propose` no trae áreas, la repregunta es corta y concreta. No vuelve a pegar el bloque inicial.
- Si hay contenido, una sola llamada pide `{"action": "propose" | "ask_more" | "side_task", "areas": [...], "relations": [...]}`.
- `propose` guarda el texto en `raw_inputs`, normaliza el borrador en Python, pasa a `reviewing` y devuelve el árbol.
- `side_task` corre el turno normal de tools y no toca `OnboardingState`. Al final recuerda que se puede seguir con el esquema.

En `reviewing`:

- Una sola llamada pide `{"action": "confirm" | "revise" | "side_task", "areas": [...], "relations": [...]}` junto con el borrador actual.
- `confirm` prepara la tarjeta y pasa a `AWAITING_CONFIRMATION`.
- `revise` guarda el texto, normaliza, persiste y vuelve a mostrar el árbol.
- `side_task` es el mismo desvío, sin cambiar `SchemaDraft`.

Si el JSON no sirve, hay un reintento con un prompt de reparación. Si vuelve a fallar, se conserva la fase y se pide una aclaración corta.

## Normalización

`normalize_slug` pasa a minúsculas, quita diacríticos, cambia espacios y guiones bajos por `-` y deja solo `[a-z0-9-]`.

`normalize_schema_draft` deduplica áreas y tags, descarta autoenlaces y relaciones con un extremo que no sea un área o un tag del borrador, y corta en 8 áreas, 8 tags por área y 12 relaciones.

`render_schema_tree` habla en castellano cotidiano. Muestra áreas, `#tags` y relaciones `#a ↔ #b`. No dice vault, frontmatter ni slug. Cierra con qué sacar, agregar o cambiar, y que "listo" confirma.

## Tarjeta única

`prepare_onboarding_commit` no escribe el vault ni `assistant.yaml`. Deja una `ApprovalCard` `PREPARED`:

- `operation = "onboarding_commit"`
- `source_path = "_meta/schema.md"`
- `approved_payload_hash` igual al SHA-256 canónico del lote
- `unified_diff` contra el archivo actual, si existe
- `expected_sha256` del archivo actual, o nulo si no existe
- la tarea pasa a `WAITING`
- el onboarding pasa a `AWAITING_CONFIRMATION`

`approve_card` revalida TTL y hash, anota `TOOL_INVOKED` antes de tocar disco y, en un solo consumo:

1. escribe `_meta/schema.md` por `VaultRepository`;
2. actualiza `.assistant/assistant.yaml` con `tone: directo` y `proactivity_level: reactive`, sin borrar las otras claves;
3. corre `sync_vault()`;
4. deja `OnboardingStatus.COMPLETED` y `MutationStatus.SUCCEEDED`.

`reject_card` vuelve a `INTERVIEW_IN_PROGRESS` con `phase=reviewing` y no borra el borrador.

Un `onboarding_state` viejo, de los seis bloques, no rompe la lectura. Si el estado guardado era `COMPLETED`, sigue `COMPLETED`. Si no, queda `INFRA_READY` y `capturing`.

## Lenguaje del init

`assistant init` habla en castellano cotidiano. No nombra Obsidian, vault, frontmatter ni los nombres internos de modelos o de perfiles. Primero pregunta si ya hay una carpeta de notas; si no, crea `~/assistant-notes`. El permiso se elige con frases de todos los días y se guarda como `conservative`, `strict` o `agile`. Modelos, GitHub y Telegram quedan al final, cada uno con default "ahora no". La escritura de `.env` sigue atómica en `0600`, el rerun es idempotente, `--reset-interview` vuelve a `INFRA_READY` y ningún token se imprime.

## Cero secretos

El compilador no lee el entorno. El prompt acotado recibe el texto ya redactado. Un valor que esté en el entorno no puede aparecer en `_meta/schema.md` solo porque el proceso lo tenga.

## Boundaries

- No crear `vault/taxonomy.py`.
- No agregar alias, `tag_pending` ni `allowed_types`.
- No agregar aristas distintas de las que `sync_vault()` ya proyecta.
- No escribir `_meta/schema.md` ni `assistant.yaml` antes de `approve_card`.
- No cambiar `concept_id`, `chunk_id` ni los fixtures compartidos.
- No correr `git` dentro del vault.

## Success Criteria

- Un saludo no se repite: sale una sola pregunta abierta.
- Una respuesta libre produce un árbol. Una corrección lo actualiza. "Listo" deja una sola tarjeta.
- Hasta `approve_card` no se escribe `_meta/schema.md` ni `.assistant/assistant.yaml`.
- Después, la nota pasa `ValidationEngine`, `sync_vault()` la indexa y el estado es `COMPLETED`.
- `side_task` en `capturing` y en `reviewing` puede crear una nota de Inbox o una tarea sin perder el borrador.
- Un JSON roto se reintenta una vez y no entra en un bucle.
- Rechazar la tarjeta vuelve a `reviewing` con el mismo `SchemaDraft`.
- Cerrar y reabrir el runtime retoma `reviewing` con el mismo árbol.
- Un JSON viejo de seis bloques no lanza al leer `onboarding_state`.
