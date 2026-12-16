# SPEC-agent-core

Estado: aprobada como contrato del Módulo 3. M3-T1 y M3-T2 pueden implementarse con esta spec. M3-T3 y M3-T4 esperan su turno.

Este módulo no escribe notas por su cuenta: toda mutación del vault pasa por `VaultRepository` después de la compuerta. No corre `git` dentro del vault. No arrastra `chromadb`, `onnxruntime` ni `sentence-transformers`.

## Objective

Un solo agente universal, en Agno, con la sesión de runtime separada de la memoria semántica.

- Sesión y estado operativo en `.assistant/runtime.sqlite3`.
- Memoria (`M_fac`, pasajes, ledger) sigue en `.assistant/memory.sqlite3`. No se mezclan los archivos.
- El modelo sale de una escalera `router → primary → heavy`. El proveedor base es Ollama. La factory queda abierta para otros proveedores.
- La frontera de una mutación es `ToolGateway → PolicyEngine (PEP/PDP) → ApprovalService / VaultRepository → MemoryEngine (Ledger)`.

El prompt no es la garantía. El muro está en el store de estados, en el PDP y en el consumo único de la tarjeta.

## Tech Stack

- Python `>=3.11`.
- Agno, con `agno.models.ollama.Ollama` para el proveedor `ollama`.
- El paquete `ollama>=0.4`, que Agno importa al construir ese modelo.
- SQLite de la biblioteca estándar, con `journal_mode=WAL` y `foreign_keys=ON` en `runtime.sqlite3`.
- Pydantic v2, modelos congelados.
- Tests del módulo sin un servidor Ollama en marcha.

## Commands

```bash
uv run ruff check
uv run mypy --strict src
uv run pytest
uv run python scripts/check_orphan_skills.py
```

Variables en `.env.example`: las de Ollama que ya existen, más `APPROVAL_TTL_SECONDS=86400`. El código de biblioteca recibe `RuntimeConfig`; no lee el entorno por su cuenta.

## Project Structure

```text
src/obsidian_okf_assistant/agent/
  errors.py          # M3-T1
  models.py          # M3-T1
  state_store.py     # M3-T1 SQLiteRuntimeStore
  skills_loader.py   # M3-T2
  model_ladder.py    # M3-T2
  policy.py          # M3-T3 PolicyEngine y ToolGateway
  approvals.py       # M3-T3 ApprovalService
  tools.py           # M3-T4 catálogo tipado, solo vía ToolGateway
  runtime.py         # M3-T4 AssistantRuntime
tests/agent/
```

## Code Style

- `from __future__ import annotations` en cada módulo.
- `ConfigDict(frozen=True)` en los modelos de dominio.
- `mypy --strict`.
- Transiciones ilegales lanzan `InvalidStateTransitionError` y no escriben la fila.
- `except Exception: pass` está prohibido.

## Frontera

Orden fijo para una mutación de nota:

1. `ToolGateway` arma el pedido. No toca el vault.
2. `PolicyEngine` es PEP y PDP. Si hay una mutación bloqueante sobre el mismo `source_path` (`DISPATCHED`, `UNCERTAIN`, `MANUAL_REVIEW`), niega con `PolicyDeniedError`.
3. `ApprovalService` deja la mutación en `PREPARED` y emite una `ApprovalCard`. El dispatch solo ocurre con tarjeta vigente, no consumida, `approved_payload_hash` igual al payload y `expected_sha256` coherente.
4. `VaultRepository` ejecuta la escritura o el borrado.
5. `MemoryEngine.record_tool_event` anota el resultado en el Ledger. Si el Ledger falla, la operación es fail-closed: no se degrada el modelo ni se sigue en autonomía.

## Estados

`TaskStatus` y `MutationStatus` no se mezclan.

### Tareas

`CREATED`, `RUNNING`, `WAITING`, `RECONCILING`, `SUCCEEDED`, `FAILED`, `CANCELLED`, `EXPIRED`.

Transiciones válidas (`TASK_TRANSITIONS`):

