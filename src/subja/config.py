"""Environment configuration and platform discovery for the adapters."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path
from urllib.parse import urlsplit

import platformdirs

from .core.render import PLATFORM_FONT_FALLBACKS, font_size_factor, select_font


class ConfigError(ValueError):
    """Missing or invalid external configuration."""


def get_openai_api_key() -> str:
    return (
        os.environ.get("SUBJA_OPENAI_API_KEY", "").strip()
        or os.environ.get("OPENAI_API_KEY", "").strip()
    )


def redact_secrets(text: str, secrets: Iterable[str] = ()) -> str:
    """Remove credentials from output before displaying or persisting it."""
    if isinstance(secrets, str):
        secrets = (secrets,)
    values = {
        *secrets,
        os.environ.get("SUBJA_OPENAI_API_KEY", "").strip(),
        os.environ.get("OPENAI_API_KEY", "").strip(),
    }
    exact = "|".join(re.escape(value) for value in sorted(values - {""}, key=len, reverse=True))
    if exact:
        text = re.sub(exact, "[REDACTED]", text)
    return re.sub(r"(?i:\bBearer)[ \t]+[^\s\"',;<>]+|sk-[A-Za-z0-9_-]+", "[REDACTED]", text)


def resolve_model(model: str | None = None, *, backend: str = "ollama") -> str:
    value = (model or "").strip() or os.environ.get("SUBJA_MODEL", "").strip()
    if not value:
        message = "Specify a translation model with --model or SUBJA_MODEL"
        if backend == "ollama":
            message += (
                " (e.g. --model qwen4:35b-a3b or SUBJA_MODEL=qwen4:35b-a3b)."
                " Run `ollama list` to see locally installed tags"
            )
        raise ConfigError(message + ".")
    return value


def _resolve_url(url: str | None, variable: str, default: str = "") -> str:
    value = (url or "").strip() or os.environ.get(variable, "").strip() or default
    if not value:
        raise ConfigError("Set --openai-base-url or SUBJA_OPENAI_BASE_URL.")
    try:
        parts = urlsplit(value)
        valid = (
            parts.scheme in ("http", "https") and parts.hostname and parts.username is None
            and not parts.query and not parts.fragment and not any(c.isspace() for c in value)
            and redact_secrets(value) == value
        )
        _ = parts.port
    except ValueError:
        valid = False
    if not valid:
        raise ConfigError(f"{variable} requires an HTTP(S) base URL without credentials.")
    return value.rstrip("/")


def resolve_ollama_url(url: str | None = None) -> str:
    return _resolve_url(url, "SUBJA_OLLAMA_URL", "http://127.0.0.1:11434")


def resolve_openai_base_url(url: str | None = None) -> str:
    return _resolve_url(url, "SUBJA_OPENAI_BASE_URL")


def resolve_executable(name: str, override: str | Path | None = None) -> Path:
    target = str(override or name)
    found = shutil.which(os.path.expanduser(target))
    if found:
        return Path(found).absolute()
    raise ConfigError(redact_secrets(f"Executable not found: {target}. Check the path or PATH."))


def resolve_whisper_bin(override: str | Path | None = None) -> Path:
    return resolve_executable("whisper-cli", override or os.environ.get("SUBJA_WHISPER_BIN"))


def _resolve_weights(override: str | Path | None, variable: str, filename: str) -> Path:
    configured = override or os.environ.get(variable)
    if configured:
        path = Path(configured).expanduser()
        if path.is_file():
            return path.absolute()
        raise ConfigError(redact_secrets(f"Model file not found: {path}. Check {variable}."))
    for directory in (platformdirs.user_data_dir("subja"), platformdirs.user_cache_dir("subja")):
        path = Path(directory) / "models" / filename
        if path.is_file():
            return path.absolute()
    flag = "--" + variable.removeprefix("SUBJA_").lower().replace("_", "-")
    raise ConfigError(f"Model file {filename} not found. Set {flag} or {variable}.")


def resolve_whisper_model(override: str | Path | None = None) -> Path:
    return _resolve_weights(override, "SUBJA_WHISPER_MODEL", "ggml-large-v3-turbo.bin")


def resolve_vad_model(override: str | Path | None = None) -> Path:
    return _resolve_weights(override, "SUBJA_VAD_MODEL", "ggml-silero-v6.2.0.bin")


def _installed_cjk_fonts() -> list[str]:
    fonts = set()
    fc_list = shutil.which("fc-list")
    if fc_list:
        try:
            result = subprocess.run(
                [fc_list, "--format=%{family}\n"], capture_output=True, check=True,
                encoding="utf-8", errors="replace", timeout=5,
            )
            fonts.update(name.strip() for line in result.stdout.splitlines() for name in line.split(","))
        except (OSError, subprocess.SubprocessError):
            pass

    if sys.platform == "win32":
        windows = Path(os.environ.get("WINDIR", r"C:\Windows"))
        directories = [windows / "Fonts", Path(platformdirs.user_data_dir()) / "Microsoft/Windows/Fonts"]
    elif sys.platform == "darwin":
        directories = [Path("/System/Library/Fonts"), Path("/Library/Fonts"), Path.home() / "Library/Fonts"]
    else:
        return sorted(fonts)

    file_families = {
        "notosanscjk": "Noto Sans CJK SC", "sourcehansans": "Source Han Sans SC",
        "msyh": "Microsoft YaHei", "simhei": "SimHei", "pingfang": "PingFang SC",
        "hiraginosansgb": "Hiragino Sans GB",
    }
    for directory in directories:
        for path in directory.glob("*"):
            stem = re.sub(r"[^a-z]", "", path.stem.casefold())
            if path.suffix.lower() in (".otf", ".ttf", ".ttc", ".otc"):
                fonts.update(family for prefix, family in file_families.items() if stem.startswith(prefix))
    return sorted(fonts)


def available_cjk_fonts() -> list[str]:
    """Find installed fonts from the supported CJK fallback families."""
    candidates = {name.casefold() for names in PLATFORM_FONT_FALLBACKS.values() for name in names}
    return [name for name in _installed_cjk_fonts() if name.casefold() in candidates]


def detect_cjk_font(
    preferred: str | None = None, *, available_fonts: Sequence[str] | None = None,
) -> tuple[str, float]:
    try:
        if available_fonts is None and not (preferred and preferred.strip()):
            available_fonts = available_cjk_fonts()
        name = select_font(preferred, available_fonts=available_fonts, platform=sys.platform)
        return name, font_size_factor(name)
    except (ValueError, OSError) as exc:
        raise ConfigError(redact_secrets(str(exc))) from None
