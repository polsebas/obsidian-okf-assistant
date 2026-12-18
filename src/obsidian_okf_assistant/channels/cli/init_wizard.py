"""Fase A de onboarding. No llama al modelo ni escribe el lote de la entrevista."""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import yaml
from rich.console import Console

from obsidian_okf_assistant.agent.onboarding import OnboardingState, OnboardingStatus
from obsidian_okf_assistant.agent.state_store import SQLiteRuntimeStore
from obsidian_okf_assistant.channels.cli.config import CLIConfigError
from obsidian_okf_assistant.memory.engine import MemoryEngine
from obsidian_okf_assistant.memory.errors import MemoryError
from obsidian_okf_assistant.memory.models import SyncReport
from obsidian_okf_assistant.vault.audit import _visible_notes
from obsidian_okf_assistant.vault.errors import VaultPathError, VaultValidationError
from obsidian_okf_assistant.vault.parse import MISSING_FRONTMATTER
from obsidian_okf_assistant.vault.repository import VaultRepository

_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_ASSIGNMENT = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_ANSI = re.compile(r"\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
_BOT_TOKEN = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{10,}$")
_ATTEMPTS = 3
_DEFAULT_HOST = "http://127.0.0.1:11434"
_DEFAULT_MODELS = ("qwen3.5:3b", "qwen3.5:9b", "qwen3.5:14b")
_EMBEDDING_MARKERS = ("embed", "bge-", "e5-", "snowflake-arctic-embed")
_CHAT_FALLBACK = "qwen3:8b"
_PROFILES = frozenset({"conservative", "strict", "agile"})

OllamaProbe = Callable[[str], tuple[bool, tuple[str, ...]]]
GitHubProbe = Callable[[str, str], bool]
TelegramProbe = Callable[[str], bool]

if TYPE_CHECKING:
    from obsidian_okf_assistant.channels.messaging.telegram import (
        HandshakeReport,
        HandshakeRequest,
    )

    TelegramHandshake = Callable[[HandshakeRequest], HandshakeReport]
else:
    TelegramHandshake = Callable[..., object]


def probe_ollama(host: str) -> tuple[bool, tuple[str, ...]]:
    """Lee ``/api/tags``. Si no hay respuesta, el wizard sigue con defaults."""
    try:
        response = httpx.get(f"{host.rstrip('/')}/api/tags", timeout=2.0)
    except httpx.HTTPError:
        return False, ()
    if response.status_code != 200:
        return False, ()
    try:
        payload = response.json()
    except ValueError:
        return False, ()
    models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        return True, ()
    names: list[str] = []
    for item in models:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            names.append(str(item["name"]))
    return True, tuple(names)


def probe_github(token: str, repo: str) -> bool:
    """Comprueba el repo. El token no vuelve en el resultado."""
    cleaned = _clean_secret(token)
    if cleaned == "" or _REPO.fullmatch(repo.strip()) is None:
        return False
    try:
        response = httpx.get(
            f"https://api.github.com/repos/{repo.strip()}",
            headers={
                "Authorization": f"Bearer {cleaned}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "obsidian-okf-assistant",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=10.0,
        )
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError):
        return False
    return response.status_code == 200


def probe_telegram(token: str) -> bool:
    """Comprueba ``getMe``. El token no vuelve en el resultado ni en un error."""
    cleaned = _clean_secret(token)
    if cleaned == "":
        return False
    try:
        response = httpx.get(
            f"https://api.telegram.org/bot{cleaned}/getMe",
            timeout=10.0,
            headers={"User-Agent": "obsidian-okf-assistant"},
        )
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError):
        return False
    if response.status_code != 200:
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("ok") is True


