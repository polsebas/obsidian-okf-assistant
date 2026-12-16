# SPEC-telegram-bridge

Estado: aprobada. El Módulo 5 sigue siendo solo GitHub Issues. Este contrato agrega Telegram al lado, sin webhooks y sin escribir el vault desde el canal.

El puente no abre puertos. No corre `git` dentro del vault. Toda mutación pasa por `AssistantRuntime`.

## Objective

Un long-polling HTTPS saliente contra Bot API. Los mensajes de las personas autorizadas se convierten en turnos. El audio se transcribe en la máquina, antes del modelo. Las tarjetas de aprobación salen como mensajes aparte, con botones, no como un párrafo del chat.

## Tech Stack

- Python `>=3.11`.
- `httpx>=0.27`, ya declarado en `dependencies`. No se usa `python-telegram-bot` ni otro SDK.
- `faster-whisper>=1.1` solo en el extra opcional `voice`. No entra en `dependencies`. El módulo importa bien si el extra no está instalado.
- El mismo `SQLiteInboxStore` de `messaging.sqlite3`, con `adapter="telegram"`.
- Pydantic v2, `TelegramBridgeSettings` congelado.
- Tests sin red, sin Ollama y sin el modelo de voz. El cliente es `httpx.MockTransport`, el runtime lleva un modelo scripted y la voz es un `VoiceTranscriber` falso.

## Commands

```bash
uv run ruff check src tests scripts
uv run mypy --strict src
uv run pytest
uv run python scripts/check_orphan_skills.py
```

El loop y el alta en `assistant init` son TG-T3.

Arranque, sin reemplazar el entry de GitHub Issues. Sin `--adapter`, corre Telegram solo si es el único puente configurado. Si no, corre GitHub.

```bash
uv run python -m obsidian_okf_assistant.channels.messaging --adapter telegram
uv run python -m obsidian_okf_assistant.channels.messaging --adapter telegram --once
uv run python -m obsidian_okf_assistant.channels.messaging --adapter all --once
```

## Project Structure

```text
src/obsidian_okf_assistant/channels/messaging/
  config.py          # TelegramBridgeSettings, fail-closed
  formatting.py      # texto, tarjeta, teclado y redacción de /bot<token>/
  voice.py           # VoiceTranscriber y FasterWhisperTranscriber
  telegram.py        # TelegramBridge
  inbox_store.py     # el de M5, sin esquema nuevo
tests/channels/messaging/
  test_voice.py
  test_telegram_bridge.py
```

El lector de `.env` es el de `channels/cli/config.py`. No hay un segundo parser.

## Identidad

- Token: `TELEGRAM_BOT_TOKEN`. En el modelo va con `repr=False`.
- Personas: `TELEGRAM_ALLOWED_USER_IDS`, lista separada por comas, enteros `> 0`. Vacía o inválida, el proceso no arranca.
- `TELEGRAM_SCOPES` vacío, o ausente, deja `scopes=None`. El turno cubre todos los dominios que la sesión permite (`work`, `freelance`, `personal`, etc.).
- Sesión: `tg-{chat_id}`.
- `actor=f"telegram:{user_id}"` en aprobar, rechazar y reconciliar.
- `provenance="telegram_bridge"` queda en el título de la tarea.
- Long poll: `TELEGRAM_POLL_TIMEOUT_SECONDS=25`, entre 1 y 60.
- Voz: `TELEGRAM_VOICE_MODEL=small`, `TELEGRAM_VOICE_LANGUAGE=es`, `TELEGRAM_MAX_VOICE_SECONDS=300`, `TELEGRAM_MAX_VOICE_BYTES=10485760`.
- API: `https://api.telegram.org`.

`from.id` tiene que estar en la allowlist antes de descargar audio, llamar al runtime o enviar una respuesta. Cualquier otra persona se ignora en silencio. Eso vale para `message` y para `callback_query`.

## Polling

`GET /bot<token>/getUpdates` con el `offset` guardado en `bridge_cursors` (`adapter="telegram"`). Al terminar la tanda, el cursor queda en `max_update_id + 1`.

Cada update se deduplica con `update:{update_id}`. Cada botón, además, con `cb:{callback_query_id}`. Un id ya marcado no se vuelve a ejecutar después de reiniciar el proceso.

Timeout explícito del cliente, mayor que el long poll. Sin webhook y sin `getUpdates` en modo escucha de puerto.

## Comandos

`/start`, `/help`, `/sync`, `/audit` y `/cards` se ejecutan en código, sin LLM. Aceptan el sufijo `@bot`. El resto del texto es un `run_turn` con `origin=USER` y los scopes configurados.

Si `onboarding_status == INFRA_READY`, ese turno de usuario abre la entrevista (`INTERVIEW_IN_PROGRESS`) como ya hace el runtime. El prefijo estático no cambia.

## Voz

`voice` y `audio` se atienden antes que el modelo.

1. Se validan `file_size` y `duration` contra los topes. Si no entran, no se llama a `getFile`.
2. Si no hay transcriber, o `transcribe` lanza `VoiceUnavailableError`, se contesta cómo activar el extra (`uv sync --extra voice`) o seguir por texto. El puente no se cae.
3. Si pasa, `getFile` y `GET /file/bot<token>/<file_path>`.
4. `transcribe_temp_audio` escribe el audio en un directorio temporal, llama a `VoiceTranscriber.transcribe` y borra el archivo en `finally`.
5. Transcripción vacía: se avisa y no hay `run_turn`.
6. Con texto: el turno usa `session_id=f"tg-{chat_id}"`, `scopes=settings.scopes` y `provenance="telegram_bridge"`.

