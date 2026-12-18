"""Arranque del canal activo y de la API local, sobre un solo runtime."""

from __future__ import annotations

import argparse
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, cast

import httpx
import uvicorn
from pydantic import BaseModel, ConfigDict
from rich.console import Console

from obsidian_okf_assistant.agent.onboarding import OnboardingStatus
from obsidian_okf_assistant.agent.runtime import AssistantRuntime
from obsidian_okf_assistant.channels.cli.config import (
    CLIConfigError,
    CLISettings,
    apply_dotenv,
    merged_environ,
)
from obsidian_okf_assistant.channels.cli.init_wizard import is_embedding_model, run_init_wizard
from obsidian_okf_assistant.channels.local_api.app import create_app
from obsidian_okf_assistant.channels.messaging.config import (
    GitHubBridgeSettings,
    MessagingConfigError,
    load_telegram_settings_from_env,
)
from obsidian_okf_assistant.channels.messaging.formatting import sanitize_secret

_OLLAMA_DOWN = (
    "Iniciá Ollama (ollama serve o la app de escritorio) y volvé a correr ./start.sh"
)
_EMBEDDING_MODEL = (
    "El modelo configurado es de embeddings, no de chat. "
    "Cambialo a un modelo de chat como qwen3:8b con: uv run assistant init"
)
_VOICE_HINT = "uv sync --extra voice"
_API_JOIN_SECONDS = 5.0


class CheckSeverity(StrEnum):
    """Qué tan grave es un ítem del preflight."""

    OK = "ok"
    WARN = "warn"
    ERROR = "error"


class PreflightCheck(BaseModel):
    """Una línea del checklist. El detalle no lleva secretos."""

    model_config = ConfigDict(frozen=True)

    name: str
    severity: CheckSeverity
    detail: str
    hint: str = ""


class PreflightReport(BaseModel):
    """El arranque sigue solo si no hay errores."""

    model_config = ConfigDict(frozen=True)

    checks: tuple[PreflightCheck, ...]
    ok: bool


class _HttpGet(Protocol):
    def get(self, url: str, *, timeout: float) -> httpx.Response: ...


class _ApiServer(Protocol):
    should_exit: bool

    def run(self) -> None: ...


@dataclass(frozen=True)
class ChannelCall:
    """Lo que el hilo principal necesita para escuchar."""

    channel: str
    runtime: AssistantRuntime
    lock: threading.Lock
    stop: threading.Event


def run_preflight(
    settings: CLISettings,
    *,
    channel: str,
    with_api: bool,
    cwd: Path,
    environ: Mapping[str, str],
    http_client: _HttpGet | None = None,
    voice_ready: bool | None = None,
) -> PreflightReport:
    """Chequea notas, Ollama, el canal y el loopback. No arranca nada."""
    checks: list[PreflightCheck] = []
    checks.append(_paths(settings))
    checks.append(
        PreflightCheck(
            name="canal",
            severity=CheckSeverity.OK,
            detail=f"El canal activo es {channel}.",
        )
    )
    if settings.provider == "ollama":
        checks.append(_ollama(settings, http_client))
    if channel in {"telegram", "all"}:
        checks.append(_telegram(cwd, environ))
        ready = _voice_importable() if voice_ready is None else voice_ready
        if ready:
            checks.append(
                PreflightCheck(
                    name="voz",
                    severity=CheckSeverity.OK,
                    detail="La voz local está disponible.",
                )
            )
        else:
            checks.append(
                PreflightCheck(
                    name="voz",
                    severity=CheckSeverity.WARN,
                    detail="La voz local no está instalada. El texto igual arranca.",
                    hint=_VOICE_HINT,
                )
            )
    if channel in {"github", "all"}:
        checks.append(_github(cwd, environ))
    if with_api:
        checks.append(_api_host(cwd, environ))
    return PreflightReport(
        checks=tuple(checks),
        ok=not any(item.severity is CheckSeverity.ERROR for item in checks),
    )


def resolve_channel(requested: str, *, cwd: Path, environ: Mapping[str, str]) -> str:
    """`auto` elige telegram, github, los dos o el chat local."""
    if requested != "auto":
        return requested
    merged = merged_environ(cwd=cwd, base=environ)
    telegram = _loads(lambda: load_telegram_settings_from_env(cwd=cwd, base=merged))
    github = _loads(lambda: GitHubBridgeSettings.load(cwd=cwd, base=merged))
    if telegram and github:
        return "all"
    if telegram:
        return "telegram"
    if github:
        return "github"
    return "chat"


