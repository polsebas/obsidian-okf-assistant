# SPEC-obsidian-plugin

Estado: aprobada como contrato del Módulo 6. M6-T1 y M6-T2 se implementan con esta spec.

Alcance histórico de la fase inicial: M6-T3 y M6-T4 (el plugin TypeScript) esperaban su turno. Ese plugin ya está en `plugins/obsidian/`. Los contratos de producto posteriores a este canal son `specs/SPEC-onboarding.md`, `specs/SPEC-telegram-bridge.md` y `specs/SPEC-reminders-and-tasks.md`.

El canal no escribe el vault. Aprobar, rechazar, reconciliar y el turno delegan en `AssistantRuntime`. No corre `git` dentro del vault. El plugin de Obsidian no muta notas con `app.vault`.

## Objective

Una API local, solo en loopback, para que el plugin de Obsidian hable con el mismo runtime que el CLI.

- Los contratos que cruzan a TypeScript viven en `shared/fixtures/*.json`.
- Python los valida con pytest. El plugin los valida con vitest. En la fase inicial eso era el turno M6-T3.
- El servidor no escucha en otra interfaz que no sea la propia máquina.

## Tech Stack

- Python `>=3.11`.
- `fastapi>=0.115` y `uvicorn>=0.32` en `dependencies`. Sin extra opcional.
- Pydantic v2, DTOs congelados.
- `hmac.compare_digest` de la biblioteca estándar para el token.
- Plugin, más adelante, en `plugins/obsidian/`: `requestUrl` de Obsidian, DOM con `createEl` y `textContent`.

## Commands

```bash
uv run ruff check src tests scripts
uv run mypy --strict src
uv run pytest
uv run python scripts/check_orphan_skills.py
```

## Project Structure

```text
shared/fixtures/
  approval_card.json
  turn_response.json
  sync_report.json
  error_response.json
src/obsidian_okf_assistant/channels/local_api/
  schemas.py       # M6-T1 DTOs
  auth.py          # M6-T1 loopback y token
  app.py           # M6-T2 FastAPI
  __main__.py      # M6-T2 uvicorn, solo loopback
  __init__.py
plugins/obsidian/  # M6-T3 y M6-T4, fuera de este turno
```

La carga de vault, datos y modelos reutiliza `channels/cli/config.py`. No hay un segundo lector de `.env`.

## Loopback

`validate_loopback_host` acepta únicamente `127.0.0.1` y `localhost`. Cualquier otro valor, incluido `0.0.0.0`, es `ValueError` y el proceso no llama a `uvicorn.run`.

Variables en `.env.example`:

- `LOCAL_API_HOST=127.0.0.1`
- `LOCAL_API_PORT=18421`
- `ASSISTANT_API_TOKEN=`

## Token

Header `X-Assistant-Token`.

- Si `ASSISTANT_API_TOKEN` está definido y no está vacío, todos los endpoints bajo `/v1/` lo exigen. Falta o no coincide: `401`, comparado con `hmac.compare_digest`.
- Si está vacío o ausente, `/v1/` responde en loopback sin token.
- `GET /health` no pide token. Responde `{"status": "ok", "version": "0.1.0"}`.

El cuerpo de error no incluye el token ni un stacktrace.

## HTTP

| Método y ruta | Efecto |
| --- | --- |
| `GET /health` | Salud, sin auth. |
| `POST /v1/sync` | `runtime.sync_vault()`. |
| `GET /v1/audit/unlinked` | Notas sin enlaces de entrada. Solo lectura. |
| `POST /v1/chat/turns` | Un turno. Devuelve `reply`, tarjetas `PREPARED` nuevas, `sources` y `pruning`. |
| `GET /v1/cards` | `{pending, reconciling}`. |
| `POST /v1/cards/{command_id}/approve` | `approve_card`. |
| `POST /v1/cards/{command_id}/reject` | `reject_card`. |
| `POST /v1/cards/{command_id}/reconcile` | `reconcile_uncertain`. |

Errores de dominio, como `ErrorDTO` (`code`, `message` ya redactado):

| Excepción | HTTP | `code` |
| --- | --- | --- |
| `PolicyDeniedError` | 403 | `POLICY_DENIED` |
| Tarjeta o mutación inexistente | 404 | `NOT_FOUND` |
| `ApprovalError`, `VaultConflictError` | 409 | `CONFLICT` |
| `BudgetExceededError` | 429 | `BUDGET_EXCEEDED` |
| `UncertainMutationError` | 503 | `MUTATION_UNCERTAIN` |

## Plugin (M6-T3 y M6-T4)

En la fase inicial todavía no se implementaba. Ese límite es histórico: el código está en `plugins/obsidian/`. El contrato que quedó fijado sigue valiendo:

- TypeScript en `plugins/obsidian/`.
- HTTP con `requestUrl`.
- DOM con `createEl` y `textContent`. Prohibido `innerHTML`.
- Prohibido mutar archivos con `app.vault.modify` o `app.vault.delete`. La escritura pasa por esta API.

## Boundaries

- No implementar el plugin en el turno de M6-T1 y M6-T2. Límite histórico de esos dos turnos. El plugin ya existe.
- No escuchar fuera de loopback.
- No escribir el vault desde la API ni desde el plugin.
- No imprimir stacktraces ni el token.

## Success Criteria

M6-T1 y M6-T2 están completos cuando:

- los cuatro fixtures deserializan en los DTOs;
- `0.0.0.0` no arranca y `127.0.0.1` / `localhost` sí;
- sin token configurado, `/v1/cards` responde `200`;
- con token, `/v1/cards` responde `401` si falta o no coincide, `200` si coincide, y `/health` sigue en `200` sin header;
- el flujo sync → turno con tarjeta → listar → aprobar (`200`) → aprobar de nuevo (`409`) → rechazar → reconciliar está cubierto, junto con `403`, `404`, `429` y `503`.
