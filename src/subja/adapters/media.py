"""Local ffprobe and ffmpeg operations."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from ..config import redact_secrets
from ..schema import loads_strict_json


class MediaError(RuntimeError):
    """A media subprocess or validation failed."""


@dataclass(frozen=True, slots=True)
class AudioTrack:
    index: int
    codec: str | None
    channels: int | None
    sample_rate: int | None
    language: str | None


@dataclass(frozen=True, slots=True)
class MediaInfo:
    duration_ms: int
    width: int
    height: int
    audio_tracks: tuple[AudioTrack, ...]


def _run(
    executable: str | Path, args: list[str], timeout: int, *, cwd: Path | None = None,
) -> str:
    binary = os.fspath(executable)
    if os.path.dirname(binary):
        binary = str(Path(binary).expanduser().absolute())
    try:
        result = subprocess.run(
            [binary, *args], cwd=cwd, capture_output=True, encoding="utf-8",
            errors="replace", timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise MediaError(redact_secrets(str(exc))) from None
    if result.returncode:
        detail = redact_secrets(result.stderr or result.stdout).strip()[-1000:]
        name = redact_secrets(Path(binary).name)
        raise MediaError(f"{name} exited with status {result.returncode}. {detail}")
    return result.stdout


def _positive_int(value: int | str | None) -> int | None:
    if type(value) is int:
        return value if value > 0 else None
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value) or None
    return None


def _probe_media(path: str | Path, ffprobe: str | Path) -> tuple[MediaInfo, Decimal]:
    raw = _run(ffprobe, [
        "-v", "error", "-protocol_whitelist", "file,pipe", "-show_streams",
        "-show_format", "-of", "json", str(Path(path).absolute()),
    ], 30)
    try:
        data = loads_strict_json(raw)
        duration = Decimal(str(data["format"]["duration"]))
        if not duration.is_finite() or duration <= 0:
            raise ValueError("invalid duration")
        width = height = 0
        tracks = []
        for stream in data["streams"]:
            kind = stream.get("codec_type")
            if kind == "video" and not stream.get("disposition", {}).get("attached_pic") and not width:
                width = _positive_int(stream.get("width")) or 0
                height = _positive_int(stream.get("height")) or 0
                if not width or not height:
                    raise ValueError("invalid video dimensions")
            elif kind == "audio":
                index = stream["index"]
                if type(index) is not int or index < 0:
                    raise ValueError("invalid audio stream index")
                codec = stream.get("codec_name")
                language = stream.get("tags", {}).get("language")
                tracks.append(AudioTrack(
                    index, redact_secrets(codec) if isinstance(codec, str) else None,
                    _positive_int(stream.get("channels")), _positive_int(stream.get("sample_rate")),
                    redact_secrets(language) if isinstance(language, str) else None,
                ))
        if not width and not tracks:
            raise ValueError("no audio or video streams")
        return MediaInfo(round(duration * 1000), width, height, tuple(tracks)), duration
    except (AttributeError, InvalidOperation, KeyError, TypeError, ValueError, OverflowError) as exc:
        raise MediaError(redact_secrets(f"Invalid ffprobe media data: {exc}")) from None


def probe_media(path: str | Path, *, ffprobe: str | Path = "ffprobe") -> MediaInfo:
    return _probe_media(path, ffprobe)[0]


def _check_output(path: Path) -> None:
    if not path.is_file() or not path.stat().st_size:
        raise MediaError("ffmpeg produced an empty or missing output.")


def extract_audio_wav(
    source: str | Path, output: str | Path, *, ffmpeg: str | Path = "ffmpeg",
) -> Path:
    target = Path(output)
    try:
        if target.resolve() == Path(source).resolve():
            raise MediaError("WAV output must differ from the source path.")
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as staging:
            temp = Path(staging).absolute() / "audio.wav.tmp"
            _run(ffmpeg, [
                "-nostdin", "-v", "error", "-y", "-protocol_whitelist", "file,pipe",
                "-i", str(Path(source).absolute()), "-map", "0:a:0", "-vn",
                "-af", "aresample=async=1:first_pts=0", "-ac", "1", "-ar", "16000",
                "-c:a", "pcm_s16le", "-f", "wav", str(temp),
            ], 300)
            _check_output(temp)
            os.replace(temp, target)
    except (OSError, ValueError) as exc:
        raise MediaError(redact_secrets(str(exc))) from None
    return target


def check_subtitles_filter(*, ffmpeg: str | Path = "ffmpeg") -> bool:
    filters = _run(ffmpeg, ["-hide_banner", "-filters"], 30)
    return bool(re.search(r"^\s*[TSC.]{3}\s+subtitles\s", filters, re.MULTILINE))


def burn_subtitles(
    source: str | Path, subtitles: str | Path, output: str | Path, *,
    ffmpeg: str | Path = "ffmpeg", ffprobe: str | Path = "ffprobe",
    crf: int = 23, preset: str = "veryfast", threads: int = 0, audio_codec: str = "aac",
) -> Path:
    source, subtitles, target = Path(source), Path(subtitles), Path(output)
    if type(crf) is not int or not 0 <= crf <= 51:
        raise MediaError("CRF must be an integer from 0 to 51.")
    if type(threads) is not int or threads < 0:
        raise MediaError("Burn threads must be a non-negative integer.")
    if not preset.strip() or not audio_codec.strip():
        raise MediaError("Burn preset and audio codec must be non-empty.")
    try:
        if target.resolve() in (source.resolve(), subtitles.resolve()):
            raise MediaError("Burn output must differ from the source and subtitles paths.")
        if not check_subtitles_filter(ffmpeg=ffmpeg):
            raise MediaError("ffmpeg lacks the subtitles filter. Install a build with libass.")
        media, duration = _probe_media(source, ffprobe)
        if not media.width:
            raise MediaError("Burn requires a video stream.")
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent, prefix=".subja-burn-") as staging:
            folder = Path(staging).absolute()
            # FFmpeg's filter parser sees a fixed local name, even on Windows.
            shutil.copyfile(subtitles, folder / "subtitles")
            temp = folder / "output.part.mp4"
            _run(ffmpeg, [
                "-nostdin", "-v", "error", "-y", "-protocol_whitelist", "file,pipe",
                "-i", str(source.absolute()), "-vf", "subtitles=subtitles",
                "-map", "0:V:0", "-map", "0:a:0?", "-c:v", "libx264", "-preset", preset,
                "-crf", str(crf), "-threads", str(threads), "-pix_fmt", "yuv420p", "-c:a", audio_codec,
                "-movflags", "+faststart", str(temp),
            ], max(1800, int(duration * 2)), cwd=folder)
            _check_output(temp)
            output_media, output_duration = _probe_media(temp, ffprobe)
            if not output_media.width:
                raise MediaError("Burn output is missing a video stream.")
            if abs(output_duration - duration) >= Decimal("0.3"):
                raise MediaError("Burn output duration differs from the input by at least 0.3 seconds.")
            _run(ffmpeg, [
                "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file,pipe",
                "-i", str(temp), "-f", "null", "-",
            ], max(300, int(duration * 2)))
            os.replace(temp, target)
    except (OSError, ValueError) as exc:
        raise MediaError(redact_secrets(str(exc))) from None
    return target


def count_ass_packets(path: str | Path, *, ffprobe: str | Path = "ffprobe") -> int:
    raw = _run(ffprobe, [
        "-v", "error", "-protocol_whitelist", "file,pipe", "-select_streams", "s:0",
        "-show_packets", "-show_entries", "packet=stream_index", "-of", "json",
        str(Path(path).absolute()),
    ], 30)
    try:
        packets = loads_strict_json(raw)["packets"]
        if not isinstance(packets, list):
            raise ValueError("packets must be an array")
        return len(packets)
    except (KeyError, TypeError, ValueError) as exc:
        raise MediaError(redact_secrets(f"Invalid ffprobe subtitle packet data: {exc}")) from None
