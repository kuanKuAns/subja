"""Environment configuration and platform discovery for the adapters."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path, PureWindowsPath
from urllib.parse import urlsplit

import platformdirs

from .core.render import PLATFORM_FONT_FALLBACKS, font_size_factor, select_font

_CJK_FAMILIES = {
    **PLATFORM_FONT_FALLBACKS,
    "win32": (*PLATFORM_FONT_FALLBACKS["win32"], "DengXian"),
}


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


def _default_model_dirs() -> list[Path]:
    directories = [
        Path(platformdirs.user_data_dir("subja", appauthor=False)) / "models",
        Path(platformdirs.user_cache_dir("subja", appauthor=False)) / "models",
    ]
    if sys.platform == "win32":
        directories.extend([
            Path(platformdirs.user_data_dir("subja", "subja")) / "models",
            Path(platformdirs.user_cache_dir("subja", "subja")) / "models",
        ])
    return list(dict.fromkeys(directories))


def _recommended_model_dir_hint() -> str:
    if sys.platform == "win32":
        return "%LOCALAPPDATA%\\subja\\models\\"
    if sys.platform == "darwin":
        return "~/Library/Application Support/subja/models/"
    return "~/.local/share/subja/models/"


def _resolve_weights(override: str | Path | None, variable: str, filename: str) -> Path:
    configured = override or os.environ.get(variable)
    if configured:
        path = Path(configured).expanduser()
        if path.is_file():
            return path.absolute()
        raise ConfigError(redact_secrets(f"Model file not found: {path}. Check {variable}."))
    for directory in _default_model_dirs():
        path = directory / filename
        if path.is_file():
            return path.absolute()
    flag = "--" + variable.removeprefix("SUBJA_").lower().replace("_", "-")
    raise ConfigError(
        f"Model file {filename} not found. Place it in {_recommended_model_dir_hint()} or set {flag} or {variable}."
    )


def resolve_whisper_model(override: str | Path | None = None) -> Path:
    return _resolve_weights(override, "SUBJA_WHISPER_MODEL", "ggml-large-v3-turbo.bin")


def resolve_vad_model(override: str | Path | None = None) -> Path:
    return _resolve_weights(override, "SUBJA_VAD_MODEL", "ggml-silero-v6.2.0.bin")


def _probe_fc_list_fonts(fc_list: str) -> set[str]:
    try:
        result = subprocess.run(
            [fc_list, "--format=%{family}\n"], capture_output=True, check=True,
            encoding="utf-8", errors="replace", timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    return {name for line in result.stdout.splitlines() for part in line.split(",") if (name := part.strip())}


def _match_windows_font_family(text: str) -> set[str]:
    name = text.strip().casefold()
    fonts = set()
    if (
        "noto sans sc" in name or name.startswith("notosanssc")
        or re.search(r"noto sans cjk(?![\s_(\-]*(?:jp|kr|tc|hk)(?![a-z]))", name)
        or re.match(r"notosanscjk(?![\s_-]*(?:jp|kr|tc|hk))", name)
    ):
        fonts.add("Noto Sans CJK SC")
    if (
        re.search(r"source han sans(?![\s_(\-]*(?:jp|kr|tc|hk|tw|hw)(?![a-z]))", name)
        or re.match(r"sourcehansans(?![\s_-]*(?:jp|kr|tc|hk|tw|hw))", name)
    ):
        fonts.add("Source Han Sans SC")
    if "microsoft yahei" in name or "微软雅黑" in name or name.startswith("msyh"):
        fonts.add("Microsoft YaHei")
    if "simhei" in name or "中易黑体" in name or re.search(r"(?<!\w)黑体(?!\w)", name):
        fonts.add("SimHei")
    if "dengxian" in name or "等线" in name or name in {"deng", "dengb", "dengl"}:
        fonts.add("DengXian")
    return fonts


def _iter_windows_registry_fonts() -> list[tuple[str, str]]:
    try:
        import winreg
    except ImportError:
        return []

    entries = []
    key_path = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(hive, key_path) as key:
                for index in range(winreg.QueryInfoKey(key)[1]):
                    name, value, _ = winreg.EnumValue(key, index)
                    if isinstance(value, str):
                        entries.append((name, value))
        except OSError:
            continue
    return entries


def _windows_font_directories() -> list[Path]:
    windows = Path(os.environ.get("WINDIR", r"C:\Windows"))
    localappdata = os.environ.get("LOCALAPPDATA")
    local = Path(localappdata) if localappdata else Path.home() / "AppData" / "Local"
    return list(dict.fromkeys([windows / "Fonts", local / "Microsoft" / "Windows" / "Fonts"]))


def _font_file_stems(directories: Sequence[Path]) -> Iterator[str]:
    for directory in directories:
        try:
            for path in directory.iterdir():
                if path.suffix.lower() in (".otf", ".ttf", ".ttc", ".otc") and path.is_file():
                    yield path.stem
        except OSError:
            continue


def _probe_windows_fonts(
    *, registry_entries: Sequence[tuple[str, str]] | None = None, directories: Sequence[Path] | None = None,
) -> set[str]:
    if registry_entries is None:
        registry_entries = _iter_windows_registry_fonts()
    if directories is None:
        directories = _windows_font_directories()
    fonts = set()
    for name, value in registry_entries:
        fonts.update(_match_windows_font_family(name), _match_windows_font_family(PureWindowsPath(value).stem))
    for stem in _font_file_stems(directories):
        fonts.update(_match_windows_font_family(stem))
    return fonts


def _probe_darwin_font_directories() -> set[str]:
    directories = [Path("/System/Library/Fonts"), Path("/Library/Fonts"), Path.home() / "Library/Fonts"]
    file_families = {
        "notosanscjk": "Noto Sans CJK SC", "sourcehansans": "Source Han Sans SC",
        "pingfang": "PingFang SC", "hiraginosansgb": "Hiragino Sans GB",
    }
    return {
        family for stem in _font_file_stems(directories) for prefix, family in file_families.items()
        if re.sub(r"[^a-z]", "", stem.casefold()).startswith(prefix)
    }


def _installed_cjk_fonts() -> list[str]:
    fc_list = shutil.which("fc-list")
    fonts = _probe_fc_list_fonts(fc_list) if fc_list else set()
    if fonts:
        return sorted(fonts)
    if sys.platform == "win32":
        return sorted(_probe_windows_fonts())
    if sys.platform == "darwin":
        return sorted(_probe_darwin_font_directories())
    return sorted(fonts)


def available_cjk_fonts() -> list[str]:
    """Find installed fonts from the supported CJK fallback families."""
    candidates = _CJK_FAMILIES.get(sys.platform, _CJK_FAMILIES["linux"])
    installed = {name.strip().casefold() for name in _installed_cjk_fonts()}
    return sorted(name for name in candidates if name.casefold() in installed)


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