def run_init_wizard(
    *,
    console: Console,
    input_fn: Callable[[str], str],
    secret_fn: Callable[[str], str],
    ollama_probe_fn: OllamaProbe,
    github_probe_fn: GitHubProbe,
    env_path: Path,
    telegram_probe_fn: TelegramProbe | None = None,
    telegram_handshake_fn: TelegramHandshake | None = None,
    reset_interview: bool = False,
    cwd: Path | None = None,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> int:
    """Prepara carpetas, ``.env`` y el estado. No entrevista."""
    root = cwd or env_path.parent
    process_env = dict(environ or {})
    existing_text = _read_env(env_path)
    current = _parse_env(existing_text)
    has_notes = _yes(input_fn("¿Ya tenés una carpeta de notas? [s/N]: "))
    base_home = home or Path.home()
    if has_notes:
        vault = _vault_path(input_fn("¿Dónde está esa carpeta?: ").strip(), root, base_home)
        if not vault.is_dir():
            console.print("No encontré esa carpeta. No cambié nada.")
            return 1
        notes, missing = _audit_vault(vault, root / ".assistant")
        console.print(f"Encontré {notes} notas. {missing} sin clasificar.")
    else:
        vault = _vault_path("", root, base_home)
        vault.mkdir(parents=True, exist_ok=True)
        (vault / "Inbox").mkdir(exist_ok=True)
        (vault / "_meta").mkdir(exist_ok=True)
        console.print(f"Las notas van a quedar en {vault}.")

    profile = _permission_profile(
        input_fn(
            "¿Cuándo pido permiso? "
            "1 = solo para editar o borrar (recomendado). "
            "2 = para todo. "
            "3 = más ágil. "
            "Enter elige 1: "
        )
    )
    if profile not in _PROFILES:
        console.print("No entendí esa opción.")
        return 1

    host = process_env.get("OLLAMA_HOST") or current.get("OLLAMA_HOST") or _DEFAULT_HOST
    reachable, models = ollama_probe_fn(host)
    proposal = _propose_models(models)
    chosen = proposal
    if not reachable:
        console.print(f"Ollama no respondió en {host}. Uso los nombres por defecto.")
    elif not models:
        console.print("Ollama respondió sin modelos. Uso los nombres por defecto.")
    elif not any(not is_embedding_model(name) for name in models):
        console.print(f"No hay un modelo de chat instalado. ollama pull {_CHAT_FALLBACK}")
    if _yes(input_fn("¿Querés elegir los modelos ahora? [s/N]: ")):
        console.print(f"Voy a usar: {proposal[0]}, {proposal[1]} y {proposal[2]}.")
        picked = _ask_models(input_fn, console, proposal)
        if picked is None:
            return 1
        chosen = picked

    updates: dict[str, str] = {
        "OKF_VAULT_ROOT": str(vault),
        "ASSISTANT_DATA_DIR": str(root / ".assistant"),
        "OLLAMA_HOST": host,
        "LLM_MODEL_ROUTER": chosen[0],
        "LLM_MODEL_PRIMARY": chosen[1],
        "LLM_MODEL_HEAVY": chosen[2],
    }
    if _yes(input_fn("¿Conectar GitHub ahora? [s/N]: ")):
        console.print("Ese repositorio no es lugar para contraseñas ni para datos privados.")
        repo = input_fn("Usuario y repositorio (usuario/repo): ").strip()
        authors = input_fn("Quiénes pueden escribir, separados por coma: ").strip()
        if _REPO.fullmatch(repo) is None or not _authors(authors):
            console.print("El repo o los autores no sirven. No se guardó el token.")
            return 1
        token = _clean_secret(secret_fn("Token de GitHub (no se muestra): "))
        if token == "":
            console.print("Falta el token. No se escribió .env.")
            return 1
        if _yes(input_fn("¿Probar la conexión con GitHub? [s/N]: ")) and not github_probe_fn(
            token, repo
        ):
            console.print("No se pudo verificar el repositorio.")
        updates["GITHUB_BRIDGE_REPO"] = repo
        updates["GITHUB_BRIDGE_ALLOWED_AUTHORS"] = authors
        updates["GITHUB_BRIDGE_TOKEN"] = token
        updates["GITHUB_BRIDGE_SCOPES"] = current.get("GITHUB_BRIDGE_SCOPES", "work")
        if "GITHUB_POLL_INTERVAL_SECONDS" not in current:
            updates["GITHUB_POLL_INTERVAL_SECONDS"] = "45"

    if _yes(input_fn("¿Conectar Telegram ahora? [s/N]: ")):
        assistant_dir = root / ".assistant"
        assistant_dir.mkdir(parents=True, exist_ok=True)
        checker = _telegram_checker(
            telegram_probe_fn,
            telegram_handshake_fn,
            assistant_dir / "messaging.sqlite3",
        )
        telegram = _ask_telegram(console, input_fn, secret_fn, checker)
        if telegram is None:
            return 1
        updates.update(telegram)
    assistant = root / ".assistant"
    assistant.mkdir(parents=True, exist_ok=True)
    governance = assistant / "governance.yaml"
    if not governance.is_file() or _yes(input_fn("¿Reemplazar el archivo de permisos? [s/N]: ")):
        _atomic_write(governance, _governance_yaml(profile).encode("utf-8"), 0o644)

    _atomic_write(env_path, _merge_env(existing_text, updates).encode("utf-8"), 0o600)
    if "GITHUB_BRIDGE_TOKEN" in updates:
        console.print("Token guardado en .env. No queda en esta salida.")
    if "TELEGRAM_BOT_TOKEN" in updates:
        console.print("Telegram guardado en .env. El token no queda en esta salida.")
        console.print("Para notas de voz locales: uv sync --extra voice.")
    try:
        report = _smoke(vault, assistant)
    except (OSError, CLIConfigError, MemoryError) as exc:
        console.print(str(exc))
        return 1
    status = _mark_ready(assistant, reset_interview=reset_interview)
    console.print(
        f"Sync +{report.added} ~{report.updated} -{report.deleted} ={report.unchanged}. "
        f"Estado: {status.value}."
    )
    return 0


def _clean_secret(raw: str) -> str:
    """Saca escapes de pegado y caracteres que no pueden ir en una URL."""
    text = _ANSI.sub("", raw.replace("\x00", ""))
    return "".join(char for char in text if char.isprintable()).strip()


def _ask_models(
    input_fn: Callable[[str], str],
    console: Console,
    proposal: tuple[str, str, str],
) -> tuple[str, str, str] | None:
    for _attempt in range(_ATTEMPTS):
        raw_models = input_fn("Tres nombres separados por coma, o Enter para aceptar: ").strip()
        if raw_models == "":
            return proposal
        parsed = _parse_models(raw_models)
        if parsed is not None:
            return parsed
        console.print(
            "Hacen falta tres nombres separados por coma. "
            "Podés escribirlos de nuevo, o Enter para usar los que propuse."
        )
    console.print("No quedaron tres nombres. No se escribió .env.")
    return None


def _telegram_checker(
    probe: TelegramProbe | None,
    handshake: TelegramHandshake | None,
    store_path: Path,
) -> TelegramHandshake:
    if handshake is not None:
        return handshake
    if probe is not None:
        return _probe_as_handshake(probe)

    def live(request: HandshakeRequest) -> HandshakeReport:
        from obsidian_okf_assistant.channels.messaging.telegram import execute_handshake

        return execute_handshake(request, store_path)

    return live


def _probe_as_handshake(probe: TelegramProbe) -> TelegramHandshake:
    def wrapped(request: HandshakeRequest) -> HandshakeReport:
        from obsidian_okf_assistant.channels.messaging.telegram import HandshakeReport

        try:
            ok = probe(request.token) is True
        except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError):
            ok = False
        detected = request.expected_user_ids[0] if request.expected_user_ids else None
        return HandshakeReport(ok=ok, detected_user_id=detected)

    return wrapped


