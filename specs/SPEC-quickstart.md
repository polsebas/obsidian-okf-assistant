# SPEC-quickstart

Estado: aprobada. Cierra la etapa preliminar **v0.1-beta**. Cuatro decisiones quedan cerradas:

1. `uv run assistant start` levanta por defecto el canal activo (por ejemplo Telegram) y la API local de Obsidian en `127.0.0.1`, juntos, sobre un único `AssistantRuntime` protegido por `threading.Lock`. `--no-api` es el opt-out.
2. `./start.sh` en la raíz solo verifica `uv`, instala con `uv sync --extra voice` si falta `.venv` y delega con `exec uv run assistant start "$@"`. Toda la lógica de arranque vive en `assistant start`.
3. El primer mensaje del Paso 1 (`capturing`) describe trabajos, obligaciones, varios proyectos y temas personales. Es genérico, sin jerga y apto para una nota de voz.
4. Quedan alineados `README.md`, `docs/QUICKSTART.md`, `CAPABILITY_MAP.md`, `.env.example` y `.gitignore`.

No se toca `voice.py` ni se agrega `initial_prompt` de Whisper. No se cambia `concept_id`, `chunk_id` ni `shared/fixtures`.

## Objective

Una persona no técnica arranca todo con `./start.sh`. La primera vez, si no hay `.env` y el proceso no trae `OKF_VAULT_ROOT`, corre el asistente de alta. Después un preflight fail-fast dice qué falta, sin imprimir tokens, y el proceso queda escuchando el canal y la API local.

## Tech Stack

- Python `>=3.11`, Pydantic v2 con modelos congelados, `mypy --strict`.
- `httpx` para `GET /api/tags` (timeout 5 s). `uvicorn` en un hilo daemon.
- Sin dependencias nuevas.
- Tests sin Ollama, sin Telegram y sin red.

## Commands

```bash
uv run ruff check src tests scripts
uv run mypy --strict src
uv run pytest
uv run python scripts/check_orphan_skills.py
uv run assistant start --help
bash -n start.sh
```

El plugin se verifica aparte: `npm run typecheck`, `npm run test` y `npm run build` en `plugins/obsidian`.

## Project Structure

```text
start.sh
specs/SPEC-quickstart.md
docs/QUICKSTART.md
src/obsidian_okf_assistant/channels/cli/start.py
src/obsidian_okf_assistant/channels/cli/app.py
src/obsidian_okf_assistant/channels/cli/init_wizard.py
src/obsidian_okf_assistant/channels/local_api/app.py
src/obsidian_okf_assistant/agent/onboarding.py
tests/channels/cli/test_start.py
tests/channels/cli/test_init_wizard.py
tests/agent/test_onboarding_runtime.py
```

## Auto-init

`assistant start` lee `--env-file` (default `.env`). Si ese archivo no existe y `OKF_VAULT_ROOT` no está en el entorno del proceso, explica en castellano cotidiano que es la primera vez y llama a `run_init_wizard(...)`. Si el asistente se cancela, el proceso sale con código `1`. Si el entorno ya trae el vault, no pregunta de nuevo.

## Preflight

`run_preflight(settings, *, channel, with_api, http_client=None) -> PreflightReport`.

`CheckSeverity`: `ok`, `warn`, `error`. `PreflightCheck` tiene `name`, `severity`, `detail` y `hint`. `PreflightReport.ok` es verdadero solo si no hay `error`.

1. La carpeta de notas tiene que existir. El directorio de datos puede crearse.
2. Si `LLM_PROVIDER` es `ollama`, `GET {OLLAMA_HOST}/api/tags` con timeout de 5 segundos:
   - sin respuesta: `Iniciá Ollama (ollama serve o la app de escritorio) y volvé a correr ./start.sh`;
   - `LLM_MODEL_PRIMARY` ausente: `Instalá el modelo con: ollama pull <modelo>`;
   - `is_embedding_model(LLM_MODEL_PRIMARY)`: `El modelo configurado es de embeddings, no de chat. Cambialo a un modelo de chat como qwen3:8b con: uv run assistant init`.
3. Si el canal incluye Telegram, faltan el token o la allowlist y el arranque no sigue (fail-closed). Si `faster_whisper` no se puede importar, el chequeo es `warn` con hint `uv sync --extra voice` y el texto igual arranca.
4. Con la API activa, `LOCAL_API_HOST` tiene que ser `127.0.0.1` o `localhost`.

El checklist se imprime en castellano. Ningún token (`TELEGRAM_BOT_TOKEN`, `GITHUB_BRIDGE_TOKEN`, `ASSISTANT_API_TOKEN`) aparece en stdout, stderr ni en el detalle.

`--check-only` imprime el checklist y sale `0` si `report.ok`, o `1` si hubo errores. No abre el canal ni la API. Un arranque normal con errores sale `1` sin escuchar.

## Canal y API

`--channel` acepta `auto`, `telegram`, `github`, `all` y `chat`. El default es `auto`:

- Telegram y GitHub configurados → `all`;
- solo Telegram → `telegram`;
- solo GitHub → `github`;
- ninguno → `chat`.

`run_start` arma un solo `AssistantRuntime` y un `threading.Lock`. Antes de escuchar corre la migración de tareas y recordatorios, el andamiaje de áreas si existe `_meta/schema.md`, y `sync_vault()`.

El banner son 4 o 5 líneas: carpeta de notas, canal, dirección de la API si está activa, estado del alta y que `Ctrl+C` frena. Cero secretos.

Sin `--no-api`, un hilo daemon corre `uvicorn.Server` con `create_app(runtime=runtime, runtime_lock=lock)` en `127.0.0.1` y el puerto de `LOCAL_API_PORT` (default `18421`). Ese hilo no instala manejadores de señal. El hilo principal corre el canal (`telegram`, `github`, `all` con el runner de `channels/messaging` y el mismo runtime y lock, o el REPL `chat`).

`SIGINT` o `SIGTERM`, o la salida del REPL, ponen `should_exit`, esperan el hilo de la API con un timeout acotado y cierran el runtime.

`create_app` sigue pudiendo llamarse solo con el runtime: si no recibe lock, crea uno propio.

## Modelos de embeddings

`is_embedding_model(model_name)` es verdadero si el nombre, en minúsculas, contiene `embed`, `bge-`, `e5-` o `snowflake-arctic-embed`.

`assistant init` no propone esos nombres como modelo de chat. Si Ollama solo tiene embeddings, los tres peldaños quedan en `qwen3:8b` y se muestra `ollama pull qwen3:8b`.

## `./start.sh`

El script es el de la decisión 2. No elige canal, no lee `.env` y no habla con Ollama.

## Primer mensaje

El texto de apertura de `capturing` es el de `SPEC-onboarding.md`. Una respuesta ya dicha pero demasiado corta (`ask_more`, o un `propose` sin áreas) recibe una repregunta breve, sin repetir el bloque inicial.

## Boundaries

- No agregar `initial_prompt` ni editar el filtro de Whisper.
- No escuchar fuera de loopback.
- No imprimir tokens ni pegarlos en mensajes de error.
- No inicializar Git dentro de la carpeta de notas.
- No cambiar los fixtures de `shared/`.
