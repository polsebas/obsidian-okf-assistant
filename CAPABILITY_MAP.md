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

La frase «este repositorio es el bootstrap y la única spec vigente es `specs/SPEC-okf-vault.md`» es el alcance histórico de la fase inicial. Esos módulos ya están construidos. El contrato vigente de lo que se sumó después está en:

- `specs/SPEC-onboarding.md` — `assistant init` y la entrevista.
- `specs/SPEC-telegram-bridge.md` — canal Telegram. GitHub Issues sigue siendo opcional.
- `specs/SPEC-reminders-and-tasks.md` — pendientes, recordatorios y los subcomandos `assistant tasks` / `assistant reminders`.

Cada cambio nuevo sigue entrando con una spec en `specs/` y una tarea en `tasks/`.
