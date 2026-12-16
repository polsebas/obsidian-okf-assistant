"""Voz local. Importar este módulo no exige el extra ``voice``."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any, Protocol


def voice_backend_label() -> str:
    """Qué hay para transcribir, sin cargar el modelo."""
    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        return "solo texto"
    return "faster-whisper disponible"


VOICE_EXTRA_HINT = (
    "La voz local no está activa. "
    "Instalá el extra con `uv sync --extra voice` o seguí por texto."
)


class VoiceTranscriptionError(Exception):
    """El audio no se puede usar."""


class VoiceUnavailableError(VoiceTranscriptionError):
    """Falta ``faster-whisper``. El puente sigue en pie."""


class VoiceTranscriber(Protocol):
    """Transcribe un archivo ya en disco."""

    def transcribe(self, audio_path: Path, *, language: str | None = None) -> str:
        """Devuelve el texto. Vacío si no hubo palabras."""


def validate_voice_limits(
    *,
    file_size: int | None,
    duration: int | None,
    max_bytes: int,
    max_seconds: int,
) -> None:
    """Rechaza el audio antes de descargarlo. ``None`` no alcanza para decidir."""
    if file_size is not None and (file_size < 0 or file_size > max_bytes):
        raise VoiceTranscriptionError(f"el audio pesa {file_size} bytes y el tope es {max_bytes}")
    if duration is not None and (duration < 0 or duration > max_seconds):
        raise VoiceTranscriptionError(f"el audio dura {duration}s y el tope es {max_seconds}s")


class FasterWhisperTranscriber:
    """Whisper en la máquina. El modelo se carga en el primer audio."""

    def __init__(
        self,
        model_size: str = "small",
        *,
        device: str = "cpu",
        compute_type: str = "int8",
    ) -> None:
        self.model_size = model_size
        self.device = device
        self.compute_type = compute_type
        self._model: Any = None

    def transcribe(self, audio_path: Path, *, language: str | None = None) -> str:
        model = self._model
        if model is None:
            model = self._load()
            self._model = model
        segments: Any
        segments, _info = model.transcribe(str(audio_path), language=language)
        parts: list[str] = []
        for segment in segments:
            text = getattr(segment, "text", "")
            if isinstance(text, str):
                parts.append(text)
        return "".join(parts).strip()

    def _load(self) -> Any:
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise VoiceUnavailableError(VOICE_EXTRA_HINT) from exc
        return WhisperModel(
            self.model_size,
            device=self.device,
            compute_type=self.compute_type,
        )


def transcribe_temp_audio(
    audio_bytes: bytes,
    *,
    suffix: str,
    transcriber: VoiceTranscriber,
    language: str | None = None,
) -> str:
    """Escribe el audio, transcribe y borra el archivo aunque ``transcribe`` falle."""
    extension = suffix if suffix.startswith(".") else f".{suffix}"
    if extension == ".":
        extension = ".bin"
    directory = Path(tempfile.mkdtemp(prefix="okf-voice-"))
    path = directory / f"audio{extension}"
    try:
        path.write_bytes(audio_bytes)
        try:
            return transcriber.transcribe(path, language=language)
        finally:
            path.unlink(missing_ok=True)
    finally:
        shutil.rmtree(directory, ignore_errors=True)