def render_preflight(report: PreflightReport) -> str:
    """Checklist en castellano, sin secretos."""
    labels = {
        CheckSeverity.OK: "Listo",
        CheckSeverity.WARN: "Aviso",
        CheckSeverity.ERROR: "Error",
    }
    lines: list[str] = []
    for item in report.checks:
        line = f"{labels[item.severity]}: {item.detail}"
        if item.hint:
            line = f"{line} ({item.hint})"
        lines.append(line)
    return "\n".join(lines)


def run_start(
    args: argparse.Namespace,
    *,
    console: Console,
    cwd: Path,
    environ: Mapping[str, str],
    read_line: Callable[[], str] | None = None,
    http_client: _HttpGet | None = None,
    init_wizard: Callable[..., int] | None = None,
    runtime_factory: Callable[[CLISettings], AssistantRuntime] | None = None,
    serve: Callable[[object, str, int], _ApiServer] | None = None,
    run_channel: Callable[[ChannelCall], int] | None = None,
    voice_ready: bool | None = None,
    install_signals: bool = False,
) -> int:
    """Preflight y, si cierra, canal más API local."""
    secrets = _secrets(environ)
    env_path = _env_path(cwd, str(getattr(args, "env_file", ".env")))
    if not env_path.is_file() and environ.get("OKF_VAULT_ROOT", "").strip() == "":
        console.print("Es la primera vez. Vamos a dejar lista la carpeta de notas.")
        wizard = init_wizard or _default_wizard
        if wizard(console=console, env_path=env_path, cwd=cwd, environ=environ, read_line=read_line) != 0:
            return 1
    try:
        settings = _load_settings(cwd, environ, env_path)
    except CLIConfigError as exc:
        console.print(_redact(str(exc), secrets))
        return 1
    channel = resolve_channel(str(args.channel), cwd=cwd, environ=environ)
    with_api = not bool(args.no_api)
    owns_client = http_client is None
    client = http_client or httpx.Client()
    try:
        report = run_preflight(
            settings,
            channel=channel,
            with_api=with_api,
            cwd=cwd,
            environ=environ,
            http_client=client,
            voice_ready=voice_ready,
        )
    finally:
        if owns_client and isinstance(client, httpx.Client):
            client.close()
    console.print(_redact(render_preflight(report), secrets))
    if bool(args.check_only):
        return 0 if report.ok else 1
    if not report.ok:
        return 1
    settings.validate_paths()
    factory = runtime_factory or _default_runtime
    runtime = factory(settings)
    lock = threading.Lock()
    stop = threading.Event()
    server: _ApiServer | None = None
    thread: threading.Thread | None = None
    try:
        runtime.tasks.migrate_legacy_sqlite_if_needed()
        runtime._ensure_area_scaffolding()
        runtime.sync_vault()
        api_line = None
        if with_api:
            port = _api_port(cwd, environ)
            app = create_app(runtime, api_token=_api_token(cwd, environ), runtime_lock=lock)
            starter = serve or _serve
            server = starter(app, "127.0.0.1", port)
            thread = threading.Thread(target=server.run, name="assistant-api", daemon=True)
            thread.start()
            api_line = f"http://127.0.0.1:{port}"
        console.print(
            _banner(
                vault=settings.vault_root,
                channel=channel,
                api=api_line,
                onboarding=_alta(runtime),
            )
        )
        if install_signals:
            _install_stop(stop, server)
        runner = run_channel or (
            lambda call: _default_channel(
                call,
                console=console,
                read_line=read_line,
                cli=settings,
                cwd=cwd,
                environ=environ,
            )
        )
        return runner(ChannelCall(channel=channel, runtime=runtime, lock=lock, stop=stop))
    except (MessagingConfigError, CLIConfigError) as exc:
        console.print(_redact(str(exc), secrets))
        return 1
    finally:
        if server is not None:
            server.should_exit = True
        if thread is not None:
            thread.join(timeout=_API_JOIN_SECONDS)
        _close_runtime(runtime)


def _default_wizard(
    *,
    console: Console,
    env_path: Path,
    cwd: Path,
    environ: Mapping[str, str],
    read_line: Callable[[], str] | None,
) -> int:
    import getpass

    from obsidian_okf_assistant.channels.cli.init_wizard import probe_github, probe_ollama

    def ask(prompt: str) -> str:
        if read_line is not None:
            return read_line()
        return console.input(prompt)

    return run_init_wizard(
        console=console,
        input_fn=ask,
        secret_fn=getpass.getpass,
        ollama_probe_fn=probe_ollama,
        github_probe_fn=probe_github,
        env_path=env_path,
        cwd=cwd,
        environ=environ,
    )


