"""Voz, topes y redacción. Sin faster-whisper instalado y sin red."""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest
from pydantic import ValidationError

from obsidian_okf_assistant.agent.models import ApprovalCard
from obsidian_okf_assistant.channels.messaging.config import (
    MessagingConfigError,
    TelegramBridgeSettings,
    load_telegram_settings_from_env,
)
from obsidian_okf_assistant.channels.messaging.formatting import (
    build_telegram_card_keyboard,
    format_telegram_card,
    format_telegram_reply,
    sanitize_secret,
)
from obsidian_okf_assistant.channels.messaging.voice import (
    FasterWhisperTranscriber,
    VoiceTranscriptionError,
    VoiceUnavailableError,
    sanitize_transcript,
    transcribe_temp_audio,
    validate_voice_limits,
)

TOKEN = "123456789:AAH-test-secret"


class _Boom:
    def __init__(self) -> None:
        self.path: Path | None = None

    def transcribe(self, audio_path: Path, *, language: str | None = None) -> str:
        del language
        self.path = audio_path
        assert audio_path.is_file()
        raise RuntimeError("falló la transcripción")


class _Keep:
    def transcribe(self, audio_path: Path, *, language: str | None = None) -> str:
        del language
        assert audio_path.read_bytes() == b"ogg"
        return "hola"


def test_sanitize_transcript_drops_noise_and_keeps_spanish() -> None:
    assert sanitize_transcript("  Hola, ¿cómo va?  ") == "Hola, ¿cómo va?"
    assert sanitize_transcript("Subtítulos por la comunidad de Amara.org") is None
    assert sanitize_transcript("   ") is None
    assert sanitize_transcript("a") is None
    assert sanitize_transcript("hola hola hola hola hola") is None
    assert sanitize_transcript("gracias por ver el video") is None


def test_voice_limits_reject_before_any_download() -> None:
    validate_voice_limits(file_size=None, duration=None, max_bytes=10, max_seconds=5)
    validate_voice_limits(file_size=10, duration=5, max_bytes=10, max_seconds=5)
    with pytest.raises(VoiceTranscriptionError, match="bytes"):
        validate_voice_limits(file_size=11, duration=1, max_bytes=10, max_seconds=5)
    with pytest.raises(VoiceTranscriptionError, match="dura"):
        validate_voice_limits(file_size=1, duration=6, max_bytes=10, max_seconds=5)


def test_temp_audio_is_removed_when_transcribe_fails() -> None:
    boom = _Boom()
    with pytest.raises(RuntimeError, match="transcripción"):
        transcribe_temp_audio(b"ogg", suffix=".oga", transcriber=boom)
    assert boom.path is not None
    assert not boom.path.exists()
    assert not boom.path.parent.exists()
    assert transcribe_temp_audio(b"ogg", suffix="oga", transcriber=_Keep()) == "hola"


def test_missing_extra_raises_voice_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    real_import = builtins.__import__

    def blocked(name: str, *args: object, **kwargs: object) -> object:
        if name == "faster_whisper" or name.startswith("faster_whisper."):
            raise ImportError("no está")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked)
    with pytest.raises(VoiceUnavailableError, match="uv sync --extra voice"):
        FasterWhisperTranscriber().transcribe(Path("nota.oga"))


def test_av_open_drops_metadata_errors_for_pyav_19(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    from obsidian_okf_assistant.channels.messaging.voice import _compat_av_open

    seen: dict[str, object] = {}

    def open_(*args: object, **kwargs: object) -> str:
        seen["kwargs"] = dict(kwargs)
        if "metadata_errors" in kwargs:
            raise TypeError("metadata_errors")
        return "opened"

    module = types.ModuleType("av")
    module.open = open_  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "av", module)
    _compat_av_open()
    assert module.open("nota.oga", mode="r", metadata_errors="ignore") == "opened"
    kwargs = seen["kwargs"]
    assert isinstance(kwargs, dict)
    assert "metadata_errors" not in kwargs
    assert kwargs["mode"] == "r"


def test_decode_errors_become_a_user_facing_message(tmp_path: Path) -> None:
    audio = tmp_path / "nota.oga"
    audio.write_bytes(b"abc")

    class Broken:
        def transcribe(self, path: str, language: str | None = None) -> tuple[list[object], None]:
            del path, language
            raise TypeError("metadata_errors")

    engine = FasterWhisperTranscriber()
    engine._model = Broken()
    with pytest.raises(VoiceTranscriptionError, match="No pude transcribir"):
        engine.transcribe(audio, language="es")


