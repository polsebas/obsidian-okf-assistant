# SPEC-onboarding

Estado: aprobada. Dos decisiones quedan cerradas: la mutación final es una sola tarjeta `onboarding_commit`, y un turno de usuario con estado `INFRA_READY` arranca la entrevista solo.

Esta versión no abre un segundo agente. La entrevista corre sobre el Agente Universal. `assistant init` no llama al modelo. Ningún secreto, token ni contraseña entra al prompt, al borrador ni a los artefactos.

## Objective

Dos fases:

- **Fase A.** `assistant init` es determinista. Deja el directorio de datos, las bases y el estado `INFRA_READY`. No escribe `_meta/*.md` ni los YAML finales. No entrevista.
- **Fase B.** El primer turno `TurnOrigin.USER` con `INFRA_READY` pasa a `INTERVIEW_IN_PROGRESS` y sigue la skill `onboarding-interview`. Al cerrar los 6 bloques, una sola tarjeta aplica el lote.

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

`uv run assistant init` entra en OB-T3. No forma parte de OB-T1 ni de OB-T2.

## Project Structure

```text
src/obsidian_okf_assistant/agent/onboarding.py
src/obsidian_okf_assistant/agent/state_store.py
src/obsidian_okf_assistant/agent/approvals.py
src/obsidian_okf_assistant/agent/models.py
src/obsidian_okf_assistant/agent/policy.py
src/obsidian_okf_assistant/agent/tools.py
src/obsidian_okf_assistant/agent/runtime.py
skills/onboarding-interview/SKILL.md
tests/agent/test_onboarding_models.py
tests/agent/test_onboarding_runtime.py
```

`init_wizard.py` queda para OB-T3.

## Estados y bloques

`OnboardingStatus`: `NOT_STARTED`, `INFRA_READY`, `INTERVIEW_IN_PROGRESS`, `AWAITING_CONFIRMATION`, `COMPLETED`.

`OnboardingBlockId`, en este orden: `domains`, `methodology`, `goals`, `routines`, `style`, `governance`.

`OperationalRigidity`: `chaotic`, `semi_structured`, `rigid`.

`ProactivityLevel`: `reactive` (default), `gentle`, `accountability`.

Un bloque está completo solo si tiene sus campos obligatorios:

| Bloque | Obligatorio |
| --- | --- |
| `domains` | al menos un dominio con `slug` kebab-case y `title` |
| `methodology` | `rigidity` |
| `goals` | al menos una meta con `slug` y `statement` |
| `routines` | `cadence` |
| `style` | `tone`. `proactivity_level` sale `reactive` si no se elige otro |
| `governance` | `approval` |

`max_reasks = 2` por bloque. El contador vive en el borrador, no en el prompt estático.

## Extracción

`apply_patch` actualiza cada bloque presente en el patch, aunque no sea el bloque en curso. Después marca completos los que ya cubren sus campos y deja `current_block` en el primer bloque incompleto.

Si `increment_reask=True`, suma uno al bloque que estaba en curso al entrar. Cuando ese contador llega a 2 y el bloque sigue incompleto, lo cierra con defaults seguros (`TBD`, rigidez `semi_structured`, aprobación `human`) y la observación trae `action = "advance_with_defaults"`.

Con los seis bloques completos, `ready_for_summary = True`.

## Tarjeta única

`propose_onboarding_commit` no escribe el vault ni `.assistant/*.yaml`. Solo deja una `ApprovalCard` `PREPARED`:

- `operation = "onboarding_commit"`
- `source_path = "_meta/onboarding-bundle"`
- `approved_payload_hash` igual al SHA-256 canónico del lote
- `unified_diff` con las cuatro notas y los tres YAML
- la tarea pasa a `WAITING`
- el onboarding pasa a `AWAITING_CONFIRMATION`

`approve_card` revalida TTL y hash, anota `TOOL_INVOKED` antes de tocar disco y, en un solo consumo:

1. escribe `_meta/domains.md`, `_meta/goals.md`, `_meta/routines.md` y `_meta/profile.md` por `VaultRepository`, con frontmatter YAML válido;
2. escribe de forma atómica `.assistant/assistant.yaml`, `.assistant/vault_config.yaml` y `.assistant/governance.yaml`;
3. proyecta hechos y restricciones a `MemoryEngine` con `authority = "user_onboarding"` y `scope` del dominio;
4. corre `sync_vault()`;
5. deja `OnboardingStatus.COMPLETED`, `MutationStatus.SUCCEEDED` y `TOOL_SUCCEEDED`.

Las categorías del lote son `FACT`, `DECISION`, `USER_PREFERENCE`, `BUSINESS_CONSTRAINT` y `POLICY_CONSTRAINT`.

`reject_card` sobre esa operación vuelve a `INTERVIEW_IN_PROGRESS` y no borra el borrador.

`write` y `delete` siguen igual. `shared/fixtures/*.json` no gana campos.

## Arranque automático