def _ask_telegram(
    console: Console,
    input_fn: Callable[[str], str],
    secret_fn: Callable[[str], str],
    checker: TelegramHandshake,
) -> dict[str, str] | None:
    """Pide token y números. Si algo falla, deja corregir. Nunca imprime el token."""
    console.print(
        "Pegá el token que te dio BotFather. "
        "El número es el tuyo: podés dejarlo vacío y mandar un mensaje de prueba."
    )
    for _attempt in range(_ATTEMPTS):
        token = _clean_secret(secret_fn("Token del bot de Telegram (no se muestra): "))
        if token == "":
            console.print("Falta el token de Telegram. No se escribió .env.")
            return None
        if _BOT_TOKEN.fullmatch(token) is None:
            console.print(
                "Ese token no tiene la forma de BotFather: números, dos puntos y una clave. "
                "Volvé a pegarlo, sin espacios ni texto de más."
            )
            continue
        normalized = _ask_telegram_ids(console, input_fn)
        if normalized is None:
            return None
        if not _yes(input_fn("¿Probar la conexión con Telegram? [s/N]: ")):
            if normalized == "":
                console.print("Sin tu número no puedo guardar Telegram. Probá la conexión o escribilo.")
                continue
            return _telegram_updates(token, normalized)
        saved = _confirm_telegram(console, input_fn, checker, token, normalized)
        if saved is None:
            continue
        if saved == "":
            console.print("Sigo sin conectar Telegram.")
            return {}
        return _telegram_updates(token, saved)
    console.print("No pude dejar Telegram listo. No se escribió .env.")
    return None