def test_faster_whisper_is_imported_on_the_first_transcription(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    created = {"n": 0}

    class Segment:
        def __init__(self, text: str) -> None:
            self.text = text

    class FakeModel:
        def __init__(self, model_size: str, device: str, compute_type: str) -> None:
            created["n"] += 1
            assert model_size == "small"
            assert device == "cpu"
            assert compute_type == "int8"

        def transcribe(
            self,
            path: str,
            language: str | None = None,
            **kwargs: object,
        ) -> tuple[list[Segment], None]:
            assert path.endswith(".oga")
            assert language == "es"
            assert kwargs["vad_filter"] is True
            assert kwargs["condition_on_previous_text"] is False
            return [Segment(" hola "), Segment("mundo")], None

    module = types.ModuleType("faster_whisper")
    module.WhisperModel = FakeModel  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "faster_whisper", module)
    audio = tmp_path / "nota.oga"
    audio.write_bytes(b"abc")
    engine = FasterWhisperTranscriber()
    assert created["n"] == 0
    assert engine.transcribe(audio, language="es") == "hola mundo"
    engine.transcribe(audio, language="es")
    assert created["n"] == 1


def test_telegram_text_stays_inside_4096_and_callbacks_inside_64_bytes() -> None:
    url = f"https://api.telegram.org/bot{TOKEN}/getUpdates"
    redacted = sanitize_secret(url, TOKEN)
    assert TOKEN not in redacted
    assert "/bot[REDACTED]/" in redacted
    hidden = sanitize_secret(url, "")
    assert TOKEN not in hidden
    assert "/bot[REDACTED]/" in hidden
    assert sanitize_secret(f"falla {TOKEN}", "") == f"falla {TOKEN}"

    reply = format_telegram_reply("á" * 5000)
    assert len(reply) == 4096
    assert reply.endswith("...[TRUNCATED]")
    assert format_telegram_reply("   ") == "Sin texto."

    card = ApprovalCard(
        command_id="write-1",
        approved_payload_hash="abc",
        expected_sha256=None,
        unified_diff="pasos\n" + ("+linea\n" * 2000),
        created_at="2026-12-11T12:00:00Z",
        expires_at="2026-12-12T12:00:00Z",
        operation="write",
    )
    rendered = format_telegram_card(card, source_path="projects/alpha.md", summary="pasos")
    assert len(rendered) <= 4096
    assert "operación: write" in rendered
    assert "path: projects/alpha.md" in rendered
    assert "resumen: pasos" in rendered
    assert rendered.count("pasos") == 1
    assert "...[DIFF TRUNCATED]" in rendered

    board = build_telegram_card_keyboard("a" * 61)
    row = board["inline_keyboard"]
    assert isinstance(row, list)
    buttons = row[0]
    assert isinstance(buttons, list)
    assert buttons[0]["callback_data"] == f"ap:{'a' * 61}"
    assert len(buttons[0]["callback_data"].encode("utf-8")) == 64
    assert len(buttons) == 2
    uncertain = build_telegram_card_keyboard("cmd", uncertain=True)
    urow = uncertain["inline_keyboard"]
    assert isinstance(urow, list)
    ubuttons = urow[0]
    assert isinstance(ubuttons, list)
    assert ubuttons[2]["callback_data"] == "rc:cmd"
    with pytest.raises(ValueError, match="64"):
        build_telegram_card_keyboard("b" * 62)


def test_telegram_settings_fail_closed_and_default_to_all_scopes(tmp_path: Path) -> None:
    with pytest.raises(MessagingConfigError, match="TELEGRAM_BOT_TOKEN"):
        load_telegram_settings_from_env(
            cwd=tmp_path,
            base={"TELEGRAM_BOT_TOKEN": "  ", "TELEGRAM_ALLOWED_USER_IDS": "1"},
        )
    with pytest.raises(MessagingConfigError, match="ALLOWED") as empty:
        load_telegram_settings_from_env(
            cwd=tmp_path,
            base={"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_ALLOWED_USER_IDS": ""},
        )
    assert TOKEN not in str(empty.value)
    for raw in ("0", "-3", "abc", "42,0"):
        with pytest.raises(MessagingConfigError, match="ALLOWED"):
            load_telegram_settings_from_env(
                cwd=tmp_path,
                base={"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_ALLOWED_USER_IDS": raw},
            )
    with pytest.raises(MessagingConfigError, match="POLL"):
        load_telegram_settings_from_env(
            cwd=tmp_path,
            base={
                "TELEGRAM_BOT_TOKEN": TOKEN,
                "TELEGRAM_ALLOWED_USER_IDS": "4",
                "TELEGRAM_POLL_TIMEOUT_SECONDS": "61",
            },
        )
    with pytest.raises(ValidationError):
        TelegramBridgeSettings(bot_token="t", allowed_user_ids=())
    settings = load_telegram_settings_from_env(
        cwd=tmp_path,
        base={
            "TELEGRAM_BOT_TOKEN": f"  {TOKEN}  ",
            "TELEGRAM_ALLOWED_USER_IDS": "42, 7",
            "TELEGRAM_SCOPES": "",
            "TELEGRAM_VOICE_LANGUAGE": "",
        },
    )
    assert settings.bot_token == TOKEN
    assert settings.allowed_user_ids == (42, 7)
    assert settings.scopes is None
    assert settings.voice_language is None
    assert settings.poll_timeout_seconds == 25
    assert settings.voice_model == "small"
    assert settings.max_voice_seconds == 300
    assert settings.max_voice_bytes == 10_485_760
    assert TOKEN not in repr(settings)
    scoped = load_telegram_settings_from_env(
        cwd=tmp_path,
        base={
            "TELEGRAM_BOT_TOKEN": TOKEN,
            "TELEGRAM_ALLOWED_USER_IDS": "42",
            "TELEGRAM_SCOPES": "work, personal",
        },
    )
    assert scoped.scopes == ("work", "personal")
    assert scoped.voice_language == "es"