def _default_runtime(settings: CLISettings) -> AssistantRuntime:
    from obsidian_okf_assistant.channels.cli.app import build_runtime

    return build_runtime(settings, argparse.Namespace(session_id="assistant-start"))


def _default_channel(
    call: ChannelCall,
    *,
    console: Console,
    read_line: Callable[[], str] | None,
    cli: CLISettings,
    cwd: Path,
    environ: Mapping[str, str],
) -> int:
    if call.channel == "chat":
        return _run_chat(call, console=console, read_line=read_line)
    from obsidian_okf_assistant.channels.messaging.__main__ import run_attached

    return run_attached(
        call.channel,
        call.runtime,
        cli=cli,
        lock=call.lock,
        cwd=cwd,
        environ=environ,
        stop=call.stop,
    )


def _run_chat(
    call: ChannelCall,
    *,
    console: Console,
    read_line: Callable[[], str] | None,
) -> int:
    from obsidian_okf_assistant.agent.models import TurnOrigin, TurnRequest

    call.runtime.ensure_task("cli-start", "chat")
    reader = read_line or (lambda: console.input("> "))
    while not call.stop.is_set():
        try:
            line = reader()
        except (EOFError, KeyboardInterrupt):
            return 0
        text = line.strip()
        if text in {"/exit", "/salir"}:
            return 0
        if text == "":
            continue
        with call.lock:
            result = call.runtime.run_turn(
                TurnRequest(task_id="cli-start", origin=TurnOrigin.USER, text=text)
            )
        console.print(result.reply, markup=False)
    return 0


def _paths(settings: CLISettings) -> PreflightCheck:
    if not settings.vault_root.is_dir():
        return PreflightCheck(
            name="notas",
            severity=CheckSeverity.ERROR,
            detail="No encuentro la carpeta de notas.",
        )
    if not settings.assistant_data_dir.parent.is_dir():
        return PreflightCheck(
            name="datos",
            severity=CheckSeverity.ERROR,
            detail="No encuentro dónde guardar los datos del asistente.",
        )
    return PreflightCheck(
        name="notas",
        severity=CheckSeverity.OK,
        detail=f"La carpeta de notas es {settings.vault_root}.",
    )


def _ollama(settings: CLISettings, http_client: _HttpGet | None) -> PreflightCheck:
    host = settings.ollama_host.rstrip("/")
    client = http_client or httpx.Client()
    owns = http_client is None
    try:
        try:
            response = client.get(f"{host}/api/tags", timeout=5.0)
        except (httpx.HTTPError, OSError):
            return PreflightCheck(name="ollama", severity=CheckSeverity.ERROR, detail=_OLLAMA_DOWN)
    finally:
        if owns and isinstance(client, httpx.Client):
            client.close()
    names = _model_names(response)
    if names is None:
        return PreflightCheck(name="ollama", severity=CheckSeverity.ERROR, detail=_OLLAMA_DOWN)
    primary = settings.primary_model
    if primary.casefold() not in {name.casefold() for name in names}:
        return PreflightCheck(
            name="modelo",
            severity=CheckSeverity.ERROR,
            detail=f"Instalá el modelo con: ollama pull {primary}",
        )
    if is_embedding_model(primary):
        return PreflightCheck(
            name="modelo",
            severity=CheckSeverity.ERROR,
            detail=_EMBEDDING_MODEL,
        )
    return PreflightCheck(
        name="modelo",
        severity=CheckSeverity.OK,
        detail=f"Ollama responde y el modelo {primary} está instalado.",
    )


def _model_names(response: httpx.Response) -> tuple[str, ...] | None:
    if response.status_code != 200:
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        return None
    names: list[str] = []
    for item in models:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            names.append(str(item["name"]))
    return tuple(names)


def _telegram(cwd: Path, environ: Mapping[str, str]) -> PreflightCheck:
    try:
        load_telegram_settings_from_env(cwd=cwd, base=merged_environ(cwd=cwd, base=environ))
    except MessagingConfigError:
        return PreflightCheck(
            name="telegram",
            severity=CheckSeverity.ERROR,
            detail=(
                "Falta el token o la lista de personas de Telegram. "
                "Completalo con: uv run assistant init"
            ),
        )
    return PreflightCheck(
        name="telegram",
        severity=CheckSeverity.OK,
        detail="Telegram está listo para escuchar.",
    )