def _confirm_telegram(
    console: Console,
    input_fn: Callable[[str], str],
    checker: TelegramHandshake,
    token: str,
    normalized: str,
) -> str | None:
    """None reintenta. Cadena vacía saltea. Otra cadena es la lista a guardar."""
    from obsidian_okf_assistant.channels.messaging.formatting import sanitize_secret

    expected = _id_tuple(normalized)
    report = _checked(checker, token, expected, clear_webhook=False)
    if report.webhook_url and not report.webhook_cleared:
        shown = sanitize_secret(report.webhook_url, token)
        console.print(
            "Hay un webhook activo "
            f"({shown}). Mientras exista, el puente no recibe mensajes."
        )
        if _yes(input_fn("¿Saco el webhook activo? [s/N]: ")):
            report = _checked(checker, token, expected, clear_webhook=True)
    if report.mismatch and report.detected_user_id is not None:
        console.print(
            f"El mensaje llegó del número {report.detected_user_id}, que no está en la lista."
        )
        if _yes(input_fn("¿Guardo el número que llegó? [S/n]: "), default=True):
            console.print("El bot respondió. La conexión está bien.")
            return str(report.detected_user_id)
    elif report.ok:
        if normalized == "" and report.detected_user_id is not None:
            console.print(f"Anoté tu número {report.detected_user_id}.")
            console.print("El bot respondió. La conexión está bien.")
            return str(report.detected_user_id)
        if normalized == "":
            console.print("No llegó tu número. Escribilo o mandá el mensaje de prueba otra vez.")
            return None
        console.print("El bot respondió. La conexión está bien.")
        return normalized
    console.print(
        "No se pudo verificar el bot. Puede ser la red, el token o que nadie haya escrito todavía."
    )
    choice = input_fn("1 = probar de nuevo, 2 = corregir los datos, Enter = guardar igual: ")
    choice = choice.strip().casefold()
    if choice in {"", "3", "guardar", "guardar igual"}:
        if normalized == "":
            console.print("Sin tu número no guardo Telegram.")
            return ""
        return normalized
    if choice in {"4", "no", "saltear", "seguir"}:
        return ""
    return None


def _checked(
    checker: TelegramHandshake,
    token: str,
    expected: tuple[int, ...],
    *,
    clear_webhook: bool,
) -> HandshakeReport:
    from obsidian_okf_assistant.channels.messaging.telegram import (
        HandshakeReport,
        HandshakeRequest,
    )

    try:
        return checker(
            HandshakeRequest(
                token=token,
                expected_user_ids=expected,
                clear_webhook=clear_webhook,
                timeout_seconds=30,
                roundtrip=True,
            )
        )
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError):
        return HandshakeReport(ok=False, detail="no se pudo verificar")


def _id_tuple(raw: str) -> tuple[int, ...]:
    if raw == "":
        return ()
    return tuple(int(part) for part in raw.split(",") if part)


def _ask_telegram_ids(console: Console, input_fn: Callable[[str], str]) -> str | None:
    for _attempt in range(_ATTEMPTS):
        raw_ids = input_fn(
            "IDs de Telegram, separados por coma. Enter vacío los detecta en la prueba: "
        ).strip()
        if raw_ids == "":
            return ""
        normalized = _telegram_user_ids(raw_ids)
        if normalized is not None:
            return normalized
        if "@" in raw_ids:
            console.print(
                "Eso es un nombre, no tu número. "
                "Tiene que ser solo dígitos, por ejemplo 8782699915. "
                "En Telegram, @userinfobot te lo dice."
            )
        else:
            console.print(
                "Cada número tiene que ser un entero positivo, separado por coma si hay más de uno."
            )
    console.print("Los IDs tienen que ser enteros positivos. No se guardó el token.")
    return None


def _telegram_updates(token: str, user_ids: str) -> dict[str, str]:
    return {"TELEGRAM_BOT_TOKEN": token, "TELEGRAM_ALLOWED_USER_IDS": user_ids}


def _permission_profile(raw: str) -> str:
    cleaned = raw.strip().casefold()
    if cleaned in {"", "1", "conservative"} or "editar" in cleaned or "borrar" in cleaned:
        return "conservative"
    if cleaned in {"2", "strict"} or cleaned == "todo" or "para todo" in cleaned:
        return "strict"
    if cleaned in {"3", "agile", "ágil"} or "ágil" in cleaned or "agil" in cleaned:
        return "agile"
    return ""


def is_embedding_model(model_name: str) -> bool:
    """Un embedding no puede quedar como modelo de chat."""
    folded = model_name.casefold()
    return any(marker in folded for marker in _EMBEDDING_MARKERS)


def _propose_models(available: tuple[str, ...]) -> tuple[str, str, str]:
    names = [name for name in available if not is_embedding_model(name)]
    if available and not names:
        return (_CHAT_FALLBACK, _CHAT_FALLBACK, _CHAT_FALLBACK)

    def pick(preferred: str, index: int) -> str:
        if preferred in names:
            return preferred
        if not names:
            return preferred
        return names[min(index, len(names) - 1)]

    return (
        pick(_DEFAULT_MODELS[0], 0),
        pick(_DEFAULT_MODELS[1], 0),
        pick(_DEFAULT_MODELS[2], len(names) - 1),
    )


