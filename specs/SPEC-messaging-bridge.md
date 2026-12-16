# SPEC-messaging-bridge

Estado: aprobada como contrato del Módulo 5.

Alcance histórico de la fase inicial: esta versión es solo GitHub Issues y deja Telegram para otra iteración. Ese límite ya se superó. El canal Telegram vigente es `specs/SPEC-telegram-bridge.md`. El alta y los pendientes viven en `specs/SPEC-onboarding.md` y `specs/SPEC-reminders-and-tasks.md`. GitHub Issues sigue siendo opcional.

El puente no escribe ni borra notas. Toda mutación pasa por `AssistantRuntime`. No abre puertos. No usa webhooks. No corre `git` dentro del vault.

## Objective

Un bucle de polling HTTPS, saliente, contra un repositorio privado dedicado. Los issues de las personas autorizadas se convierten en turnos del asistente. Las tarjetas de aprobación se publican como comentarios, no como un párrafo del modelo.

## Tech Stack

- Python `>=3.11`.
- `httpx>=0.27`, declarado en `dependencies`. Ya está en `uv.lock`. No se usa `PyGithub` ni otro SDK.
- SQLite de la biblioteca estándar, `journal_mode=WAL` y `foreign_keys=ON`, en `{ASSISTANT_DATA_DIR}/messaging.sqlite3`.
- Pydantic v2, `GitHubBridgeSettings` congelado.
- Tests sin red y sin Ollama. El cliente HTTP es `httpx.MockTransport` y el runtime lleva un modelo scripted.

## Commands

```bash
uv run ruff check src tests scripts
uv run mypy --strict src
uv run pytest
uv run python scripts/check_orphan_skills.py
```

Arranque:

```bash
uv run python -m obsidian_okf_assistant.channels.messaging
uv run python -m obsidian_okf_assistant.channels.messaging --once
```

## Project Structure

```text
src/obsidian_okf_assistant/channels/messaging/
  config.py          # M5-T1 GitHubBridgeSettings, fail-closed
  inbox_store.py     # M5-T1 SQLiteInboxStore
  formatting.py      # M5-T2 comentarios y redacción del token
  github_issues.py   # M5-T2 GitHubIssuesBridge
  __main__.py        # M5-T3 loop, señales y backoff
  __init__.py
tests/channels/messaging/
```

El lector de `.env` es el de `channels/cli/config.py`. No hay un segundo parser.

## Identidad

- Repositorio: `GITHUB_BRIDGE_REPO=owner/repo`.
- Token: *Fine-Grained PAT* solo de Issues, lectura y escritura, en `GITHUB_BRIDGE_TOKEN`.
- Autores: `GITHUB_BRIDGE_ALLOWED_AUTHORS`, lista separada por comas, comparación sin distinguir mayúsculas.
- Sesión de cada issue: `gh-{owner}-{repo}-issue-{number}`.
- `scopes` por defecto `("work",)`, desde `GITHUB_BRIDGE_SCOPES`.
- `provenance="github_bridge"` queda en el título de la tarea.
- `actor=f"github:{login}"` en aprobar, rechazar y reconciliar.
- Intervalo: `GITHUB_POLL_INTERVAL_SECONDS=45`.

Si el token, el repositorio o la lista de autores están vacíos, o el repositorio no es `owner/repo`, el proceso no arranca.

## Polling

`GET /repos/{owner}/{repo}/issues?state=open&sort=updated&direction=asc`. Un issue con la clave `pull_request` no es un issue: se ignora.

Después, `GET /repos/{owner}/{repo}/issues/{number}/comments`.

Headers en cada llamado:

- `Authorization: Bearer <token>`
- `Accept: application/vnd.github+json`
- `X-GitHub-Api-Version: 2022-11-28`
- timeout explícito del cliente.

Se procesa el cuerpo del issue y cada comentario solo si:

- el autor está en la allowlist;
- el texto no contiene `<!-- obsidian-okf-assistant -->`;
- el par `(adapter, event_id)` no está en `processed_events`.

Ese marcador va al pie de todo comentario que publica el puente.

Los comandos `/sync`, `/audit`, `/cards`, `/approve <command_id>`, `/reject <command_id> [motivo]` y `/reconcile <command_id>` se ejecutan en código, sin LLM. El resto del texto es un `run_turn` con los scopes configurados.

## Cards-not-Chat

Cada `ApprovalCard` que el turno deja en `PREPARED` se publica en un comentario aparte. El diff va en un bloque ` ```diff `. Si el diff pasa el tope, se recorta y se cierra el bloque. El comentario incluye `/approve <command_id>` y `/reject <command_id> [motivo]`. `/reconcile <command_id>` se publica cuando la mutación está `UNCERTAIN`.

## Deduplicación

`SQLiteInboxStore` guarda:

- `bridge_cursors(adapter, cursor_value, updated_at)`
- `processed_events(adapter, event_id, processed_at)` con clave primaria `(adapter, event_id)`

Un evento marcado no se vuelve a ejecutar después de reiniciar el proceso.

## Errores y secreto

`httpx.TimeoutException`, `httpx.NetworkError` y HTTP 5xx reintentan con backoff de 2 segundos hasta 60. El resto no se enmascara.

Ningún log ni comentario publicado puede contener `GITHUB_BRIDGE_TOKEN`. Si el texto del error lo trae, se reemplaza por `[REDACTED]`.

DLP: ese repositorio no es un lugar para credenciales, tokens ni datos confidenciales del vault. El puente publica respuestas y diffs de notas.

## Boundaries

- No implementar Telegram en este módulo. Límite histórico de la fase GitHub. El contrato vigente es `specs/SPEC-telegram-bridge.md`.
- No recibir webhooks ni abrir un puerto.
- No escribir el vault desde `channels/messaging/`.
- No agregar `PyGithub`.

## Success Criteria

El módulo está completo cuando M5-T1 a M5-T3 están en verde y:

- sin autores, sin token o con un repo mal formado, no arranca;
- ignora pull requests, autores de afuera y comentarios propios;
- un issue permitido corre un turno con `scopes=("work",)`, publica la respuesta y una tarjeta con diff, y `/approve` aplica la mutación;
- el poll siguiente no repite ese trabajo;
- `/sync`, `/audit`, `/cards`, `/reject` y `/reconcile` no llaman al modelo;
- un 500 o un error de red que incluya el token no lo deja en el log ni en un comentario.
