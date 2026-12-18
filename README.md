# obsidian-okf-assistant

Asistente personal para una carpeta de notas. Corre en tu computadora, con Ollama, y podés hablarle por Telegram o por la terminal. Las notas siguen siendo archivos Markdown. Nada se versiona dentro de esa carpeta.

**v0.1-beta** cierra la etapa preliminar: notas, memoria, aprobaciones, alta en tres pasos, tareas y recordatorios en el vault, ordenar la bandeja, renombrar un área, una nota o un tag, y un arranque único.

## Inicio rápido

Hace falta [uv](https://docs.astral.sh/uv/) y Ollama con un modelo de chat (`ollama pull qwen3:8b`).

```bash
./start.sh
```

Eso mismo es `uv sync --extra voice && uv run assistant start`. La guía para una primera persona, sin jerga, está en [`docs/QUICKSTART.md`](docs/QUICKSTART.md).

## Comandos

| Comando | Para qué |
| --- | --- |
| `assistant start` | Canal activo y API local en `127.0.0.1`. `--check-only` solo revisa. `--no-api` no abre la API. |
| `assistant init` | Primera configuración: carpeta de notas, permisos, modelos, Telegram o GitHub. |
| `assistant chat` | Una conversación en la terminal. |
| `assistant sync` | Vuelve a leer las notas. |
| `assistant audit` | Notas que nadie enlaza. |
| `assistant organize` | Propone dónde guardar lo que está en `Inbox/`. |
| `assistant tasks` | Ver, anotar o cerrar pendientes. |
| `assistant reminders` | Ver o cancelar recordatorios. |
| `assistant cards` | Tarjetas de aprobación pendientes. |
| `assistant skills` | Skills cargadas. |

En Telegram: `/tasks`, `/done`, `/reminders`, `/cancel`, `/organize`, `/cards`, `/sync`, `/audit`.

## Qué queda para v0.2

Un `initial_prompt` para que Whisper escuche mejor los nombres propios, `/scope` cuando hay más de un trabajo, una taxonomía viva con alias, y Google Calendar.

## Desarrollo

Python 3.11+ y uv.

```bash
uv sync
uv run ruff check src tests scripts
uv run mypy --strict src
uv run pytest
uv run python scripts/check_orphan_skills.py
```

`.env.example` lista la configuración. `.env` no se commitea. Las garantías de escritura viven en el código (compuerta de herramientas y tarjetas de aprobación), no solo en el prompt.