def _parse_models(raw: str) -> tuple[str, str, str] | None:
    parts = [item.strip() for item in raw.split(",") if item.strip()]
    if len(parts) != 3:
        return None
    return parts[0], parts[1], parts[2]


def _vault_path(answer: str, cwd: Path, home: Path) -> Path:
    if answer == "":
        return home / "assistant-notes"
    path = Path(answer).expanduser()
    if not path.is_absolute():
        return cwd / path
    return path


def _audit_vault(vault: Path, assistant: Path) -> tuple[int, int]:
    repository = VaultRepository(vault, assistant)
    notes = 0
    missing = 0
    for relative in _visible_notes(vault.resolve()):
        try:
            note = repository.parse_note(Path(relative))
        except (VaultPathError, VaultValidationError):
            continue
        notes += 1
        if MISSING_FRONTMATTER in note.warnings:
            missing += 1
    return notes, missing


def _authors(raw: str) -> bool:
    return any(part.strip() for part in raw.split(","))


def _telegram_user_ids(raw: str) -> str | None:
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    if not parts:
        return None
    numbers: list[str] = []
    for part in parts:
        if not part.isascii() or not part.isdigit() or int(part) <= 0:
            return None
        numbers.append(str(int(part)))
    return ",".join(numbers)


def _yes(value: str, *, default: bool = False) -> bool:
    cleaned = value.strip().casefold()
    if cleaned == "":
        return default
    return cleaned in {"s", "si", "sí", "y", "yes"}


def _governance_yaml(profile: str) -> str:
    inbox = "approval_gated" if profile == "strict" else "free"
    rendered = yaml.safe_dump(
        {"inbox": inbox, "mutations": "approval_gated", "profile": profile},
        allow_unicode=True,
        sort_keys=True,
    )
    if not isinstance(rendered, str):
        raise CLIConfigError("no se pudo escribir governance.yaml")
    if not rendered.endswith("\n"):
        return f"{rendered}\n"
    return rendered


def _smoke(vault: Path, assistant: Path) -> SyncReport:
    repository = VaultRepository(vault, assistant)
    memory = MemoryEngine.open(assistant / "memory.sqlite3", repository)
    try:
        return memory.sync_vault()
    finally:
        memory.close()


def _mark_ready(assistant: Path, *, reset_interview: bool) -> OnboardingStatus:
    store = SQLiteRuntimeStore(assistant / "runtime.sqlite3")
    try:
        state = store.get_onboarding_state()
        if reset_interview or state.status is OnboardingStatus.NOT_STARTED:
            fresh = OnboardingState(status=OnboardingStatus.INFRA_READY)
            store.save_onboarding_state(fresh)
            return fresh.status
        return state.status
    finally:
        store.close()


def _read_env(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise CLIConfigError("no se pudo leer .env") from exc


def _parse_env(text: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if line == "" or line.startswith("#"):
            continue
        match = _ASSIGNMENT.fullmatch(line)
        if match is None:
            continue
        found[match.group(1)] = _unquote(match.group(2).strip())
    return found


def _merge_env(existing: str, updates: dict[str, str]) -> str:
    seen: set[str] = set()
    lines: list[str] = []
    source = existing.splitlines() if existing else []
    for raw in source:
        match = _ASSIGNMENT.fullmatch(raw.strip()) if raw.strip() and not raw.strip().startswith("#") else None
        if match is not None and match.group(1) in updates:
            key = match.group(1)
            lines.append(_assignment(key, updates[key]))
            seen.add(key)
        else:
            lines.append(raw)
    for key, value in updates.items():
        if key not in seen:
            lines.append(_assignment(key, value))
    text = "\n".join(lines)
    if not text.endswith("\n"):
        text += "\n"
    return text


def _assignment(key: str, value: str) -> str:
    if "\n" in value or "\r" in value:
        raise CLIConfigError("un valor de .env tiene un salto de línea")
    if value == "" or any(char in value for char in " #'\""):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'{key}="{escaped}"'
    return f"{key}={value}"


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1]
    return value


def _atomic_write(path: Path, data: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-", suffix=".tmp")
    tmp = Path(raw_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        if os.name == "posix":
            os.chmod(path, mode)
    except OSError as exc:
        if tmp.exists():
            tmp.unlink()
        raise CLIConfigError(f"no se pudo escribir {path.name}") from exc
