"""Voz local. Importar este módulo no exige el extra ``voice``."""

from __future__ import annotations

import logging
import shutil
import tempfile
from pathlib import Path
from typing import Any, Protocol

_LOG = logging.getLogger(__name__)
_DECODE_ERRORS = (OSError, RuntimeError, TypeError, ValueError)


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


_HALLUCINATIONS = (
    "subtitulos por la comunidad de amara org",
    "subtitulos realizados por la comunidad de amara org",
    "amara org",
    "gracias por ver el video",
    "suscribete al canal",
    "thank you for watching",
    "thanks for watching",
    "subtitles by",
    "mbc 뉴스",
)


def sanitize_transcript(text: str) -> str | None:
    """Descarta ruido y alucinaciones. Si sirve, devuelve el texto limpio."""
    cleaned = " ".join(text.split()).strip()
    if sum(character.isalnum() for character in cleaned) < 2:
        return None
    folded = _fold_transcript(cleaned)
    soft = " ".join(
        "".join(char if char.isalnum() or char.isspace() else " " for char in cleaned).casefold().split()
    )
    if any(phrase in folded or phrase in soft for phrase in _HALLUCINATIONS):
        return None
    if _is_loop(folded):
        return None
    return cleaned


def _fold_transcript(text: str) -> str:
    import unicodedata

    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    cleaned = "".join(character if character.isalnum() or character.isspace() else " " for character in ascii_text)
    return " ".join(cleaned.casefold().split())


def _is_loop(folded: str) -> bool:
    words = folded.split()
    if len(words) < 4:
        return False
    for size in (1, 2, 3):
        if len(words) < size * 4:
            continue
        phrase = words[:size]
        repeats = 1
        index = size
        while index + size <= len(words) and words[index : index + size] == phrase:
            repeats += 1
            index += size
        if repeats >= 4 and index >= int(len(words) * 0.8):
            return True
    return False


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
        _compat_av_open()
        segments: Any
        try:
            segments, _info = model.transcribe(
                str(audio_path),
                language=language,
                vad_filter=True,
                condition_on_previous_text=False,
            )
        except _DECODE_ERRORS as exc:
            _LOG.warning("transcripcion falló: %s", type(exc).__name__)
            raise VoiceTranscriptionError(
                "No pude transcribir ese audio. Probá de nuevo o seguí por texto."
            ) from exc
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


def _compat_av_open() -> None:
    """PyAV 19 ya no acepta ``metadata_errors``, y faster-whisper 1.2 todavía lo manda."""
    try:
        import av
    except ImportError:
        return
    current: Any = av.open
    if getattr(current, "_okf_compat", False):
        return

    def open_compat(*args: object, **kwargs: object) -> object:
        kwargs.pop("metadata_errors", None)
        kwargs.pop("metadata_encoding", None)
        return current(*args, **kwargs)

    open_compat._okf_compat = True  # type: ignore[attr-defined]
    av.open = open_compat  # type: ignore[assignment]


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