En `run_turn`, un origen `USER` con estado `INFRA_READY` pasa a `INTERVIEW_IN_PROGRESS` antes de armar el contexto. Un turno `AUTONOMOUS` no cambia ese estado.

Mientras el estado es `INTERVIEW_IN_PROGRESS` o `AWAITING_CONFIRMATION`, el bloque dinámico lleva `[ONBOARDING_STATE: ...]` con el bloque en curso, los completos, los campos faltantes y `reask_count`, y pide cargar `onboarding-interview`. El prefijo estático no se reescribe.

## Skill

`skills/onboarding-interview/SKILL.md` sigue agentskills.io: `name`, `description` y `metadata.version`. El cuerpo usa tono de equipo y recorre los seis bloques. Desde el primer mensaje invita a un audio corto o a texto libre, y antes de avanzar o repreguntar devuelve en una o dos frases lo que entendió. El diagnóstico pregunta, en lenguaje cotidiano, cómo se organiza hoy cada frente (cuaderno, chat, planilla, correo, de memoria) y propone una capa más simple sin nombrar ni imponer una herramienta. Los ejemplos de metas cubren empleo, trabajo independiente, estudio, casa y proyecto propio; un orden operativo simple cierra el bloque sin repregunta. El estilo guarda `tone` y `proactivity_level` (`reactive` por defecto: no escribe ni sugiere nada que no le pidan). Los términos `vault`, `slug`, `frontmatter`, `Inbox/`, `scope` y `YAML` quedan para las tools y no se dicen en la conversación. Extrae datos de otros bloques si aparecen, manda un desvío a `create_inbox_note` sin mover el checkpoint y repregunta como máximo dos veces. El cierre es un resumen titulado Mapa de Operación Personal y una sola llamada a `propose_onboarding_commit`.

## Lenguaje del init

`assistant init` habla en castellano cotidiano. No nombra Obsidian, vault, frontmatter ni los nombres internos de modelos o de perfiles. Primero pregunta si ya hay una carpeta de notas; si no, crea `~/assistant-notes`. El permiso se elige con frases de todos los días y se guarda como `conservative`, `strict` o `agile`. Modelos, GitHub y Telegram quedan al final, cada uno con default "ahora no" (`[s/N]`). La escritura de `.env` sigue atómica en `0600`, el rerun es idempotente, `--reset-interview` vuelve a `INFRA_READY` y ningún token se imprime.

Si se activa Telegram, el número puede quedar vacío para detectarlo en la prueba. Esa prueba es la misma que `uv run assistant telegram-check`: `getMe`, `getWebhookInfo` (y `deleteWebhook` con `drop_pending_updates=false` si se pide sacar el webhook), espera de un mensaje real, `sendMessage` de confirmación y avance del cursor en `SQLiteInboxStore` para no reprocesar ese mensaje. Si el `from.id` no está en la lista, el asistente ofrece guardar el número detectado. El `.env` sigue en `0600` y el token no se imprime. El puente, al arrancar, loguea en consola el adaptador y descarta con `WARNING` un `user_id` fuera de la allowlist, sin filtrar el token. El detalle está en `specs/SPEC-telegram-bridge.md`.

Al compilar, `proactivity_level` queda en `_meta/profile.md` (estilo y límites de interacción), en `.assistant/assistant.yaml` junto a `tone`, `language` y `verbosity`, y como `USER_PREFERENCE`. Si es `reactive`, el texto dice que no escribe ni ofrece nada por iniciativa propia, salvo un pedido o un recordatorio explícito.

## Tools

- `save_onboarding_progress`: `RiskClass.LOW`. Solo actualiza el borrador en SQLite y devuelve la observación en JSON.
- `propose_onboarding_commit`: `RiskClass.HIGH`. Solo prepara la tarjeta.

## Cero secretos

El compilador no lee el entorno. El bloque dinámico, la skill y los YAML no piden ni copian tokens, contraseñas ni claves. Un valor que esté en el entorno no puede aparecer en el lote solo porque el proceso lo tenga.

## Boundaries

- No implementar `init_wizard.py` en OB-T1 ni OB-T2.
- No escribir `_meta` ni los YAML finales antes de `approve_card`.
- No cambiar `concept_id`, `chunk_id` ni los fixtures compartidos.
- No correr `git` dentro del vault.

## Success Criteria

- Un slug inválido no entra al borrador.
- Un patch de varios bloques salta los que ya están completos.
- La segunda repregunta cierra el bloque con defaults.
- El borrador sobrevive a cerrar y reabrir `runtime.sqlite3`.
- El mismo borrador compila siempre los mismos cuatro Markdown, tres YAML y el mismo hash.
- `INFRA_READY` más un turno de usuario arranca la entrevista sin cambiar un byte del prefijo estático.
- Una nota de Inbox en medio de la entrevista no suma `reask_count` ni pierde el bloque.
- Hasta `approve_card`, el vault y los YAML quedan intactos. Después, el lote está en disco, los hechos se consultan por `scope` y el estado es `COMPLETED`.
- Rechazar la tarjeta vuelve a `INTERVIEW_IN_PROGRESS` con el borrador igual.
