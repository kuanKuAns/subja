"""Pure-Python SRT and ASS subtitle renderer, parser, and resolution-scaled style engine.

Zero third-party dependencies and zero I/O.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from subja.core.typeset import DisplayCue

SrtFormat = Literal["zh", "bilingual", "both"]
SrtView = Literal["zh", "bilingual"]
SubtitleStylePreset = Literal["default", "cc_box", "bottom_bar"]

SRT_FORMATS: tuple[SrtFormat, ...] = ("zh", "bilingual", "both")
SUBTITLE_STYLES: tuple[SubtitleStylePreset, ...] = ("default", "cc_box", "bottom_bar")

BASE_WIDTH = 1920
BASE_HEIGHT = 1080
BASE_FONT_SIZE = 82
BASE_BOLD = -1
BASE_OUTLINE = 4.5
BASE_SHADOW = 2.5
BASE_CC_BOX_OUTLINE = 10.0
BASE_ALIGNMENT = 2
BASE_MARGIN_L = 60
BASE_MARGIN_R = 60
BASE_MARGIN_V = 50
BASE_BAR_Y_TOP = 830
DEFAULT_BAR_ALPHA = "&H26&"

MIN_FONT_SIZE = 8
MAX_FONT_SIZE = 320
MIN_WIDTH = 64
MAX_WIDTH = 7680
MIN_HEIGHT = 64
MAX_HEIGHT = 4320
MAX_MARGIN_V = 300

PREFERRED_CJK_FONTS: tuple[str, ...] = ("Noto Sans CJK SC", "Source Han Sans SC")
PLATFORM_FONT_FALLBACKS: dict[str, tuple[str, ...]] = {
    "linux": ("Noto Sans CJK SC", "Source Han Sans SC", "WenQuanYi Micro Hei"),
    "darwin": ("Noto Sans CJK SC", "Source Han Sans SC", "PingFang SC", "Hiragino Sans GB"),
    "win32": ("Noto Sans CJK SC", "Source Han Sans SC", "Microsoft YaHei", "SimHei"),
}
SYSTEM_GOTHIC_FONTS: frozenset[str] = frozenset({
    "microsoft yahei",
    "pingfang sc",
    "hiragino sans gb",
    "simhei",
})
MIN_SYSTEM_GOTHIC_SCALE = 0.78
MAX_SYSTEM_GOTHIC_SCALE = 0.85
DEFAULT_SYSTEM_GOTHIC_SCALE = 0.82

_FONT_NAME_RE = re.compile(r"^[\w -]{1,80}$")
_RESOLUTION_RE = re.compile(r"^\s*(\d{2,4})\s*[xX]\s*(\d{2,4})\s*$")
_ASS_COLOUR_RE = re.compile(r"^&H[0-9A-Fa-f]{8}$")
_ASS_ALPHA_RE = re.compile(r"^&H[0-9A-Fa-f]{2}&$")
_SRT_TIME_RE = re.compile(r"^(\d{2,}):([0-5]\d):([0-5]\d)[,.](\d{3})$")
_SRT_RANGE_RE = re.compile(r"^\s*(\S+)\s*-->\s*(\S+)(?:\s+.*)?$")


class RenderError(ValueError):
    """Raised when subtitle style, resolution, font, or SRT/ASS input is invalid."""


@dataclass(frozen=True, slots=True)
class AssStyle:
    preset: SubtitleStylePreset
    font: str
    width: int
    height: int
    size: int
    bold: int
    outline: float
    shadow: float
    alignment: int
    margin_l: int
    margin_r: int
    margin_v: int
    border_style: int
    outline_colour: str
    back_colour: str
    bottom_bar: bool
    bar_y_top: int
    bar_alpha: str
    resolution_scale: float
    font_scale: float


@dataclass(frozen=True, slots=True)
class RenderedAss:
    content: str
    event_count: int
    style: AssStyle


@dataclass(frozen=True, slots=True)
class ParsedSrtCue:
    index: int
    start_ms: int
    end_ms: int
    text: str


# ---------------------------------------------------------------------------
# Resolution, font fallback, and ASS style scaling
# ---------------------------------------------------------------------------


def parse_resolution(resolution: str) -> tuple[int, int]:
    """Parse ``WxH`` resolution string and validate supported video dimensions."""
    if not isinstance(resolution, str):
        raise RenderError(f"resolution must be a string, got {type(resolution).__name__}")
    match = _RESOLUTION_RE.fullmatch(resolution)
    if not match:
        raise RenderError(f"Invalid resolution format (expected WxH): {resolution!r}")
    width, height = int(match.group(1)), int(match.group(2))
    if not (MIN_WIDTH <= width <= MAX_WIDTH and MIN_HEIGHT <= height <= MAX_HEIGHT):
        raise RenderError(
            f"Resolution out of range ({MIN_WIDTH}..{MAX_WIDTH} x {MIN_HEIGHT}..{MAX_HEIGHT}): "
            f"{width}x{height}"
        )
    return width, height


def _validate_font_name(name: str) -> str:
    if not isinstance(name, str) or not _FONT_NAME_RE.fullmatch(name):
        raise RenderError(f"FONT_INVALID: {name!r}")
    return name


def select_font(
    preferred: str | None = None,
    *,
    available_fonts: Sequence[str] | None = None,
    platform: str = "linux",
) -> str:
    """Select an ASS font name using explicit override or cross-platform CJK fallback chain."""
    if preferred is not None and preferred.strip():
        return _validate_font_name(preferred.strip())

    plat = platform.strip().lower()
    if plat.startswith("win"):
        key = "win32"
    elif plat in ("darwin", "macos", "osx"):
        key = "darwin"
    else:
        key = "linux"
    candidates = PLATFORM_FONT_FALLBACKS[key]

    if available_fonts is None:
        return candidates[0]

    installed = {font.strip().casefold(): font.strip() for font in available_fonts if font.strip()}
    for candidate in candidates:
        matched = installed.get(candidate.casefold())
        if matched is not None:
            return _validate_font_name(candidate)
    # Fall back to the platform's native system CJK font when none of the preferred fonts matched.
    return candidates[2]


def font_size_factor(
    font_name: str,
    *,
    system_gothic_scale: float = DEFAULT_SYSTEM_GOTHIC_SCALE,
) -> float:
    """Return 1.0 for Noto/Source Han CJK fonts and 0.78..0.85 for larger system gothic fonts."""
    if (
        isinstance(system_gothic_scale, bool)
        or not isinstance(system_gothic_scale, (int, float))
        or not math.isfinite(system_gothic_scale)
    ):
        raise RenderError(f"Invalid system_gothic_scale: {system_gothic_scale!r}")
    scale = float(system_gothic_scale)
    if not (MIN_SYSTEM_GOTHIC_SCALE <= scale <= MAX_SYSTEM_GOTHIC_SCALE):
        raise RenderError(
            f"system_gothic_scale must be in [{MIN_SYSTEM_GOTHIC_SCALE}, {MAX_SYSTEM_GOTHIC_SCALE}], "
            f"got {scale}"
        )
    if font_name.strip().casefold() in SYSTEM_GOTHIC_FONTS:
        return scale
    return 1.0


def resolve_ass_style(
    preset: str = "default",
    *,
    width: int = BASE_WIDTH,
    height: int = BASE_HEIGHT,
    margin_v: int | None = None,
    font: str | None = None,
    available_fonts: Sequence[str] | None = None,
    platform: str = "linux",
    system_gothic_scale: float = DEFAULT_SYSTEM_GOTHIC_SCALE,
    bar_y_top: int | None = None,
    bar_alpha: str = DEFAULT_BAR_ALPHA,
) -> AssStyle:
    """Resolve an ASS visual preset with resolution scaling and cross-platform font compensation."""
    if preset not in SUBTITLE_STYLES:
        raise RenderError(f"INVALID_SUBTITLE_STYLE: {preset!r}")
    if (
        isinstance(width, bool)
        or isinstance(height, bool)
        or not isinstance(width, int)
        or not isinstance(height, int)
        or not (MIN_WIDTH <= width <= MAX_WIDTH and MIN_HEIGHT <= height <= MAX_HEIGHT)
    ):
        raise RenderError(f"STYLE_RANGE: invalid dimensions {width}x{height}")
    if margin_v is not None and (
        isinstance(margin_v, bool) or not isinstance(margin_v, int) or not (0 <= margin_v <= MAX_MARGIN_V)
    ):
        raise RenderError(f"INVALID_SUBTITLE_MARGIN_V: {margin_v!r}")
    if not isinstance(bar_alpha, str) or not _ASS_ALPHA_RE.fullmatch(bar_alpha):
        raise RenderError(f"STYLE_INVALID: bar_alpha={bar_alpha!r}")

    res_scale = min(width / BASE_WIDTH, height / BASE_HEIGHT)
    chosen_font = select_font(font, available_fonts=available_fonts, platform=platform)
    f_scale = font_size_factor(chosen_font, system_gothic_scale=system_gothic_scale)

    size = round(BASE_FONT_SIZE * res_scale * f_scale)
    if not (MIN_FONT_SIZE <= size <= MAX_FONT_SIZE):
        raise RenderError(
            f"STYLE_RANGE: computed font size {size} outside [{MIN_FONT_SIZE}, {MAX_FONT_SIZE}]"
        )

    if preset == "cc_box":
        border_style = 3
        outline_base = BASE_CC_BOX_OUTLINE
        shadow_base = 0.0
        outline_colour = "&H26000000"
        back_colour = "&H26000000"
        bottom_bar = False
    elif preset == "bottom_bar":
        border_style = 1
        outline_base = BASE_OUTLINE
        shadow_base = BASE_SHADOW
        outline_colour = "&H00000000"
        back_colour = "&H00000000"
        bottom_bar = True
    else:
        border_style = 1
        outline_base = BASE_OUTLINE
        shadow_base = BASE_SHADOW
        outline_colour = "&H00000000"
        back_colour = "&H00000000"
        bottom_bar = False

    for colour in (outline_colour, back_colour):
        if not _ASS_COLOUR_RE.fullmatch(colour):
            raise RenderError(f"STYLE_INVALID: colour={colour!r}")

    outline = round(outline_base * res_scale, 2)
    shadow = round(shadow_base * res_scale, 2)
    margin_l = round(BASE_MARGIN_L * res_scale)
    margin_r = round(BASE_MARGIN_R * res_scale)
    effective_margin_v = margin_v if margin_v is not None else round(BASE_MARGIN_V * res_scale)

    effective_y_top = (
        bar_y_top if bar_y_top is not None else round(height * BASE_BAR_Y_TOP / BASE_HEIGHT)
    )
    if (
        isinstance(effective_y_top, bool)
        or not isinstance(effective_y_top, int)
        or not (0 <= effective_y_top < height)
    ):
        raise RenderError(f"STYLE_INVALID: bar_y_top={effective_y_top!r} for height={height}")

    return AssStyle(
        preset=preset,
        font=chosen_font,
        width=width,
        height=height,
        size=size,
        bold=BASE_BOLD,
        outline=outline,
        shadow=shadow,
        alignment=BASE_ALIGNMENT,
        margin_l=margin_l,
        margin_r=margin_r,
        margin_v=effective_margin_v,
        border_style=border_style,
        outline_colour=outline_colour,
        back_colour=back_colour,
        bottom_bar=bottom_bar,
        bar_y_top=effective_y_top,
        bar_alpha=bar_alpha,
        resolution_scale=res_scale,
        font_scale=f_scale,
    )


# ---------------------------------------------------------------------------
# Pure-Python SRT generation, parsing, and line-count QC
# ---------------------------------------------------------------------------


def _require_ms(ms: int, name: str = "ms") -> int:
    if isinstance(ms, bool) or not isinstance(ms, int) or ms < 0:
        raise RenderError(f"{name} must be a non-negative int, got {ms!r}")
    return ms


def format_srt_timestamp(ms: int) -> str:
    value = _require_ms(ms, "srt timestamp")
    hours, rem = divmod(value, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def parse_srt_timestamp(raw: str) -> int:
    if not isinstance(raw, str):
        raise RenderError(f"SRT timestamp must be a string, got {type(raw).__name__}")
    match = _SRT_TIME_RE.fullmatch(raw.strip())
    if not match:
        raise RenderError(f"Invalid SRT timestamp: {raw!r}")
    hours, minutes, seconds, millis = (int(group) for group in match.groups())
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + millis


def _sanitize_srt_text(text: str) -> str:
    return text.replace("-->", "→")


def render_srt(
    cues: Sequence[DisplayCue],
    *,
    fmt: SrtView = "zh",
) -> str:
    """Render display cues as pure-Python UTF-8 SRT text (``zh`` or ``bilingual``)."""
    if fmt not in ("zh", "bilingual"):
        raise RenderError(f"Invalid SRT view format: {fmt!r}")
    if not cues:
        return ""

    blocks: list[str] = []
    for index, cue in enumerate(cues, 1):
        start = _require_ms(cue.start_ms, "start_ms")
        end = _require_ms(cue.end_ms, "end_ms")
        if start >= end:
            raise RenderError(f"Cue {cue.id!r} must satisfy start_ms < end_ms ({start} >= {end})")
        zh_text = _sanitize_srt_text(cue.text)
        if fmt == "bilingual" and cue.source_text.strip():
            src_text = _sanitize_srt_text(cue.source_text.strip())
            body = f"{zh_text}\n{src_text}"
        else:
            body = zh_text
        blocks.append(f"{index}\n{format_srt_timestamp(start)} --> {format_srt_timestamp(end)}\n{body}")
    return "\n\n".join(blocks) + "\n"


def render_srt_bundle(
    cues: Sequence[DisplayCue],
    *,
    srt_format: SrtFormat = "both",
) -> dict[str, str]:
    """Render requested SRT views: ``zh``, ``bilingual``, or ``both``."""
    if srt_format not in SRT_FORMATS:
        raise RenderError(f"Invalid srt_format: {srt_format!r}")
    if srt_format == "zh":
        return {"zh": render_srt(cues, fmt="zh")}
    if srt_format == "bilingual":
        return {"bilingual": render_srt(cues, fmt="bilingual")}
    return {
        "zh": render_srt(cues, fmt="zh"),
        "bilingual": render_srt(cues, fmt="bilingual"),
    }


def parse_srt(content: str) -> list[ParsedSrtCue]:
    """Pure-Python SRT parser (supports BOM and CRLF; rejects malformed cues)."""
    if not isinstance(content, str):
        raise RenderError(f"SRT content must be a string, got {type(content).__name__}")
    normalized = content.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return []

    raw_blocks = re.split(r"\n{2,}", normalized)
    cues: list[ParsedSrtCue] = []
    for block_num, block in enumerate(raw_blocks, 1):
        lines = block.split("\n")
        if len(lines) < 3:
            raise RenderError(f"Malformed SRT block {block_num}: expected at least 3 lines")
        index_str = lines[0].strip()
        if not index_str.isdigit() or int(index_str) < 1:
            raise RenderError(f"Malformed SRT cue index in block {block_num}: {index_str!r}")
        cue_index = int(index_str)
        timing_match = _SRT_RANGE_RE.fullmatch(lines[1])
        if not timing_match:
            raise RenderError(f"Malformed SRT timing line in block {block_num}: {lines[1]!r}")
        start_ms = parse_srt_timestamp(timing_match.group(1))
        end_ms = parse_srt_timestamp(timing_match.group(2))
        if start_ms >= end_ms:
            raise RenderError(
                f"Invalid SRT timing range in block {block_num}: {start_ms} >= {end_ms}"
            )
        text = "\n".join(lines[2:])
        cues.append(ParsedSrtCue(index=cue_index, start_ms=start_ms, end_ms=end_ms, text=text))
    return cues


def validate_srt_line_counts(
    srt_text: str,
    *,
    max_lines: int = 2,
) -> list[dict[str, Any]]:
    """Parse SRT with pure Python and flag any cue exceeding ``max_lines`` display lines."""
    if isinstance(max_lines, bool) or not isinstance(max_lines, int) or max_lines < 1:
        raise RenderError(f"max_lines must be a positive int, got {max_lines!r}")
    violations: list[dict[str, Any]] = []
    for cue in parse_srt(srt_text):
        line_count = len(cue.text.splitlines())
        if line_count > max_lines:
            violations.append({
                "index": cue.index,
                "line_count": line_count,
                "code": "SRT_MORE_THAN_TWO_LINES",
            })
    return violations


# ---------------------------------------------------------------------------
# Pure-Python ASS generation
# ---------------------------------------------------------------------------


def format_ass_timestamp(ms: int) -> str:
    value = _require_ms(ms, "ass timestamp")
    hours, rem = divmod(value, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{millis // 10:02d}"


def escape_ass_text(text: str) -> str:
    return (
        text.replace("\\", "＼")
        .replace("{", "｛")
        .replace("}", "｝")
        .replace("\n", r"\N")
    )


def render_ass(cues: Sequence[DisplayCue], style: AssStyle) -> RenderedAss:
    """Render display cues as ASS v4.00+ text and report exact Dialogue event count."""
    header_lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {style.width}",
        f"PlayResY: {style.height}",
        "WrapStyle: 0",
        "[V4+ Styles]",
        (
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
            "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, "
            "Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, "
            "MarginV, Encoding"
        ),
        (
            f"Style: Default,{style.font},{style.size},&H00FFFFFF,&H000000FF,"
            f"{style.outline_colour},{style.back_colour},{style.bold},0,0,0,100,100,0,0,"
            f"{style.border_style},{style.outline:g},{style.shadow:g},{style.alignment},"
            f"{style.margin_l},{style.margin_r},{style.margin_v},1"
        ),
    ]
    drawing = ""
    if style.bottom_bar:
        header_lines.append(
            f"Style: Bar,{style.font},{style.size},&H00FFFFFF,&H000000FF,"
            f"&H00000000,&H00000000,{style.bold},0,0,0,100,100,0,0,1,0,0,7,0,0,0,1"
        )
        drawing = (
            rf"{{\an7\pos(0,0)\p1\bord0\shad0\1c&H000000&\1a{style.bar_alpha}}}"
            f"m 0 {style.bar_y_top} l {style.width} {style.bar_y_top} "
            f"{style.width} {style.height} 0 {style.height}"
        )
    header_lines.extend([
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ])

    events: list[str] = []
    text_layer = 1 if style.bottom_bar else 0
    for cue in cues:
        start_ms = _require_ms(cue.start_ms, "start_ms")
        end_ms = _require_ms(cue.end_ms, "end_ms")
        if start_ms >= end_ms:
            raise RenderError(
                f"Cue {cue.id!r} must satisfy start_ms < end_ms ({start_ms} >= {end_ms})"
            )
        start = format_ass_timestamp(start_ms)
        end = format_ass_timestamp(end_ms)
        if style.bottom_bar:
            events.append(f"Dialogue: 0,{start},{end},Bar,,0,0,0,,{drawing}")
        events.append(
            f"Dialogue: {text_layer},{start},{end},Default,,0,0,0,,{escape_ass_text(cue.text)}"
        )

    content = "\n".join(header_lines + events) + "\n"
    return RenderedAss(content=content, event_count=len(events), style=style)


__all__ = [
    "AssStyle",
    "BASE_BAR_Y_TOP",
    "BASE_FONT_SIZE",
    "BASE_HEIGHT",
    "BASE_WIDTH",
    "DEFAULT_BAR_ALPHA",
    "DEFAULT_SYSTEM_GOTHIC_SCALE",
    "MAX_FONT_SIZE",
    "MAX_SYSTEM_GOTHIC_SCALE",
    "MIN_FONT_SIZE",
    "MIN_SYSTEM_GOTHIC_SCALE",
    "PLATFORM_FONT_FALLBACKS",
    "PREFERRED_CJK_FONTS",
    "ParsedSrtCue",
    "RenderError",
    "RenderedAss",
    "SRT_FORMATS",
    "SUBTITLE_STYLES",
    "SYSTEM_GOTHIC_FONTS",
    "escape_ass_text",
    "font_size_factor",
    "format_ass_timestamp",
    "format_srt_timestamp",
    "parse_resolution",
    "parse_srt",
    "parse_srt_timestamp",
    "render_ass",
    "render_srt",
    "render_srt_bundle",
    "resolve_ass_style",
    "select_font",
    "validate_srt_line_counts",
]
