# SPEC-cli-channel

Estado: aprobada como contrato del Módulo 4. M4-T1, M4-T2 y M4-T3 se implementan con esta spec.

Alcance histórico de la fase inicial: esta spec no incluye `assistant init`, Telegram ni el plugin. Eso ya está construido. El contrato vigente es `specs/SPEC-onboarding.md`, `specs/SPEC-telegram-bridge.md` y `specs/SPEC-reminders-and-tasks.md`.

El canal no escribe el vault. Aprobar, rechazar y reconciliar delegan en `AssistantRuntime`. No corre `git` dentro del vault. No suma frameworks de CLI ni dependencias nuevas: `rich` ya está en `uv.lock` y se declara en `pyproject.toml`.

## Objective

Un CLI local, liviano, para operar el agente ya construido.

- `assistant chat` conversa y, si el turno deja una `ApprovalCard` en `PREPARED`, la muestra aparte del texto.
- `assistant cards` lista, muestra, aprueba, rechaza y reconcilia.
- `assistant sync`, `assistant audit` y `assistant skills` son lecturas o el sync que ya expone el runtime.

La tarjeta no se aprueba dentro del párrafo del modelo. El humano copia el comando, o usa el atajo del REPL.

## Tech Stack

- Python `>=3.11`.
- `argparse` de la biblioteca estándar.
- `rich`, dependencia directa. Sin Typer, Click ni otro framework de CLI.
- Lector de `.env` propio, en la biblioteca estándar. No se agrega `python-dotenv`.
- Pydantic v2, `CLISettings` congelado.
- Tests sin un servidor Ollama. El runtime de prueba recibe un modelo scripted.

## Commands

```bash
uv run assistant --help
uv run ruff check src tests scripts
uv run mypy --strict src
uv run pytest
uv run python scripts/check_orphan_skills.py
```

Entrypoint:

```toml
[project.scripts]
assistant = "obsidian_okf_assistant.channels.cli:main"
```

## Project Structure

```text
src/obsidian_okf_assistant/channels/cli/
  __init__.py    # reexporta main
  config.py      # .env, CLISettings y el gancho de assistant init
  render.py      # paneles puros sobre un Console
  app.py         # argparse y despacho
tests/channels/cli/
```

## Code Style

- `from __future__ import annotations` en cada módulo.
- `ConfigDict(frozen=True)` en `CLISettings`.
- `mypy --strict`.
- `render.py` no abre archivos ni arma el runtime. Recibe un `Console`.
- `except Exception: pass` está prohibido.

## Configuración

`load_dotenv` lee un archivo de texto:

- ignora líneas vacías y comentarios (`#`);
- acepta `CLAVE=valor` y el prefijo opcional `export `;
- si el valor está entre comillas simples o dobles, se las saca;
- si la clave ya está en el mapping (en particular en `os.environ`), no la pisa.

`CLISettings` carga, con default entre paréntesis cuando falta la variable:

| Variable | Uso |
| --- | --- |
| `OKF_VAULT_ROOT` | Directorio del vault. Obligatorio. Tiene que existir y ser un directorio antes de armar el runtime. |
| `ASSISTANT_DATA_DIR` | Datos del asistente. Si falta, `<cwd>/.assistant`. Se crea si no existe. |
| `OLLAMA_HOST` | Host del modelo (`http://127.0.0.1:11434`). |
| `LLM_MODEL_ROUTER` | Peldaño chico (`qwen3.5:3b`). |
| `LLM_MODEL_PRIMARY` | Peldaño medio (`qwen3.5:9b`). |
| `LLM_MODEL_HEAVY` | Peldaño pesado (`qwen3.5:14b`). |
| `APPROVAL_TTL_SECONDS` | TTL de la tarjeta (`86400`). |
| `MAX_AUTONOMOUS_TURNS` | Tope de la racha (`3`). |
| `OKF_SKILLS_ROOT` | Carpeta de skills (`<cwd>/skills`). |

Los paths relativos se resuelven contra el cwd del proceso.

