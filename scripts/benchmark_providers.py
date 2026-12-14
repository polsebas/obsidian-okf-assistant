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
    parser.add_argument("--lemonade-url", default="")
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
    lemonade_url = args.lemonade_url.strip() or _lemonade_url(base)
    profiles = (
        ("ollama", base.ollama_host, None, base.primary_model),
        ("lemonade", lemonade_url, "not-provided", base.primary_model),
    )
    rows: list[tuple[str, ...]] = []
    for provider, url, api_key, model_id in profiles:
        if provider != "ollama" and not url:
            rows.append((provider, model_id, "-", "0", "0", "no: falta LLM_BASE_URL"))
            continue
        rows.append(_run_profile(vault, root, provider, url, api_key, model_id))
    _print_table(rows)
    return 0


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
            tools = {"n": 0}
            original = runtime.agent.run

            def spy(*args: object, **kwargs: object) -> object:
                result = original(*args, **kwargs)
                found = getattr(result, "tools", None) or []
                tools["n"] = len(found)
                return result

            runtime.agent.run = spy  # type: ignore[method-assign]
            try:
                runtime.ensure_task(f"bench-{provider}", "benchmark")
                before = len(runtime.list_pending_cards())
                result = runtime.run_turn(
                    TurnRequest(
                        task_id=f"bench-{provider}",
                        origin=TurnOrigin.USER,
                        text=_PROMPT,
                    )
                )
                cards = len(runtime.list_pending_cards()) - before
                valid = "sí" if result.reply.strip() else "no"
            finally:
                runtime.memory.close()
                runtime.store.close()
    except Exception as exc:  # noqa: BLE001
        elapsed = time.perf_counter() - started
        return (provider, model_id, f"{elapsed:.2f}", "0", "0", f"no: {exc}")
    elapsed = time.perf_counter() - started
    return (provider, model_id, f"{elapsed:.2f}", str(tools["n"]), str(cards), valid)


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