`VoiceTranscriber` es un protocolo. `FasterWhisperTranscriber` importa `faster_whisper.WhisperModel` recién al transcribir. Importar `voice.py` no exige el extra.

## Cards-not-Chat

La respuesta del turno sale en un mensaje. Cada `ApprovalCard` que queda en `PREPARED` sale en otro, con teclado inline.

- `ap:<command_id>` aprueba.
- `rj:<command_id>` rechaza.
- `rc:<command_id>` se agrega si la mutación cae en `UNCERTAIN`.

`callback_data` en UTF-8 no pasa de 64 bytes. El texto del mensaje no pasa de 4096 caracteres. El diff que no entra se corta con `...[DIFF TRUNCATED]`.

En el `callback_query` de una persona autorizada se llama siempre a `answerCallbackQuery`. Después se confirma, o se avisa con texto limpio: tarjeta ya usada, tarjeta vencida, conflicto optimista, o el botón `rc:<command_id>` si quedó `UNCERTAIN`. Un segundo click no levanta una excepción. `onboarding_commit` usa el mismo `approve_card` / `reject_card`.

## Handshake y logs

`assistant init` y `uv run assistant telegram-check [--env-file PATH] [--timeout 30] [--clear-webhook]` corren el mismo handshake, sin red en los tests:

1. `getMe` devuelve `@username` y `bot_id`.
2. `getWebhookInfo`. Si `url` no está vacía, se informa. Con `clear_webhook` se llama a `deleteWebhook` y `drop_pending_updates=false`, para que `getUpdates` deje de chocar con un webhook viejo.
3. Con ida y vuelta, `getUpdates` espera como máximo el timeout (30 s si no se dice otra cosa) un `message`. Se leen `from.id` y `chat.id`. Si había números esperados y no coinciden, el resultado trae `detected_user_id` para corregir la lista. Se manda `Conexion bidireccional verificada.` por `sendMessage`. El `update_id + 1` queda en `SQLiteInboxStore` (`set_cursor("telegram", ...)` y `mark_processed`) para que el puente no lo tome como un turno.

`TELEGRAM_ALLOWED_USER_IDS` puede quedar vacío hasta esa prueba: el número detectado se escribe en `.env` con modo `0600`. El arranque del puente sigue fail-closed si la lista está vacía.

`python -m obsidian_okf_assistant.channels.messaging` configura logging en consola (`INFO`, o `DEBUG` con `--debug`). Un filtro saca `TELEGRAM_BOT_TOKEN`, `GITHUB_BRIDGE_TOKEN` y `/bot[^/\s]+/` de todos los loggers, incluido `httpx`. Al arrancar se loguea el adaptador, el `poll_timeout`, cuántos `allowed_user_ids` hay, la ruta de notas y si la voz es `faster-whisper` o solo texto. Un `from.id` fuera de la lista, o un `getUpdates` HTTP 409, sale como `WARNING` con el `user_id` numérico. Texto, voz, comando, transcripción, respuesta, tarjeta y recordatorio salen como `INFO` con `user_id`, `chat_id` y `kind`, ya redactados.

## Errores y secreto

Ningún log, respuesta ni excepción publicada puede contener el token ni el segmento `/bot<token>/`. `sanitize_secret` reemplaza el token literal y cualquier `/bot[^/\s]+/` por redacción.

Un `httpx.HTTPError` se loguea ya redactado. El cuerpo de un 4xx o un 5xx también.

DLP: el chat no es un lugar para credenciales ni para datos confidenciales del vault. El puente publica respuestas y diffs de notas.

## Boundaries

- No abrir un puerto ni registrar un webhook.
- No escribir el vault desde `channels/messaging/`.
- No poner `faster-whisper` en las dependencias obligatorias.
- No agregar un SDK de Telegram.
- TG-T3, y no antes: el loop con señales y el bloque opcional de Telegram en `assistant init` (secreto por `secret_fn`, `.env` atómico en `0600`, scopes vacíos, allowlist fail-closed, el token no sale por la consola).

## Success Criteria

TG-T1 y TG-T2 están completos cuando:

- sin token o sin allowlist válida, no se arma la configuración;
- un `from.id` de afuera no dispara `getFile`, ni `sendMessage`, ni el runtime;
- un audio autorizado se descarga, se transcribe, corre el turno (y abre la entrevista si estaba `INFRA_READY`) y publica la tarjeta con `ap:` / `rj:`;
- aprobar aplica la mutación; el segundo click avisa que la tarjeta ya se usó;
- rechazar y reconciliar (`rj:` / `rc:`) no pasan por el modelo;
- el mismo `update_id` o el mismo `callback_query.id` no se reprocesa al reabrir `SQLiteInboxStore`;
- un `httpx.HTTPError` cuya URL trae `/bot<token>/getUpdates` no deja el token en el log.

TG-T3 está completo cuando:

- `--adapter telegram --once` hace una pasada y `--adapter all --once` hace una de cada puente, sobre el mismo runtime;
- un error transitorio de Telegram reintenta con backoff de 2 a 60 segundos y el log no muestra el token ni `/bot<token>/`;
- `SIGINT` y `SIGTERM` cortan el loop;
- `assistant init` puede guardar el token y la allowlist en `.env`, atómico y en `0600`, sin imprimir el token.