`load_optional_assistant_config(assistant_dir)` es el punto de extensión. Lee `.assistant/cli.env` si existe, con las mismas reglas, y devuelve `{}` si no está. En la fase inicial este módulo no creaba ese archivo ni el subcomando `assistant init`. Ese límite es histórico: el alta vive en `specs/SPEC-onboarding.md`.

Una línea que no es comentario, ni está vacía, ni tiene `CLAVE=valor`, es error de configuración. El mensaje no incluye el valor.

## Subcomandos

Códigos de salida: `0` éxito, `1` error de dominio o de configuración, `2` argumentos inválidos.

| Comando | Efecto |
| --- | --- |
| `assistant sync` | `AssistantRuntime.sync_vault()` y el resumen si hubo altas, cambios o bajas. |
| `assistant audit` | Notas sin enlaces de entrada. |
| `assistant skills` | Catálogo de nivel 1. |
| `assistant cards list` | Pendientes `PREPARED` y mutaciones en `UNCERTAIN` o `MANUAL_REVIEW`. |
| `assistant cards show <command_id>` | Panel de esa tarjeta. |
| `assistant cards approve <command_id> [--actor cli-user]` | `approve_card`. |
| `assistant cards reject <command_id> [--reason ...] [--actor cli-user]` | `reject_card`. |
| `assistant cards reconcile <command_id>` | `reconcile_uncertain`. |
| `assistant chat [--session-id cli-default] [--message ...] [--no-sync] [--scope ...] [--actor cli-user]` | Un turno o el REPL. |

`--debug` en la raíz muestra la traza ya redactada. Sin ese flag, el error es una línea `tipo: mensaje`, sin stack.

## Chat

Al entrar, `sync_vault()` corre solo. `--no-sync` lo omite. Si el reporte tiene altas, cambios o bajas, se imprime un resumen breve. Si no hubo cambios, no hay panel.

`--message` es un turno y el proceso termina. Sin `--message`, el REPL lee líneas.

La tarea del chat es el `session_id`. El origen del turno es `USER`. `--scope` se repite y viaja en `TurnRequest.scopes`. Sin flags, los scopes quedan en `None` (todos los que la sesión permite).

Comandos locales del REPL, que no llaman al modelo:

- `/help`
- `/sync`
- `/audit`
- `/cards`
- `/approve <command_id>`
- `/reject <command_id> [motivo]`
- `/reconcile <command_id>`
- `/exit`

Un fallo de un comando local se muestra y el bucle sigue. `/exit` cierra con código `0`.

## Cards-not-Chat

Si el turno deja tarjetas `PREPARED` que no estaban antes, cada una se dibuja en su panel:

- `Syntax(card.unified_diff, "diff")` con el diff exacto;
- el `command_id`;
- las líneas `assistant cards approve <command_id> --actor <actor>` y `assistant cards reject <command_id> --actor <actor>`.

La respuesta del modelo puede imprimirse aparte. No se mezcla con el diff.

## Boundaries

- No escribir notas, diffs ni la papelera desde el canal. Eso lo hace el runtime.
- No aprobar una tarjeta desde el modelo ni desde un flag escondido en el texto del usuario.
- No implementar `assistant init`, Telegram ni el plugin. Límite histórico de M4. Hoy esos contratos son `specs/SPEC-onboarding.md`, `specs/SPEC-telegram-bridge.md` y `specs/SPEC-reminders-and-tasks.md`.
- No agregar dependencias fuera de declarar `rich`.

## Success Criteria

El módulo está completo cuando M4-T1 a M4-T3 están en verde y:

- `assistant --help` lista los subcomandos;
- un `.env` no pisa variables ya exportadas;
- `OKF_VAULT_ROOT` inexistente sale con código `1` y no arma el runtime;
- `assistant chat` sincroniza al entrar y `--no-sync` no;
- una propuesta se ve como tarjeta, con el diff y el comando de aprobación;
- aprobar dos veces la misma tarjeta: la primera sale `0` y la segunda `1`;
- rechazar y reconciliar pasan por `AssistantRuntime`;
- los tests del canal no abren un Ollama real.
