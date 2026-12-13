"""Whisper CLI and checked SRT inputs for the L1 ASR document."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from threading import Event
from typing import Any
from uuid import uuid4

from ..cache import WorkDir, atomic_write_json, atomic_write_text
from ..config import redact_secrets, resolve_vad_model, resolve_whisper_bin, resolve_whisper_model
from ..core.glossary import sanitize_asr_prompt
from ..core.render import parse_srt
from ..core.timeline import build_asr_document, parse_whisper_vad_map
from ..schema import (
    ASR_SCHEMA_VERSION, AsrDocument, AsrSegment, AsrSpan, TimingQuality, read_json_file,
)
from .media import _run_cancellable


class WhisperError(RuntimeError):
    """Whisper execution or SRT import failed."""


class WhisperCancelledError(WhisperError):
    """The caller cancelled Whisper recognition."""


def _safe_native(value: Any) -> Any:
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, list):
        return [_safe_native(item) for item in value]
    if isinstance(value, dict):
        return {redact_secrets(key): _safe_native(item) for key, item in value.items()}
    return value


def run_whisper_asr(
    audio: str | Path, work_dir: WorkDir | str | Path, *, language: str = "ja",
    whisper_bin: str | Path | None = None, whisper_model: str | Path | None = None,
    vad_model: str | Path | None = None, threads: int = 4, prompt: str | None = None,
    duration_ms: int | None = None, cancel_event: Event | None = None,
) -> AsrDocument:
    if cancel_event is not None and cancel_event.is_set():
        raise WhisperCancelledError("Whisper recognition cancelled.")
    if language not in ("ja", "en"):
        raise WhisperError("Whisper language must be ja or en.")
    if type(threads) is not int or threads < 1:
        raise WhisperError("Whisper threads must be a positive integer.")
    work = work_dir if isinstance(work_dir, WorkDir) else WorkDir(work_dir)
    try:
        binary = resolve_whisper_bin(whisper_bin)
        model = resolve_whisper_model(whisper_model)
        vad = resolve_vad_model(vad_model)
        audio_path = Path(audio).absolute()
        l1_dir = work.l1_dir.absolute()
        staging = l1_dir / uuid4().hex
        prefix = staging / "native"
        for label, path in (
            ("whisper-cli", binary), ("Whisper model", model), ("VAD model", vad),
            ("audio", audio), ("absolute audio", audio_path), ("work directory", work.root),
            ("L1 directory", l1_dir), ("output prefix", prefix),
        ):
            value = str(path)
            if redact_secrets(value) != value:
                raise WhisperError(redact_secrets(
                    f"Refusing to run whisper-cli: {label} path contains a credential pattern."
                ))
        cleaned = sanitize_asr_prompt(redact_secrets(prompt) if prompt else None, language)
        l1_dir.mkdir(parents=True, exist_ok=True)
        staging.mkdir(mode=0o700)
        try:
            args = [
                str(binary), "-m", str(model), "-f", str(audio_path), "-l", language,
                "-t", str(threads), "-ml", "0" if language == "ja" else "60",
            ]
            if language == "en":
                args.append("-sow")
            args.extend(["-ojf", "--vad", "-vm", str(vad), "-of", str(prefix)])
            if cleaned:
                args.extend(["--prompt", cleaned])
            try:
                if cancel_event is None:
                    result = subprocess.run(
                        args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8",
                        errors="replace", timeout=900, check=False,
                    )
                else:
                    result = _run_cancellable(
                        args, 900, cancel_event, WhisperCancelledError("Whisper recognition cancelled."),
                        merge_output=True,
                    )
            except subprocess.TimeoutExpired as exc:
                captured = exc.stdout or ""
                if isinstance(captured, bytes):
                    captured = captured.decode("utf-8", errors="replace")
                atomic_write_text(work.whisper_log_path, redact_secrets(captured))
                raise WhisperError("whisper-cli timed out after 900 seconds.") from None

            log = redact_secrets(result.stdout)
            atomic_write_text(work.whisper_log_path, log)
            if result.returncode:
                raise WhisperError(f"whisper-cli exited with status {result.returncode}. {log.strip()[-1000:]}")
            native = _safe_native(read_json_file(prefix.with_suffix(".json"), utf8_errors="replace"))
            if not isinstance(native, dict) or not isinstance(native.get("transcription"), list):
                raise WhisperError("Invalid Whisper JSON: transcription must be an array.")
            doc = build_asr_document(
                native, language, vad_map=parse_whisper_vad_map(result.stdout), duration_ms=duration_ms,
            )
            atomic_write_json(work.whisper_native_json_path, native)
            return doc
        finally:
            shutil.rmtree(staging)
    except (OSError, ValueError, TypeError, subprocess.SubprocessError, RecursionError) as exc:
        raise WhisperError(redact_secrets(str(exc))) from None


def import_from_srt(
    path: str | Path, *, language: str = "ja", duration_ms: int | None = None,
) -> AsrDocument:
    try:
        cues = parse_srt(Path(path).read_text(encoding="utf-8-sig"))
        segments = tuple(
            AsrSegment(i, cue.start_ms, cue.end_ms, redact_secrets(cue.text))
            for i, cue in enumerate(cues)
        )
        return AsrDocument(
            schema_version=ASR_SCHEMA_VERSION, language=language, source_kind="srt_import",
            duration_ms=duration_ms if duration_ms is not None else (segments[-1].end_ms if segments else 0),
            timing_quality=TimingQuality("imported_srt", False, False, 0, 0), segments=segments,
            spans=tuple(
                AsrSpan(seg.index, seg.start_ms, seg.end_ms, seg.text, seg.index, "srt_cue")
                for seg in segments
            ),
        )
    except (OSError, ValueError) as exc:
        raise WhisperError(redact_secrets(str(exc))) from None