def _github(cwd: Path, environ: Mapping[str, str]) -> PreflightCheck:
    try:
        GitHubBridgeSettings.load(cwd=cwd, base=merged_environ(cwd=cwd, base=environ))
    except MessagingConfigError:
        return PreflightCheck(
            name="github",
            severity=CheckSeverity.ERROR,
            detail="Falta la configuración de GitHub. Completala con: uv run assistant init",
        )
    return PreflightCheck(
        name="github",
        severity=CheckSeverity.OK,
        detail="GitHub está listo para escuchar.",
    )


def _api_host(cwd: Path, environ: Mapping[str, str]) -> PreflightCheck:
    merged = merged_environ(cwd=cwd, base=environ)
    host = merged.get("LOCAL_API_HOST", "127.0.0.1").strip()
    if host not in {"127.0.0.1", "localhost"}:
        return PreflightCheck(
            name="api",
            severity=CheckSeverity.ERROR,
            detail="La API local solo puede escuchar en 127.0.0.1 o localhost.",
        )
    port = merged.get("LOCAL_API_PORT", "18421").strip()
    try:
        number = int(port)
    except ValueError:
        number = 0
    if number < 1 or number > 65535:
        return PreflightCheck(
            name="api",
            severity=CheckSeverity.ERROR,
            detail="El puerto de la API local no sirve.",
        )
    return PreflightCheck(
        name="api",
        severity=CheckSeverity.OK,
        detail=f"La API local va a escuchar en http://127.0.0.1:{number}.",
    )


def _voice_importable() -> bool:
    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        return False
    return True


def _loads(loader: Callable[[], object]) -> bool:
    try:
        loader()
    except MessagingConfigError:
        return False
    return True


def _env_path(cwd: Path, raw: str) -> Path:
    path = Path(raw)
    if path.is_absolute():
        return path
    return cwd / path


def _load_settings(cwd: Path, environ: Mapping[str, str], env_path: Path) -> CLISettings:
    base = dict(environ)
    default = (cwd / ".env").resolve()
    if env_path.is_file() and env_path.resolve() != default:
        apply_dotenv(env_path.read_text(encoding="utf-8"), base)
    return CLISettings.load(cwd=cwd, base=base)


def _api_port(cwd: Path, environ: Mapping[str, str]) -> int:
    raw = merged_environ(cwd=cwd, base=environ).get("LOCAL_API_PORT", "18421")
    return int(raw)


def _api_token(cwd: Path, environ: Mapping[str, str]) -> str | None:
    token = merged_environ(cwd=cwd, base=environ).get("ASSISTANT_API_TOKEN", "").strip()
    return token or None


def _banner(*, vault: Path, channel: str, api: str | None, onboarding: str) -> str:
    lines = [f"Notas: {vault}", f"Canal: {channel}"]
    if api is not None:
        lines.append(f"Obsidian: {api}")
    lines.append(f"Alta: {onboarding}")
    lines.append("Ctrl+C para frenar.")
    return "\n".join(lines)


def _alta(runtime: AssistantRuntime) -> str:
    status = runtime.store.get_onboarding_state().status
    if status is OnboardingStatus.COMPLETED:
        return "el esquema ya está guardado"
    if status is OnboardingStatus.AWAITING_CONFIRMATION:
        return "falta aprobar el esquema"
    if status is OnboardingStatus.INTERVIEW_IN_PROGRESS:
        return "estamos armando el esquema"
    return "falta el primer esquema"


def _serve(app: object, host: str, port: int) -> _ApiServer:
    config = uvicorn.Config(
        cast(Any, app),
        host=host,
        port=port,
        log_level="warning",
        access_log=False,
    )
    return uvicorn.Server(config)


def _install_stop(stop: threading.Event, server: _ApiServer | None) -> None:
    import signal
    from types import FrameType

    def handler(signum: int, frame: FrameType | None) -> None:
        del signum, frame
        stop.set()
        if server is not None:
            server.should_exit = True

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)


def _close_runtime(runtime: AssistantRuntime) -> None:
    runtime.memory.close()
    runtime.store.close()


def _secrets(environ: Mapping[str, str]) -> tuple[str, ...]:
    found: list[str] = []
    for key in ("TELEGRAM_BOT_TOKEN", "GITHUB_BRIDGE_TOKEN", "ASSISTANT_API_TOKEN"):
        value = environ.get(key, "").strip()
        if value:
            found.append(value)
    return tuple(found)


def _redact(text: str, secrets: tuple[str, ...]) -> str:
    cleaned = text
    for secret in secrets:
        cleaned = sanitize_secret(cleaned, secret)
    return cleaned
