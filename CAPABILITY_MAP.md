# Capability map

Módulos aprobados del template. Cada PR toca un solo módulo.

| Orden | Módulo | Responsabilidad |
| --- | --- | --- |
| 1 | `okf-vault` | Parseo de notas, `ValidationEngine`, escritura atómica, `ConceptChunk` e auditoría `unlinked`. |
| 2 | `memory-engine` | Separación `M_fac` / Ledger, pipeline `Redact → Truncate → Persist` hacia `M_pas`, y PPR sobre SQLite FTS5 (BM25). |
| 3 | `agent-core` | Escalera 1.0, Tool Gateway, PEP/PDP y Approval-Gated Execution. El LLM solo cubre tramos abiertos. |
| 4 | `cli-channel` | Canal local por línea de comandos, sobre `agent-core`. |
| 5 | `messaging-bridge` | Canal Telegram. GitHub Issues queda opcional y no es requisito para operar. |
| 5 | `obsidian-plugin` | Superficie dentro de Obsidian. El runtime del asistente sigue embebido y portable. |

## Orden de construcción

`okf-vault` → `memory-engine` → `agent-core` → `cli-channel` → `messaging-bridge`, `obsidian-plugin`

`messaging-bridge` y `obsidian-plugin` arrancan después de `cli-channel` y pueden avanzar en paralelo.

## Estado

**v0.1-beta** cierra la etapa preliminar. M1–M6 están construidos, y encima quedó:

- Onboarding v2: `assistant init` y el esquema en tres pasos (`specs/SPEC-onboarding.md`).
- Tareas y recordatorios en el vault (`specs/SPEC-reminders-and-tasks.md`).
- Orquestación de notas e `/organize` (`specs/SPEC-note-orchestration.md`).
- Renombre en cascada de un área, una nota o un tag (`specs/SPEC-vault-rename.md`).
- Quickstart: `./start.sh` y `assistant start` levantan el canal activo y la API local juntos (`specs/SPEC-quickstart.md`).

El canal Telegram está en `specs/SPEC-telegram-bridge.md`. GitHub Issues sigue siendo opcional.

La frase «este repositorio es el bootstrap y la única spec vigente es `specs/SPEC-okf-vault.md`» es solo el alcance histórico de la fase inicial.

Para v0.2 quedan el `initial_prompt` de Whisper, `/scope` con más de un trabajo, una taxonomía viva con alias y Google Calendar.

Cada cambio nuevo sigue entrando con una spec en `specs/` y una tarea en `tasks/`.