def test_loader_rejects_bad_env_and_keeps_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError):
        TelegramBridgeSettings(bot_token="   ", allowed_user_ids=(1,))
    with pytest.raises(ValidationError):
        TelegramBridgeSettings(bot_token="t", allowed_user_ids=(1,), api_base_url="   ")
    with pytest.raises(ValidationError):
        TelegramBridgeSettings(bot_token="t", allowed_user_ids=(1,), voice_model="   ")
    blank = TelegramBridgeSettings(
        bot_token="t",
        allowed_user_ids=(1,),
        scopes=(),
        voice_language="",
        api_base_url="https://api.telegram.org/",
    )
    assert blank.scopes is None
    assert blank.voice_language is None
    assert blank.api_base_url == "https://api.telegram.org"
    env = tmp_path / ".env"
    env.write_text("ESTO_NO\n", encoding="utf-8")
    with pytest.raises(MessagingConfigError):
        load_telegram_settings_from_env(cwd=tmp_path, base={})
    env.unlink()
    with pytest.raises(MessagingConfigError, match="MAX_VOICE_SECONDS"):
        load_telegram_settings_from_env(
            cwd=tmp_path,
            base={
                "TELEGRAM_BOT_TOKEN": TOKEN,
                "TELEGRAM_ALLOWED_USER_IDS": "3",
                "TELEGRAM_MAX_VOICE_SECONDS": "no",
            },
        )
    with pytest.raises(MessagingConfigError, match="MAX_VOICE_BYTES"):
        load_telegram_settings_from_env(
            cwd=tmp_path,
            base={
                "TELEGRAM_BOT_TOKEN": TOKEN,
                "TELEGRAM_ALLOWED_USER_IDS": "3",
                "TELEGRAM_MAX_VOICE_BYTES": "0",
            },
        )
    tuned = load_telegram_settings_from_env(
        cwd=tmp_path,
        base={
            "TELEGRAM_BOT_TOKEN": TOKEN,
            "TELEGRAM_ALLOWED_USER_IDS": "3",
            "TELEGRAM_VOICE_MODEL": "  ",
            "TELEGRAM_VOICE_LANGUAGE": "en",
            "TELEGRAM_MAX_VOICE_SECONDS": "120",
        },
    )
    assert tuned.voice_model == "small"
    assert tuned.voice_language == "en"
    assert tuned.max_voice_seconds == 120

    def invalid(*_args: object, **_kwargs: object) -> TelegramBridgeSettings:
        raise ValidationError.from_exception_data("TelegramBridgeSettings", [])

    monkeypatch.setattr(
        "obsidian_okf_assistant.channels.messaging.config.TelegramBridgeSettings",
        invalid,
    )
    with pytest.raises(MessagingConfigError, match="inválido") as hidden:
        load_telegram_settings_from_env(
            cwd=tmp_path,
            base={"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_ALLOWED_USER_IDS": "3"},
        )
    assert TOKEN not in str(hidden.value)


def test_format_edges_and_empty_suffix() -> None:
    assert format_telegram_reply("hola", max_chars=0) == ""
    assert format_telegram_reply("hola mundo", max_chars=4) == "...["
    card = ApprovalCard(
        command_id="write-9",
        approved_payload_hash="abc",
        expected_sha256=None,
        unified_diff="--- projects/alpha.md\n+++ projects/alpha.md\n",
        created_at="2026-12-11T12:00:00Z",
        expires_at="2026-12-12T12:00:00Z",
    )
    short = format_telegram_card(card, max_chars=12)
    assert len(short) <= 12
    assert "...[DIFF TRUNCATED]"[:12] in short or len(short) == 12
    shown = format_telegram_card(card)
    assert "path: projects/alpha.md" in shown
    assert "resumen:" not in shown
    nameless = card.model_copy(update={"unified_diff": "+++ solo\n"})
    assert "path: (sin path)" in format_telegram_card(nameless)

    class _Bin:
        def transcribe(self, audio_path: Path, *, language: str | None = None) -> str:
            del language
            assert audio_path.suffix == ".bin"
            assert audio_path.is_file()
            return "bin"

    assert transcribe_temp_audio(b"a", suffix="", transcriber=_Bin()) == "bin"
