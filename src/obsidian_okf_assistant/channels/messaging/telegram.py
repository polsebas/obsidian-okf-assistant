"""Long-polling de Telegram. No escribe el vault ni abre un puerto."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx

from obsidian_okf_assistant.agent.errors import (
    AgentError,
    ApprovalError,
    UncertainMutationError,
)
from obsidian_okf_assistant.agent.models import (
    ApprovalCard,
    MutationStatus,
    TurnOrigin,
    TurnRequest,
)
from obsidian_okf_assistant.agent.runtime import AssistantRuntime
from obsidian_okf_assistant.agent.tasks_reminders import (
    ReminderRecord,
    format_reminder_list,
    format_task_list,
    reminder_local_clock,
    resolve_reminder_ref,
    resolve_task_ref,
)
from obsidian_okf_assistant.channels.messaging.config import (
    TELEGRAM_PROVENANCE,
    TelegramBridgeSettings,
)
from obsidian_okf_assistant.channels.messaging.formatting import (
    build_telegram_card_keyboard,
    format_telegram_card,
    format_telegram_reply,
    sanitize_secret,
)
from obsidian_okf_assistant.channels.messaging.inbox_store import SQLiteInboxStore
from obsidian_okf_assistant.channels.messaging.voice import (
    VOICE_EXTRA_HINT,
    VoiceTranscriber,
    VoiceTranscriptionError,
    VoiceUnavailableError,
    transcribe_temp_audio,
    validate_voice_limits,
)
from obsidian_okf_assistant.memory.errors import MemoryError
from obsidian_okf_assistant.memory.models import OperationalEventType
from obsidian_okf_assistant.vault.errors import VaultError

ADAPTER = "telegram"
_LOG = logging.getLogger("obsidian_okf_assistant.channels.messaging.telegram")
_COMMANDS = frozenset(
    {
        "/start",
        "/help",
        "/sync",
        "/audit",
        "/cards",
        "/tasks",
        "/done",
        "/reminders",
        "/cancel",
    }
)
_HELP = (
    "Asistente OKF.\n"
    "Mandame texto o un audio.\n"
    "Comandos: /sync, /audit, /cards, /tasks, /done, /reminders, /cancel, /help.\n"
    "Las mutaciones llegan como tarjeta con botones."
)
_VOICE_TOO_BIG = (
    "Ese audio supera el límite de tamaño o duración. Mandá uno más corto o seguí por texto."
)
_VOICE_EMPTY = "No pude sacar texto de ese audio. Probá de nuevo o seguí por texto."
_DOMAIN = (AgentError, MemoryError, VaultError)


class TelegramBridgeError(Exception):
    """Telegram no respondió como esperábamos. El texto ya no tiene el token."""

    def __init__(self, message: str, *, transient: bool) -> None:
        super().__init__(message)
        self.transient = transient


class TelegramBridge:
    """Lee updates y publica la respuesta y las tarjetas en el chat."""

    def __init__(
        self,
        settings: TelegramBridgeSettings,
        runtime: AssistantRuntime,
        store: SQLiteInboxStore,
        *,
        client: httpx.Client | None = None,
        transcriber: VoiceTranscriber | None = None,
    ) -> None:
        self.settings = settings
        self.runtime = runtime
        self.store = store
        self._transcriber = transcriber
        self._owns_client = client is None
        self._client = client or httpx.Client(
            base_url=settings.api_base_url,
            timeout=httpx.Timeout(float(settings.poll_timeout_seconds + 15)),
            headers={"User-Agent": "obsidian-okf-assistant"},
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def poll_once(self) -> int:
        params = {"timeout": str(self.settings.poll_timeout_seconds)}
        offset = self._offset()
        if offset is not None:
            params["offset"] = offset
        payload = self._get_json(
            self._method("getUpdates"),
            params,
            timeout=float(self.settings.poll_timeout_seconds + 10),
        )
        handled = 0
        newest: int | None = None
        for update in _updates(payload.get("result")):
            update_id = update.get("update_id")
            if type(update_id) is not int:
                continue
            event_id = f"update:{update_id}"
            callback_id = _callback_event(update)
            already = self.store.is_processed(ADAPTER, event_id) or (
                callback_id is not None and self.store.is_processed(ADAPTER, callback_id)
            )
            if not already:
                self._dispatch(update)
                self.store.mark_processed(ADAPTER, event_id)
                if callback_id is not None:
                    self.store.mark_processed(ADAPTER, callback_id)
                handled += 1
            newest = update_id
        if newest is not None:
            self.store.set_cursor(ADAPTER, str(newest + 1))
        self.dispatch_due_reminders()
        return handled

    def _offset(self) -> str | None:
        raw = self.store.get_cursor(ADAPTER)
        if raw is None:
            return None
        try:
            parsed = int(raw)
        except ValueError:
            return None
        if parsed < 0:
            return None
        return str(parsed)

    def _dispatch(self, update: dict[str, object]) -> None:
        callback = _mapping(update.get("callback_query"))
        if callback is not None:
            self._on_callback(callback)
            return
        message = _mapping(update.get("message"))
        if message is None:
            return
        self._on_message(message)

    def _on_message(self, message: dict[str, object]) -> None:
        user_id = _user_id(message)
        chat_id = _chat_id(message)
        if user_id is None or chat_id is None or not self._allowed(user_id):
            return
        voice = _mapping(message.get("voice"))
        if voice is not None:
            self._on_voice(chat_id, voice, suffix=".oga")
            return
        audio = _mapping(message.get("audio"))
        if audio is not None:
            self._on_voice(chat_id, audio, suffix=".mp3")
            return
        text = message.get("text")
        if not isinstance(text, str) or text.strip() == "":
            return
        command = _command_call(text)
        if command is not None:
            name, argument = command
            self._guard(chat_id, lambda: self._on_command(chat_id, name, argument))
            return
        self._guard(chat_id, lambda: self._converse(chat_id, text))

    def _on_voice(self, chat_id: int, media: dict[str, object], *, suffix: str) -> None:
        try:
            validate_voice_limits(
                file_size=_plain_int(media.get("file_size")),
                duration=_plain_int(media.get("duration")),
                max_bytes=self.settings.max_voice_bytes,
                max_seconds=self.settings.max_voice_seconds,
            )
        except VoiceTranscriptionError:
            self._send(chat_id, _VOICE_TOO_BIG)
            return
        if self._transcriber is None:
            self._send(chat_id, VOICE_EXTRA_HINT)
            return
        file_id = media.get("file_id")
        if not isinstance(file_id, str) or file_id.strip() == "":
            self._send(chat_id, "No pude leer ese audio.")
            return
        audio = self._download(file_id)
        try:
            text = transcribe_temp_audio(
                audio,
                suffix=suffix,
                transcriber=self._transcriber,
                language=self.settings.voice_language,
            )
        except VoiceUnavailableError:
            self._send(chat_id, VOICE_EXTRA_HINT)
            return
        except VoiceTranscriptionError as exc:
            self._send(chat_id, str(exc))
            return
        if text.strip() == "":
            self._send(chat_id, _VOICE_EMPTY)
            return
        self._guard(chat_id, lambda: self._converse(chat_id, text))

    def dispatch_due_reminders(self) -> int:
        """Manda cada aviso vencido una sola vez. Un fallo de red suma un intento."""
        now = self.runtime._clock()
        due = self.runtime.store.claim_due_reminders(
            now,
            target_channel="telegram",
            max_catchup_hours=24,
        )
        sent = 0
        for reminder in due:
            chat_id = _chat_target(reminder.target_chat_id)
            if chat_id is None:
                self.runtime.store.record_reminder_delivery_failure(reminder.id)
                continue
            try:
                self._send(chat_id, _reminder_notice(reminder, now))
            except TelegramBridgeError as exc:
                _LOG.warning("telegram reminder: %s", self._redact(str(exc)))
                if exc.transient:
                    self.runtime.store.record_reminder_delivery_failure(reminder.id)
                continue
            self.runtime.store.mark_reminder_fired(reminder.id, now)
            self.runtime.memory.record_tool_event(
                namespace="session",
                event_type=OperationalEventType.TOOL_SUCCEEDED,
                text=f"dispatch_reminder {reminder.id}",
                created_at=now if now.tzinfo is not None else now.replace(tzinfo=UTC),
            )
            sent += 1
        return sent

    def _on_command(self, chat_id: int, name: str, argument: str) -> None:
        if name in {"/start", "/help"}:
            self._send(chat_id, _HELP)
            return
        if name == "/tasks":
            scope = argument.split(maxsplit=1)[0] if argument else None
            self._send(chat_id, format_task_list(self.runtime.tasks.list_tasks(), scope=scope))
            return
        if name == "/done":
            self._send(chat_id, _done_text(self.runtime, argument))
            return
        if name == "/reminders":
            self._send(
                chat_id,
                format_reminder_list(
                    self.runtime.tasks.list_reminders(),
                    self.runtime.timezone_name,
                ),
            )
            return
        if name == "/cancel":
            self._send(chat_id, _cancel_text(self.runtime, argument))
            return
        if name == "/sync":
            report = self.runtime.sync_vault()
            self._send(
                chat_id,
                f"Sync +{report.added} ~{report.updated} -{report.deleted} ={report.unchanged}",
            )
            return
        if name == "/audit":
            paths = self.runtime.vault.audit_unlinked()
            if not paths:
                self._send(chat_id, "No hay notas sueltas.")
                return
            lines = ["Notas sin enlaces de entrada:", *(f"- {path}" for path in paths)]
            self._send(chat_id, "\n".join(lines))
            return
        self._send(chat_id, _cards_text(self.runtime))

    def _converse(self, chat_id: int, text: str) -> None:
        session_id = f"tg-{chat_id}"
        before = {card.command_id for card in self.runtime.list_pending_cards()}
        self.runtime.session_id = session_id
        self.runtime.ensure_task(session_id, TELEGRAM_PROVENANCE)
        result = self.runtime.run_turn(
            TurnRequest(
                task_id=session_id,
                origin=TurnOrigin.USER,
                text=text,
                scopes=self.settings.scopes,
                target_channel="telegram",
                target_chat_id=str(chat_id),
            )
        )
        self._send(chat_id, result.reply)
        for card in self.runtime.list_pending_cards():
            if card.command_id not in before:
                self._send_card(chat_id, card)

    def _on_callback(self, query: dict[str, object]) -> None:
        user_id = _user_id(query)
        if user_id is None or not self._allowed(user_id):
            return
        data = query.get("data")
        text_data = data if isinstance(data, str) else ""
        chat_id = _callback_chat(query)
        try:
            notice, markup = self._apply_callback(user_id, text_data)
        except _DOMAIN as exc:
            detail = self._redact(str(exc))
            _LOG.warning("telegram: %s", detail)
            notice, markup = f"error: {detail}", None
        callback_id = query.get("id")
        if isinstance(callback_id, str) and callback_id != "":
            self._answer(callback_id, notice)
        if chat_id is not None:
            self._send(chat_id, notice, markup=markup)

    def _apply_callback(
        self,
        user_id: int,
        data: str,
    ) -> tuple[str, dict[str, object] | None]:
        parsed = _parse_callback(data)
        if parsed is None:
            return "No entendí ese botón.", None
        kind, command_id = parsed
        actor = f"telegram:{user_id}"
        if kind == "rj":
            return self._reject(command_id, actor)
        if kind == "rc":
            return self._reconcile(command_id)
        return self._approve(command_id, actor)

    def _approve(self, command_id: str, actor: str) -> tuple[str, dict[str, object] | None]:
        try:
            record = self.runtime.approve_card(command_id, actor)
        except UncertainMutationError as exc:
            detail = self._redact(str(exc))
            markup = build_telegram_card_keyboard(command_id, uncertain=True)
            return f"{detail}\nUsá Reconciliar.", markup
        except ApprovalError as exc:
            return _approval_notice(str(exc)), None
        except AgentError:
            return "No encontré esa tarjeta.", None
        if record.status is MutationStatus.REJECTED_NO_EFFECT:
            return (f"Conflicto optimista en `{record.source_path}`. No escribí la nota.", None)
        return f"Aprobado `{record.command_id}`: {record.status.value}.", None

    def _reject(self, command_id: str, actor: str) -> tuple[str, dict[str, object] | None]:
        try:
            record = self.runtime.reject_card(command_id, actor, "")
        except ApprovalError as exc:
            return _approval_notice(str(exc)), None
        except AgentError:
            return "No encontré esa tarjeta.", None
        return f"Rechazado `{record.command_id}`: {record.status.value}.", None

    def _reconcile(self, command_id: str) -> tuple[str, dict[str, object] | None]:
        try:
            record = self.runtime.reconcile_uncertain(command_id)
        except ApprovalError as exc:
            text = str(exc)
            if "UNCERTAIN" in text:
                return "Esa mutación no está para reconciliar.", None
            return _approval_notice(text), None
        except AgentError:
            return "No encontré esa tarjeta.", None
        return f"Reconciliado `{record.command_id}`: {record.status.value}.", None

    def _guard(self, chat_id: int, action: Callable[[], None]) -> None:
        try:
            action()
        except _DOMAIN as exc:
            detail = self._redact(str(exc))
            _LOG.warning("telegram: %s", detail)
            self._send(chat_id, f"error: {detail}")

    def _allowed(self, user_id: int) -> bool:
        return user_id in self.settings.allowed_user_ids

    def _send(
        self,
        chat_id: int,
        text: str,
        *,
        markup: dict[str, object] | None = None,
    ) -> None:
        body: dict[str, object] = {
            "chat_id": chat_id,
            "text": format_telegram_reply(self._redact(text)),
        }
        if markup is not None:
            body["reply_markup"] = markup
        self._post(self._method("sendMessage"), body)

    def _send_card(self, chat_id: int, card: ApprovalCard) -> None:
        source = self.runtime.store.get_mutation(card.command_id).source_path
        text = format_telegram_card(card, source_path=source)
        body: dict[str, object] = {
            "chat_id": chat_id,
            "text": format_telegram_reply(self._redact(text)),
            "reply_markup": build_telegram_card_keyboard(card.command_id),
        }
        self._post(self._method("sendMessage"), body)

    def _answer(self, callback_id: str, text: str) -> None:
        short = " ".join(self._redact(text).split()) or "Listo."
        if len(short) > 180:
            short = f"{short[:179]}…"
        self._post(
            self._method("answerCallbackQuery"),
            {"callback_query_id": callback_id, "text": short},
        )

    def _download(self, file_id: str) -> bytes:
        payload = self._get_json(self._method("getFile"), {"file_id": file_id}, timeout=30.0)
        result = _mapping(payload.get("result"))
        if result is None:
            raise TelegramBridgeError("getFile sin resultado", transient=False)
        file_path = _safe_file_path(result.get("file_path"))
        response = self._request(
            "GET",
            f"/file/bot{self.settings.bot_token}/{file_path}",
            timeout=60.0,
        )
        return bytes(response.content)

    def _method(self, name: str) -> str:
        return f"/bot{self.settings.bot_token}/{name}"

    def _redact(self, text: str) -> str:
        return sanitize_secret(text, self.settings.bot_token)

    def _get_json(
        self,
        path: str,
        params: dict[str, str],
        *,
        timeout: float,
    ) -> dict[str, object]:
        return self._payload(self._request("GET", path, params=params, timeout=timeout))

    def _post(self, path: str, body: dict[str, object]) -> None:
        self._payload(self._request("POST", path, json_body=body, timeout=30.0))

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, object] | None = None,
        timeout: float,
    ) -> httpx.Response:
        try:
            response = self._client.request(
                method,
                path,
                params=params,
                json=json_body,
                timeout=timeout,
            )
        except httpx.HTTPError as exc:
            detail = self._redact(str(exc))
            _LOG.warning("telegram http: %s", detail)
            raise TelegramBridgeError(detail, transient=True) from None
        if response.status_code >= 400:
            detail = self._redact(response.text)
            _LOG.warning("telegram http: %s", detail)
            raise TelegramBridgeError(
                f"telegram {response.status_code}: {detail}",
                transient=response.status_code >= 500,
            )
        return response

    def _payload(self, response: httpx.Response) -> dict[str, object]:
        try:
            raw: object = response.json()
        except ValueError as exc:
            detail = self._redact(str(exc))
            raise TelegramBridgeError(detail, transient=False) from None
        payload = _mapping(raw)
        if payload is None or payload.get("ok") is not True:
            description = ""
            if payload is not None and isinstance(payload.get("description"), str):
                description = str(payload["description"])
            detail = self._redact(description or "respuesta de telegram inesperada")
            raise TelegramBridgeError(detail, transient=False)
        return payload


def _cards_text(runtime: AssistantRuntime) -> str:
    lines = ["Tarjetas pendientes:"]
    pending = runtime.list_pending_cards()
    if not pending:
        lines.append("- ninguna")
    for card in pending:
        source = runtime.store.get_mutation(card.command_id).source_path
        lines.append(f"- `{card.command_id}` `{source}` vence {card.expires_at}")
    lines.append("")
    lines.append("Reconciliación:")
    reconciling = runtime.list_reconciling_mutations()
    if not reconciling:
        lines.append("- ninguna")
    for item in reconciling:
        lines.append(f"- `{item.command_id}` {item.status.value} `{item.source_path}`")
    return "\n".join(lines)


def _approval_notice(text: str) -> str:
    if "vencida" in text:
        return "Esa tarjeta está vencida."
    if "no está preparada" in text or "no existe" in text:
        return "Esa tarjeta ya fue usada."
    return text


def _parse_callback(data: str) -> tuple[str, str] | None:
    kind, separator, command_id = data.partition(":")
    if separator != ":" or kind not in {"ap", "rj", "rc"}:
        return None
    if command_id == "" or any(character.isspace() for character in command_id):
        return None
    if len(data.encode("utf-8")) > 64:
        return None
    return kind, command_id


def _command_call(text: str) -> tuple[str, str] | None:
    raw = text.strip()
    if not raw.startswith("/"):
        return None
    head, _, rest = raw.partition(" ")
    name = head.split("@", 1)[0].casefold()
    if name not in _COMMANDS:
        return None
    return name, rest.strip()


def _done_text(runtime: AssistantRuntime, argument: str) -> str:
    if argument.strip() == "":
        return "Falta el número de la tarea."
    try:
        number, task = resolve_task_ref(runtime.tasks.list_tasks(), argument)
        runtime.tasks.complete_task(task.id)
    except AgentError as exc:
        return str(exc)
    return f"Hecha #{number} [{task.scope}] {task.title}"


def _cancel_text(runtime: AssistantRuntime, argument: str) -> str:
    if argument.strip() == "":
        return "Falta el número del recordatorio."
    try:
        number, reminder = resolve_reminder_ref(runtime.tasks.list_reminders(), argument)
        runtime.tasks.cancel_reminder(reminder.id)
    except AgentError as exc:
        return str(exc)
    return f"Cancelado R{number} [{reminder.scope}] {reminder.message}"


def _reminder_notice(reminder: ReminderRecord, now: datetime) -> str:
    due = datetime.fromisoformat(reminder.due_at)
    if due.tzinfo is None:
        due = due.replace(tzinfo=UTC)
    current = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    late = current.astimezone(UTC) - due.astimezone(UTC)
    if late >= timedelta(minutes=1):
        clock = reminder_local_clock(reminder, "UTC")
        return f"Recordatorio (de las {clock}): {reminder.message}"
    return f"Recordatorio: {reminder.message}"


def _chat_target(value: str) -> int | None:
    try:
        return int(value)
    except ValueError:
        return None


def _updates(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        raise TelegramBridgeError("respuesta de telegram inesperada", transient=False)
    found: list[dict[str, object]] = []
    for item in value:
        parsed = _mapping(item)
        if parsed is not None:
            found.append(parsed)
    return found


def _callback_event(update: dict[str, object]) -> str | None:
    query = _mapping(update.get("callback_query"))
    if query is None:
        return None
    raw = query.get("id")
    if isinstance(raw, str) and raw != "":
        return f"cb:{raw}"
    return None


def _callback_chat(query: dict[str, object]) -> int | None:
    message = _mapping(query.get("message"))
    if message is None:
        return None
    return _chat_id(message)


def _user_id(node: dict[str, object]) -> int | None:
    user = _mapping(node.get("from"))
    if user is None:
        return None
    raw = user.get("id")
    if type(raw) is int and raw > 0:
        return raw
    return None


def _chat_id(message: dict[str, object]) -> int | None:
    chat = _mapping(message.get("chat"))
    if chat is None:
        return None
    raw = chat.get("id")
    if type(raw) is int:
        return raw
    return None


def _plain_int(value: object) -> int | None:
    if type(value) is int:
        return value
    return None


def _mapping(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    return {str(key): item for key, item in value.items()}


def _safe_file_path(value: object) -> str:
    if not isinstance(value, str) or value == "" or value.startswith("/") or "\\" in value:
        raise TelegramBridgeError("file_path inválido", transient=False)
    if any(part in {"", ".", ".."} for part in value.split("/")):
        raise TelegramBridgeError("file_path inválido", transient=False)
    return value