| Desde | Hacia |
| --- | --- |
| `CREATED` | `RUNNING`, `CANCELLED` |
| `RUNNING` | `WAITING`, `RECONCILING`, `SUCCEEDED`, `FAILED`, `CANCELLED` |
| `WAITING` | `RUNNING`, `EXPIRED`, `CANCELLED`, `FAILED` |
| `RECONCILING` | `RUNNING`, `WAITING`, `SUCCEEDED`, `FAILED`, `CANCELLED` |
| `SUCCEEDED`, `FAILED`, `CANCELLED`, `EXPIRED` | ninguna |

### Mutaciones

`CREATED`, `PREPARED`, `DISPATCHED`, `SUCCEEDED`, `REJECTED_NO_EFFECT`, `UNCERTAIN`, `COMPENSATING`, `COMPENSATED`, `MANUAL_REVIEW`.

`CREATED → DISPATCHED` es ilegal. Hay que pasar por `PREPARED`.

| Desde | Hacia |
| --- | --- |
| `CREATED` | `PREPARED`, `REJECTED_NO_EFFECT` |
| `PREPARED` | `DISPATCHED`, `REJECTED_NO_EFFECT` |
| `DISPATCHED` | `SUCCEEDED`, `UNCERTAIN`, `REJECTED_NO_EFFECT` |
| `UNCERTAIN` | `COMPENSATING`, `MANUAL_REVIEW`, `SUCCEEDED`, `REJECTED_NO_EFFECT` |
| `COMPENSATING` | `COMPENSATED`, `MANUAL_REVIEW` |
| `MANUAL_REVIEW` | `COMPENSATING`, `SUCCEEDED`, `REJECTED_NO_EFFECT` |
| `SUCCEEDED`, `REJECTED_NO_EFFECT`, `COMPENSATED` | ninguna |

`RiskClass`: `LOW`, `MEDIUM`, `HIGH`. `TurnOrigin`: `USER`, `AUTONOMOUS`.

## ApprovalCard

La aprobación se muestra como tarjeta, no como un chat.

Campos: `command_id`, `approved_payload_hash`, `expected_sha256`, `unified_diff`, alta y vencimiento. El TTL por defecto es 24 horas: `APPROVAL_TTL_SECONDS=86400`, también `RuntimeConfig.approval_ttl_seconds`.

Consumo único: `consume` escribe `consumed_at` una sola vez. La segunda vez, o si ya venció, es `ApprovalError` y la fila no se vuelve a marcar. Una tarjeta vencida o consumida no aparece en las pendientes.

## UNCERTAIN

Si el efecto en disco no se puede afirmar, la mutación queda en `UNCERTAIN` y la tarea en `RECONCILING`. El PDP bloquea otra mutación del mismo `source_path`. No hay reintento ciego.

La reconciliación es determinista, *read-after-write*: se vuelve a leer el archivo y no se reintenta la escritura.

- En una escritura, si el SHA-256 del archivo es `proposed_sha256`: `SUCCEEDED`, sync del vault y la tarea vuelve a `RUNNING`.
- Si el archivo sigue en `expected_sha256`, o no existe cuando `expected_sha256` era nulo: `REJECTED_NO_EFFECT` y la tarea vuelve a `RUNNING`.
- En un borrado, si el origen ya no está y `.trash/<source_path>` conserva `expected_sha256`: `SUCCEEDED`. Si el origen sigue intacto y no está en la papelera: `REJECTED_NO_EFFECT`.
- Cualquier otro caso, o `sla_expired`, queda en `MANUAL_REVIEW` y la tarea en `WAITING`. `RECONCILING → WAITING` existe para ese estacionamiento.

Esa máquina se implementa en M3-T3. M3-T1 solo deja los estados y el bloqueo por path en el store.

## SkillsLoader

Skills en `skills/<name>/SKILL.md`, contrato `agentskills.io`.

- El directorio es `kebab-case` y coincide con el `name` del frontmatter.
- Existe `metadata.version`.
- Nivel 1: `render_level1_catalog()` devuelve solo `name` y `description`, ordenados alfabéticamente por `name`. Sin timestamps ni versión. El string es estable para poder cachear el prefijo del prompt.
- Nivel 2: `load_level2(name)` devuelve el cuerpo de `SKILL.md` cuando hace falta.
- Nivel 3: `load_level3_resource(name, relative_path)` lee un archivo de la skill solo si está referenciado en su `SKILL.md` y el path resuelto queda dentro de `skills/<name>/`. `..` y un symlink que salga de la carpeta son `SkillLoadError`.

