"""Compara Ollama contra un servidor OpenAI-compatible. Pytest no lo ejecuta."""

from __future__ import annotations

import argparse
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from obsidian_okf_assistant.agent.models import TurnOrigin, TurnRequest
from obsidian_okf_assistant.channels.cli.app import build_runtime
from obsidian_okf_assistant.channels.cli.config import CLIConfigError, CLISettings

_PROMPT = (
    "Leé una nota corta del vault con read_note. "
    "Si no hay ninguna, proponé Inbox/bench-ab.md con propose_write "
    "y un párrafo de una línea. No apruebes la tarjeta."
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark A/B de proveedores locales.")
    parser.add_argument("--vault", default="dev-vault")
    parser.add_argument("--ollama-url", default=None)
    parser.add_argument("--lemonade-url", default=None)
    parser.add_argument("--ollama-model", default=None)
    parser.add_argument("--lemonade-model", default=None)
    args = parser.parse_args(argv)
    root = Path.cwd()
    vault = Path(args.vault)
    if not vault.is_absolute():
        vault = root / vault
    if not vault.is_dir():
        print(f"no existe el vault {vault}")
        return 1
    try:
        base = CLISettings.load(cwd=root)
    except CLIConfigError as exc:
        print(str(exc))
        return 1
    ollama_url = _flag(args.ollama_url) or base.ollama_host
    lemonade_url = _flag(args.lemonade_url) or _lemonade_url(base)
    ollama_model = _flag(args.ollama_model) or base.primary_model
    lemonade_model = _flag(args.lemonade_model) or base.primary_model
    profiles = (
        ("ollama", ollama_url, None, ollama_model),
        ("lemonade", lemonade_url, "not-provided", lemonade_model),
    )
    rows: list[tuple[str, ...]] = []
    for provider, url, api_key, model_id in profiles:
        if provider != "ollama" and not url:
            rows.append((provider, model_id, "-", "0", "0", "error"))
            continue
        rows.append(_run_profile(vault, root, provider, url, api_key, model_id))
    _print_table(rows)
    return 0


def _flag(value: str | None) -> str:
    return value.strip() if isinstance(value, str) else ""


def _lemonade_url(settings: CLISettings) -> str:
    if settings.provider in {"lemonade", "openai_like"} and settings.llm_base_url:
        return settings.llm_base_url
    return ""


def _run_profile(
    vault: Path,
    root: Path,
    provider: str,
    base_url: str,
    api_key: str | None,
    model_id: str,
) -> tuple[str, ...]:
    started = time.perf_counter()
    try:
        with TemporaryDirectory(prefix="okf-bench-") as raw:
            data = Path(raw)
            environ = {
                "OKF_VAULT_ROOT": str(vault),
                "ASSISTANT_DATA_DIR": str(data),
                "OKF_SKILLS_ROOT": str(root / "skills"),
                "LLM_PROVIDER": provider,
                "LLM_BASE_URL": base_url,
                "LLM_MODEL_PRIMARY": model_id,
            }
            if provider == "ollama":
                environ["OLLAMA_HOST"] = base_url
            if api_key:
                environ["LLM_API_KEY"] = api_key
            settings = CLISettings.load(cwd=root, base=environ)
            settings.validate_paths()
            runtime = build_runtime(settings, argparse.Namespace(session_id=f"bench-{provider}"))
            observed = {"tools": 0, "text": "", "failed": False}
            original = runtime.agent.run

            def spy(*args: object, **kwargs: object) -> object:
                result = original(*args, **kwargs)
                found = getattr(result, "tools", None) or []
                observed["tools"] = len(found)
                raw = getattr(result, "content", None)
                observed["text"] = raw.strip() if isinstance(raw, str) else ""
                observed["failed"] = _run_failed(result)
                return result

            runtime.agent.run = spy  # type: ignore[method-assign]
            try:
                runtime.ensure_task(f"bench-{provider}", "benchmark")
                before = len(runtime.list_pending_cards())
                runtime.run_turn(
                    TurnRequest(
                        task_id=f"bench-{provider}",
                        origin=TurnOrigin.USER,
                        text=_PROMPT,
                    )
                )
                cards = len(runtime.list_pending_cards()) - before
                useful = observed["tools"] > 0 or bool(observed["text"])
                valid = "error" if observed["failed"] or not useful else "sí"
            finally:
                runtime.memory.close()
                runtime.store.close()
    except Exception:  # noqa: BLE001
        elapsed = time.perf_counter() - started
        return (provider, model_id, f"{elapsed:.2f}", "0", "0", "error")
    elapsed = time.perf_counter() - started
    return (provider, model_id, f"{elapsed:.2f}", str(observed["tools"]), str(cards), valid)


def _run_failed(result: object) -> bool:
    """Agno traga el 404 y deja el mensaje en ``content`` con status error."""
    status = getattr(result, "status", None)
    label = getattr(status, "value", None)
    if label is None:
        label = "" if status is None else str(status)
    return str(label).casefold().endswith("error")


def _print_table(rows: list[tuple[str, ...]]) -> None:
    header = ("proveedor", "modelo", "latencia_s", "tool_calls", "cards", "respuesta")
    widths = [len(item) for item in header]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))
    line = "  ".join(header[index].ljust(widths[index]) for index in range(len(header)))
    print(line)
    print("  ".join("-" * width for width in widths))
    for row in rows:
        print("  ".join(row[index].ljust(widths[index]) for index in range(len(header))))


if __name__ == "__main__":
    raise SystemExit(main())
