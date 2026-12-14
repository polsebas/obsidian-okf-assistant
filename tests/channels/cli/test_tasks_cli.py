"""Subcomandos de pendientes y recordatorios. No llaman al modelo."""

from __future__ import annotations

from pathlib import Path

from tests.channels.cli.harness import ScriptedModel, environ_for, run

ZONE = "America/Argentina/Buenos_Aires"


def _number(text: str, title: str) -> str:
    for line in text.splitlines():
        if title in line and line.startswith("#"):
            return line.split()[0]
    raise AssertionError(text)


def test_tasks_and_reminders_do_not_call_the_model(tmp_path: Path) -> None:
    env = environ_for(tmp_path)
    env["ASSISTANT_TIMEZONE"] = ZONE
    model = ScriptedModel(script=[])
    code, text, runtime = run(tmp_path, ["tasks", "list"], model=model, environ=env)
    try:
        assert code == 0
        assert text.strip() == "Ninguna tarea."
        assert runtime.timezone_name == ZONE
        assert model.requests == []
        added, listing, runtime = run(
            tmp_path,
            ["tasks", "add", "alfa", "--scope", "personal"],
            environ=env,
            runtime=runtime,
        )
        assert added == 0
        assert "#1 [personal] alfa" in listing
        second, _again, runtime = run(
            tmp_path,
            ["tasks", "add", "beta", "--scope", "agip"],
            environ=env,
            runtime=runtime,
        )
        assert second == 0
        scoped, scoped_text, runtime = run(
            tmp_path,
            ["tasks", "list", "--scope", "agip"],
            environ=env,
            runtime=runtime,
        )
        assert scoped == 0
        assert "[agip] beta" in scoped_text
        assert "alfa" not in scoped_text
        beta = _number(scoped_text, "beta")
        done, done_text, runtime = run(
            tmp_path,
            ["tasks", "done", beta],
            environ=env,
            runtime=runtime,
        )
        assert done == 0
        assert done_text.strip() == f"Hecha {beta} [agip] beta"
        left, left_text, runtime = run(
            tmp_path,
            ["tasks", "list"],
            environ=env,
            runtime=runtime,
        )
        assert left == 0
        assert "#1 [personal] alfa" in left_text
        assert "beta" not in left_text
        missing, _missing_text, runtime = run(
            tmp_path,
            ["tasks", "done", "9"],
            environ=env,
            runtime=runtime,
        )
        assert missing == 1
        runtime.tasks.schedule_reminder(
            "llamar",
            "2099-01-01T13:00:00Z",
            target_channel="cli",
            target_chat_id="local",
            scope="personal",
        )
        runtime.tasks.schedule_reminder(
            "otra",
            "2099-01-02T13:00:00Z",
            target_channel="cli",
            target_chat_id="local",
            scope="personal",
        )
        listed, listed_text, runtime = run(
            tmp_path,
            ["reminders", "list"],
            environ=env,
            runtime=runtime,
        )
        assert listed == 0
        assert "R1 2099-01-01 10:00 [personal] llamar" in listed_text
        assert "R2 2099-01-02 10:00 [personal] otra" in listed_text
        cancelled, cancelled_text, runtime = run(
            tmp_path,
            ["reminders", "cancel", "r1"],
            environ=env,
            runtime=runtime,
        )
        assert cancelled == 0
        assert cancelled_text.strip() == "Cancelado R1 [personal] llamar"
        rest, rest_text, runtime = run(
            tmp_path,
            ["reminders", "list"],
            environ=env,
            runtime=runtime,
        )
        assert rest == 0
        assert "llamar" not in rest_text
        assert "R1 2099-01-02 10:00 [personal] otra" in rest_text
        assert model.requests == []
    finally:
        runtime.memory.close()
        runtime.store.close()