## ModelLadder

`ModelTier`: `ROUTER`, `PRIMARY`, `HEAVY`.

`ModelSpec`: `provider`, `model_id`, `host`.

`ModelFactory` tiene un registro de proveedores. El default `ollama` construye `agno.models.ollama.Ollama` con `temperature=0.0` (`options={"temperature": 0.0}`), `id=model_id` y `host`. Otro proveedor se registra sin tocar el núcleo.

La escalera intenta el peldaño pedido y, si hace falta, el siguiente: `router → primary → heavy`.

Si un modelo dice que no puede usar herramientas (`does not support tools`, HTTP 400), el turno prueba el siguiente id de esa lista sin repetir el mismo nombre. Si ninguno sirve, la respuesta nombra uno que sí: un modelo ya instalado que no sea de embeddings, o `qwen3:8b` / `llama3.1:8b` para bajar con `ollama pull`.

Circuit breaker por peldaño, ante error técnico de proveedor: timeout, conexión rechazada o HTTP 5xx. El peldaño queda abierto un cooldown y el llamado pasa al siguiente disponible.

Fail-closed: si la guarda de presupuesto o el Ledger lanzan `BudgetExceededError` o `MemoryPersistenceError`, no se abre el breaker y no se cambia de modelo. La excepción se propaga en el acto.

`RuntimeConfig.max_autonomous_turns` default `3`.

## Proactividad

Un turno `AUTONOMOUS` solo corre si la racha ya persistida es menor que `max_autonomous_turns`. Si la alcanzaría, `BudgetExceededError` y ese turno no se registra. Si el turno autónomo pide esperar una aprobación o una condición que la misma tarea tendría que producir, o la tarea ya está `WAITING`, `SelfWaitError`. Un turno `USER` corta la racha.

Si el presupuesto o el Ledger fallan, el turno se detiene. No hay otro intento con otro modelo.

## SQLiteRuntimeStore

Archivo: `{ASSISTANT_DATA_DIR}/runtime.sqlite3`.

Tablas: `tasks`, `mutations`, `approval_cards`, `autonomous_runs`.

- Actualizar `tasks.status` o `mutations.status` valida la transición en la misma transacción. Un salto ilegal no cambia la fila.
- Pendientes: tarjetas con `consumed_at` vacío y `expires_at` todavía en el futuro.
- Bloqueantes por `source_path`: mutaciones en `DISPATCHED`, `UNCERTAIN` o `MANUAL_REVIEW`.
- `record_turn` inserta el origen y devuelve la racha autónoma resultante, en una sola transacción.

## Testing Strategy

- `tests/agent/` con `tmp_path`. No usar el `.assistant` real ni un Ollama vivo.
- M3-T1: transiciones legales e ilegales, tarjeta de un solo uso, pendientes, bloqueo por path, racha autónoma, WAL.
- M3-T2: catálogo nivel 1 ordenado y sin timestamps, nivel 3 con `..` y symlink, breaker ante 5xx/timeout, y fail-closed ante `BudgetExceededError` y `MemoryPersistenceError`.
- M3-T3 y M3-T4 cubren la compuerta, `UNCERTAIN` y el agente cuando existan esas tareas.

## Boundaries

- No implementar canales ni el plugin.
- No llamar al modelo en los tests de M3-T1 y M3-T2.
- No escribir el vault desde el agente sin `VaultRepository`.
- No unir `runtime.sqlite3` con `memory.sqlite3`.

## Success Criteria

El módulo está completo cuando M3-T1 a M3-T4 están en verde y:

- `CREATED → DISPATCHED` no ocurre;
- una tarjeta no se consume dos veces y vence a las 24 horas por defecto;
- dos mutaciones no se despachan sobre el mismo path mientras una está `UNCERTAIN`;
- un 5xx baja de peldaño, y un fallo de presupuesto o de Ledger no;
- el catálogo de skills nivel 1 es estable y alfabético;
- la racha autónoma no pasa de `max_autonomous_turns`.
