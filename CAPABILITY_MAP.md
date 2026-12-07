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

Este repositorio es el bootstrap. La lógica de negocio de cada módulo entra con su spec en `specs/` y una tarea explícita en `tasks/`. La spec vigente del primer módulo es `specs/SPEC-okf-vault.md`.
