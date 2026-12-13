"""Strict dataclass schemas and validated JSON serialization for subja."""

from __future__ import annotations

import copy
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, NoReturn, TypeVar

MAX_JSON_BYTES = 32 * 1024 * 1024  # 32 MiB

ASR_SCHEMA_VERSION = "subja.asr.v1"
SOURCE_UNITS_SCHEMA_VERSION = "subja.source_units.v1"
TRANSLATION_BATCH_SCHEMA_VERSION = "subja.translation_batch.v1"
TRANSLATED_UNITS_SCHEMA_VERSION = "subja.translated_units.v1"

LanguageCode = Literal["ja", "en"]
SegmentMode = Literal["tight", "sentence"]
AsrSourceKind = Literal["whisper", "srt_import"]
AsrSpanSourceKind = Literal["token_unit", "segment_fallback", "srt_cue"]
TimingQualityMode = Literal["token_vad_restored", "token_raw", "segment_only", "imported_srt"]

_T = TypeVar("_T")


class SchemaError(ValueError):
    """Raised when schema invariants or strict JSON constraints are violated."""


# ---------------------------------------------------------------------------
# Strict JSON Read / Write Utilities
# ---------------------------------------------------------------------------


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise SchemaError(f"Duplicate JSON key detected: {key!r}")
        result[key] = value
    return result


def _reject_non_finite_constant(token: str) -> NoReturn:
    raise SchemaError(f"Non-finite JSON constant is not allowed: {token!r}")


def loads_strict_json(
    raw: str | bytes, *, max_bytes: int = MAX_JSON_BYTES,
    utf8_errors: Literal["strict", "replace"] = "strict",
) -> Any:
    """Parse JSON strictly, rejecting >32 MiB payloads, duplicate keys, and NaN/Infinity."""
    if max_bytes <= 0:
        raise SchemaError("max_bytes must be positive")
    if isinstance(raw, bytes):
        if len(raw) > max_bytes:
            raise SchemaError(
                f"JSON payload exceeds max size ({len(raw)} > {max_bytes} bytes)"
            )
        try:
            text = raw.decode("utf-8", errors=utf8_errors)
        except UnicodeDecodeError as exc:
            raise SchemaError(f"Invalid UTF-8 in JSON payload: {exc}") from exc
    elif isinstance(raw, str):
        raw_bytes = raw.encode("utf-8")
        if len(raw_bytes) > max_bytes:
            raise SchemaError(
                f"JSON payload exceeds max size ({len(raw_bytes)} > {max_bytes} bytes)"
            )
        text = raw
    else:
        raise SchemaError(f"Expected str or bytes for JSON input, got {type(raw).__name__}")

    try:
        return json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_non_finite_constant,
        )
    except SchemaError:
        raise
    except json.JSONDecodeError as exc:
        raise SchemaError(f"Invalid JSON: {exc}") from exc


def dumps_strict_json(
    data: Any,
    *,
    indent: int | None = 2,
    sort_keys: bool = False,
    separators: tuple[str, str] | None = None,
    max_bytes: int | None = MAX_JSON_BYTES,
) -> str:
    """Serialize data to strict UTF-8 JSON with allow_nan=False and ensure_ascii=False."""
    try:
        out = json.dumps(
            data,
            ensure_ascii=False,
            allow_nan=False,
            indent=indent,
            sort_keys=sort_keys,
            separators=separators,
        )
    except (ValueError, TypeError) as exc:
        raise SchemaError(f"Failed to serialize strict JSON: {exc}") from exc

    if max_bytes is not None:
        byte_len = len(out.encode("utf-8"))
        if byte_len > max_bytes:
            raise SchemaError(
                f"Serialized JSON exceeds max size ({byte_len} > {max_bytes} bytes)"
            )
    return out


def read_json_file(
    path: Path | str, *, max_bytes: int = MAX_JSON_BYTES,
    utf8_errors: Literal["strict", "replace"] = "strict",
) -> Any:
    """Read strict JSON with a byte limit and optional UTF-8 replacement for external files."""
    file_path = Path(path)
    if max_bytes <= 0:
        raise SchemaError("max_bytes must be positive")
    try:
        size = file_path.stat().st_size
    except OSError as exc:
        raise SchemaError(f"Unable to stat JSON file {file_path}: {exc}") from exc
    if size > max_bytes:
        raise SchemaError(
            f"JSON file {file_path} exceeds max size ({size} > {max_bytes} bytes)"
        )
    try:
        raw = file_path.read_bytes()
    except OSError as exc:
        raise SchemaError(f"Unable to read JSON file {file_path}: {exc}") from exc
    return loads_strict_json(raw, max_bytes=max_bytes, utf8_errors=utf8_errors)


def write_json_file(
    path: Path | str,
    data: Any,
    *,
    indent: int | None = 2,
    sort_keys: bool = False,
) -> None:
    """Serialize data strictly and write UTF-8 text to disk."""
    file_path = Path(path)
    text = dumps_strict_json(data, indent=indent, sort_keys=sort_keys) + "\n"
    file_path.write_text(text, encoding="utf-8")


# ---------------------------------------------------------------------------
# Strict Field & Invariant Validators
# ---------------------------------------------------------------------------


def _require_int(
    value: Any,
    name: str,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SchemaError(f"{name} must be an int, got {type(value).__name__}")
    if min_value is not None and value < min_value:
        raise SchemaError(f"{name} must be >= {min_value}, got {value}")
    if max_value is not None and value > max_value:
        raise SchemaError(f"{name} must be <= {max_value}, got {value}")
    return value


def _require_optional_int(
    value: Any,
    name: str,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int | None:
    if value is None:
        return None
    return _require_int(value, name, min_value=min_value, max_value=max_value)


def _require_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise SchemaError(f"{name} must be a bool, got {type(value).__name__}")
    return value


def _require_float(
    value: Any,
    name: str,
    *,
    gt: float | None = None,
    lt: float | None = None,
    ge: float | None = None,
    le: float | None = None,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SchemaError(f"{name} must be a finite number, got {type(value).__name__}")
    num = float(value)
    if not math.isfinite(num):
        raise SchemaError(f"{name} must be finite, got {value!r}")
    if gt is not None and not (num > gt):
        raise SchemaError(f"{name} must be > {gt}, got {num}")
    if lt is not None and not (num < lt):
        raise SchemaError(f"{name} must be < {lt}, got {num}")
    if ge is not None and not (num >= ge):
        raise SchemaError(f"{name} must be >= {ge}, got {num}")
    if le is not None and not (num <= le):
        raise SchemaError(f"{name} must be <= {le}, got {num}")
    return num


def _require_str(value: Any, name: str, *, non_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise SchemaError(f"{name} must be a str, got {type(value).__name__}")
    if non_empty and not value:
        raise SchemaError(f"{name} must not be empty")
    return value


def _require_literal(value: Any, name: str, allowed: tuple[_T, ...]) -> _T:
    if value not in allowed:
        raise SchemaError(f"{name} must be one of {allowed!r}, got {value!r}")
    return value


def _require_mapping(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise SchemaError(f"{name} must be a mapping, got {type(value).__name__}")
    return value


def _reject_unknown_keys(
    mapping: Mapping[str, Any],
    allowed_keys: set[str] | frozenset[str],
    name: str,
) -> None:
    unknown = set(mapping.keys()) - set(allowed_keys)
    if unknown:
        raise SchemaError(f"{name} contains unknown fields: {sorted(unknown)}")


def _require_missing_or_present(
    mapping: Mapping[str, Any],
    required_keys: tuple[str, ...],
    name: str,
) -> None:
    missing = [key for key in required_keys if key not in mapping]
    if missing:
        raise SchemaError(f"{name} missing required fields: {missing}")


def _require_sequence(value: Any, name: str) -> Sequence[Any]:
    if isinstance(value, (str, bytes, bytearray, Mapping)) or not isinstance(value, Sequence):
        raise SchemaError(f"{name} must be a list/tuple, got {type(value).__name__}")
    return value


def _validate_strict_json_value(value: Any, name: str) -> Any:
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise SchemaError(f"{name} contains non-finite float: {value!r}")
        return value
    if isinstance(value, (list, tuple)):
        return [_validate_strict_json_value(item, f"{name}[{i}]") for i, item in enumerate(value)]
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise SchemaError(f"{name} object keys must be str, got {type(k).__name__}")
            out[k] = _validate_strict_json_value(v, f"{name}.{k}")
        return out
    raise SchemaError(f"{name} contains non-JSON-serializable value of type {type(value).__name__}")


def unicode_codepoint_len(text: str) -> int:
    """Return length in Unicode code points (Python str length)."""
    return len(_require_str(text, "text"))


def validate_timestamp_range(
    start_ms: int,
    end_ms: int,
    *,
    allow_equal: bool = False,
    context: str = "",
) -> None:
    """Validate non-negative integer millisecond interval."""
    prefix = f"{context}: " if context else ""
    s = _require_int(start_ms, f"{prefix}start_ms", min_value=0)
    e = _require_int(end_ms, f"{prefix}end_ms", min_value=0)
    if allow_equal:
        if s > e:
            raise SchemaError(f"{prefix}must satisfy start_ms <= end_ms, got {s} > {e}")
    elif s >= e:
        raise SchemaError(f"{prefix}must satisfy start_ms < end_ms, got {s} >= {e}")


def validate_monotonic_non_overlapping(
    items: Sequence[Any],
    *,
    start_attr: str = "start_ms",
    end_attr: str = "end_ms",
    context: str = "",
) -> None:
    """Ensure adjacent elements satisfy prev.end_ms <= curr.start_ms."""
    prefix = f"{context}: " if context else ""
    prev_end: int | None = None
    for idx, item in enumerate(items):
        curr_start = getattr(item, start_attr)
        curr_end = getattr(item, end_attr)
        if prev_end is not None and curr_start < prev_end:
            raise SchemaError(
                f"{prefix}overlapping or non-monotonic timestamps at item {idx}: "
                f"prev.{end_attr}={prev_end} > curr.{start_attr}={curr_start}"
            )
        prev_end = curr_end


def validate_translated_alignment(
    sources: Sequence[SourceUnit],
    translations: Sequence[TranslatedUnit],
) -> None:
    """Verify exact 1-to-1 alignment between SourceUnit and TranslatedUnit sequences."""
    if len(sources) != len(translations):
        raise SchemaError(
            f"Source/translation length mismatch: {len(sources)} != {len(translations)}"
        )
    for pos, (src, dst) in enumerate(zip(sources, translations)):
        if src.id != dst.id:
            raise SchemaError(
                f"Unit id mismatch at position {pos}: {src.id!r} != {dst.id!r}"
            )
        if src.index != dst.index:
            raise SchemaError(
                f"Unit index mismatch at position {pos}: {src.index} != {dst.index}"
            )
        if src.start_ms != dst.start_ms or src.end_ms != dst.end_ms:
            raise SchemaError(
                f"Timestamp mismatch for unit {src.id!r}: "
                f"({src.start_ms}, {src.end_ms}) != ({dst.start_ms}, {dst.end_ms})"
            )


def _validate_anchors_in_range(
    anchors: Sequence[PauseAnchor],
    start_ms: int,
    end_ms: int,
    *,
    context: str,
) -> None:
    prev_t: int | None = None
    prev_ratio: float | None = None
    for idx, anchor in enumerate(anchors):
        if not isinstance(anchor, PauseAnchor):
            raise SchemaError(
                f"{context}.anchors[{idx}] must be PauseAnchor, got {type(anchor).__name__}"
            )
        if not (start_ms <= anchor.t_ms <= end_ms):
            raise SchemaError(
                f"{context}.anchors[{idx}].t_ms={anchor.t_ms} outside [{start_ms}, {end_ms}]"
            )
        if prev_t is not None and anchor.t_ms < prev_t:
            raise SchemaError(
                f"{context}.anchors[{idx}].t_ms={anchor.t_ms} < previous {prev_t}"
            )
        if prev_ratio is not None and anchor.char_ratio < prev_ratio:
            raise SchemaError(
                f"{context}.anchors[{idx}].char_ratio={anchor.char_ratio} < previous {prev_ratio}"
            )
        prev_t = anchor.t_ms
        prev_ratio = anchor.char_ratio


# ---------------------------------------------------------------------------
# L1 Contract: AsrDocument & Nested Structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VadSpan:
    vad_start_ms: int
    vad_end_ms: int
    orig_start_ms: int
    orig_end_ms: int

    def __post_init__(self) -> None:
        _require_int(self.vad_start_ms, "VadSpan.vad_start_ms", min_value=0)
        _require_int(self.vad_end_ms, "VadSpan.vad_end_ms", min_value=0)
        if self.vad_start_ms >= self.vad_end_ms:
            raise SchemaError(
                f"VadSpan must satisfy vad_start_ms < vad_end_ms, "
                f"got {self.vad_start_ms} >= {self.vad_end_ms}"
            )
        _require_int(self.orig_start_ms, "VadSpan.orig_start_ms", min_value=0)
        _require_int(self.orig_end_ms, "VadSpan.orig_end_ms", min_value=0)
        if self.orig_start_ms >= self.orig_end_ms:
            raise SchemaError(
                f"VadSpan must satisfy orig_start_ms < orig_end_ms, "
                f"got {self.orig_start_ms} >= {self.orig_end_ms}"
            )

    def to_dict(self) -> dict[str, int]:
        return {
            "vad_start_ms": self.vad_start_ms,
            "vad_end_ms": self.vad_end_ms,
            "orig_start_ms": self.orig_start_ms,
            "orig_end_ms": self.orig_end_ms,
        }

    @classmethod
    def from_dict(cls, data: Any) -> VadSpan:
        m = _require_mapping(data, "VadSpan")
        _reject_unknown_keys(
            m, {"vad_start_ms", "vad_end_ms", "orig_start_ms", "orig_end_ms"}, "VadSpan"
        )
        _require_missing_or_present(
            m, ("vad_start_ms", "vad_end_ms", "orig_start_ms", "orig_end_ms"), "VadSpan"
        )
        return cls(
            vad_start_ms=_require_int(m["vad_start_ms"], "VadSpan.vad_start_ms", min_value=0),
            vad_end_ms=_require_int(m["vad_end_ms"], "VadSpan.vad_end_ms", min_value=0),
            orig_start_ms=_require_int(m["orig_start_ms"], "VadSpan.orig_start_ms", min_value=0),
            orig_end_ms=_require_int(m["orig_end_ms"], "VadSpan.orig_end_ms", min_value=0),
        )


@dataclass(frozen=True, slots=True)
class AsrToken:
    text: str
    start_ms: int
    end_ms: int
    token_id: int | None = None

    def __post_init__(self) -> None:
        _require_str(self.text, "AsrToken.text")
        validate_timestamp_range(
            self.start_ms, self.end_ms, allow_equal=True, context="AsrToken"
        )
        _require_optional_int(self.token_id, "AsrToken.token_id", min_value=0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "token_id": self.token_id,
        }

    @classmethod
    def from_dict(cls, data: Any) -> AsrToken:
        m = _require_mapping(data, "AsrToken")
        _reject_unknown_keys(m, {"text", "start_ms", "end_ms", "token_id"}, "AsrToken")
        _require_missing_or_present(m, ("text", "start_ms", "end_ms"), "AsrToken")
        return cls(
            text=_require_str(m["text"], "AsrToken.text"),
            start_ms=_require_int(m["start_ms"], "AsrToken.start_ms", min_value=0),
            end_ms=_require_int(m["end_ms"], "AsrToken.end_ms", min_value=0),
            token_id=_require_optional_int(
                m.get("token_id"), "AsrToken.token_id", min_value=0
            ),
        )


@dataclass(frozen=True, slots=True)
class AsrSegment:
    index: int
    start_ms: int
    end_ms: int
    text: str
    tokens: tuple[AsrToken, ...] = ()

    def __post_init__(self) -> None:
        _require_int(self.index, "AsrSegment.index", min_value=0)
        validate_timestamp_range(
            self.start_ms, self.end_ms, allow_equal=False, context=f"AsrSegment[{self.index}]"
        )
        _require_str(self.text, f"AsrSegment[{self.index}].text")
        if not isinstance(self.tokens, tuple):
            object.__setattr__(self, "tokens", tuple(self.tokens))
        for i, tok in enumerate(self.tokens):
            if not isinstance(tok, AsrToken):
                raise SchemaError(
                    f"AsrSegment[{self.index}].tokens[{i}] must be AsrToken, got {type(tok).__name__}"
                )

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "text": self.text,
            "tokens": [t.to_dict() for t in self.tokens],
        }

    @classmethod
    def from_dict(cls, data: Any) -> AsrSegment:
        m = _require_mapping(data, "AsrSegment")
        _reject_unknown_keys(
            m, {"index", "start_ms", "end_ms", "text", "tokens"}, "AsrSegment"
        )
        _require_missing_or_present(m, ("index", "start_ms", "end_ms", "text"), "AsrSegment")
        raw_tokens = _require_sequence(m.get("tokens", ()), "AsrSegment.tokens")
        return cls(
            index=_require_int(m["index"], "AsrSegment.index", min_value=0),
            start_ms=_require_int(m["start_ms"], "AsrSegment.start_ms", min_value=0),
            end_ms=_require_int(m["end_ms"], "AsrSegment.end_ms", min_value=0),
            text=_require_str(m["text"], "AsrSegment.text"),
            tokens=tuple(AsrToken.from_dict(t) for t in raw_tokens),
        )


@dataclass(frozen=True, slots=True)
class AsrSpan:
    """Minimal speech unit / span after VAD restoration and leading-stretch clamping."""

    index: int
    start_ms: int
    end_ms: int
    text: str
    segment_index: int
    source_kind: AsrSpanSourceKind

    def __post_init__(self) -> None:
        _require_int(self.index, "AsrSpan.index", min_value=0)
        validate_timestamp_range(
            self.start_ms, self.end_ms, allow_equal=False, context=f"AsrSpan[{self.index}]"
        )
        _require_str(self.text, f"AsrSpan[{self.index}].text")
        _require_int(self.segment_index, f"AsrSpan[{self.index}].segment_index", min_value=0)
        _require_literal(
            self.source_kind,
            f"AsrSpan[{self.index}].source_kind",
            ("token_unit", "segment_fallback", "srt_cue"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "text": self.text,
            "segment_index": self.segment_index,
            "source_kind": self.source_kind,
        }

    @classmethod
    def from_dict(cls, data: Any) -> AsrSpan:
        m = _require_mapping(data, "AsrSpan")
        _reject_unknown_keys(
            m,
            {"index", "start_ms", "end_ms", "text", "segment_index", "source_kind"},
            "AsrSpan",
        )
        _require_missing_or_present(
            m,
            ("index", "start_ms", "end_ms", "text", "segment_index", "source_kind"),
            "AsrSpan",
        )
        return cls(
            index=_require_int(m["index"], "AsrSpan.index", min_value=0),
            start_ms=_require_int(m["start_ms"], "AsrSpan.start_ms", min_value=0),
            end_ms=_require_int(m["end_ms"], "AsrSpan.end_ms", min_value=0),
            text=_require_str(m["text"], "AsrSpan.text"),
            segment_index=_require_int(m["segment_index"], "AsrSpan.segment_index", min_value=0),
            source_kind=_require_literal(
                m["source_kind"],
                "AsrSpan.source_kind",
                ("token_unit", "segment_fallback", "srt_cue"),
            ),
        )


@dataclass(frozen=True, slots=True)
class TimingQuality:
    mode: TimingQualityMode
    has_tokens: bool
    vad_applied: bool
    vad_segments_count: int
    stretched_clamped_count: int

    def __post_init__(self) -> None:
        _require_literal(
            self.mode,
            "TimingQuality.mode",
            ("token_vad_restored", "token_raw", "segment_only", "imported_srt"),
        )
        _require_bool(self.has_tokens, "TimingQuality.has_tokens")
        _require_bool(self.vad_applied, "TimingQuality.vad_applied")
        _require_int(self.vad_segments_count, "TimingQuality.vad_segments_count", min_value=0)
        _require_int(
            self.stretched_clamped_count, "TimingQuality.stretched_clamped_count", min_value=0
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "has_tokens": self.has_tokens,
            "vad_applied": self.vad_applied,
            "vad_segments_count": self.vad_segments_count,
            "stretched_clamped_count": self.stretched_clamped_count,
        }

    @classmethod
    def from_dict(cls, data: Any) -> TimingQuality:
        m = _require_mapping(data, "TimingQuality")
        _reject_unknown_keys(
            m,
            {
                "mode",
                "has_tokens",
                "vad_applied",
                "vad_segments_count",
                "stretched_clamped_count",
            },
            "TimingQuality",
        )
        _require_missing_or_present(
            m,
            (
                "mode",
                "has_tokens",
                "vad_applied",
                "vad_segments_count",
                "stretched_clamped_count",
            ),
            "TimingQuality",
        )
        return cls(
            mode=_require_literal(
                m["mode"],
                "TimingQuality.mode",
                ("token_vad_restored", "token_raw", "segment_only", "imported_srt"),
            ),
            has_tokens=_require_bool(m["has_tokens"], "TimingQuality.has_tokens"),
            vad_applied=_require_bool(m["vad_applied"], "TimingQuality.vad_applied"),
            vad_segments_count=_require_int(
                m["vad_segments_count"], "TimingQuality.vad_segments_count", min_value=0
            ),
            stretched_clamped_count=_require_int(
                m["stretched_clamped_count"], "TimingQuality.stretched_clamped_count", min_value=0
            ),
        )


@dataclass(frozen=True, slots=True)
class AsrDocument:
    schema_version: str
    language: LanguageCode
    source_kind: AsrSourceKind
    duration_ms: int
    timing_quality: TimingQuality
    segments: tuple[AsrSegment, ...]
    spans: tuple[AsrSpan, ...]
    vad_map: tuple[VadSpan, ...] = ()
    provenance: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.schema_version != ASR_SCHEMA_VERSION:
            raise SchemaError(
                f"AsrDocument.schema_version must be {ASR_SCHEMA_VERSION!r}, "
                f"got {self.schema_version!r}"
            )
        _require_literal(self.language, "AsrDocument.language", ("ja", "en"))
        _require_literal(self.source_kind, "AsrDocument.source_kind", ("whisper", "srt_import"))
        _require_int(self.duration_ms, "AsrDocument.duration_ms", min_value=0)
        if not isinstance(self.timing_quality, TimingQuality):
            raise SchemaError(
                f"AsrDocument.timing_quality must be TimingQuality, "
                f"got {type(self.timing_quality).__name__}"
            )

        if not isinstance(self.segments, tuple):
            object.__setattr__(self, "segments", tuple(self.segments))
        if not isinstance(self.spans, tuple):
            object.__setattr__(self, "spans", tuple(self.spans))
        if not isinstance(self.vad_map, tuple):
            object.__setattr__(self, "vad_map", tuple(self.vad_map))

        for i, seg in enumerate(self.segments):
            if not isinstance(seg, AsrSegment):
                raise SchemaError(
                    f"AsrDocument.segments[{i}] must be AsrSegment, got {type(seg).__name__}"
                )
            if seg.index != i:
                raise SchemaError(
                    f"AsrDocument.segments[{i}].index must be contiguous 0-based ({i}), got {seg.index}"
                )
        validate_monotonic_non_overlapping(self.segments, context="AsrDocument.segments")

        for i, span in enumerate(self.spans):
            if not isinstance(span, AsrSpan):
                raise SchemaError(
                    f"AsrDocument.spans[{i}] must be AsrSpan, got {type(span).__name__}"
                )
            if span.index != i:
                raise SchemaError(
                    f"AsrDocument.spans[{i}].index must be contiguous 0-based ({i}), got {span.index}"
                )
            if self.segments and span.segment_index >= len(self.segments):
                raise SchemaError(
                    f"AsrDocument.spans[{i}].segment_index={span.segment_index} "
                    f"exceeds segments length {len(self.segments)}"
                )
        validate_monotonic_non_overlapping(self.spans, context="AsrDocument.spans")

        for i, vspan in enumerate(self.vad_map):
            if not isinstance(vspan, VadSpan):
                raise SchemaError(
                    f"AsrDocument.vad_map[{i}] must be VadSpan, got {type(vspan).__name__}"
                )
        validate_monotonic_non_overlapping(
            self.vad_map,
            start_attr="vad_start_ms",
            end_attr="vad_end_ms",
            context="AsrDocument.vad_map(vad)",
        )
        validate_monotonic_non_overlapping(
            self.vad_map,
            start_attr="orig_start_ms",
            end_attr="orig_end_ms",
            context="AsrDocument.vad_map(orig)",
        )

        prov = _require_mapping(self.provenance, "AsrDocument.provenance")
        validated_prov = _validate_strict_json_value(prov, "AsrDocument.provenance")
        object.__setattr__(self, "provenance", copy.deepcopy(validated_prov))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "language": self.language,
            "source_kind": self.source_kind,
            "duration_ms": self.duration_ms,
            "timing_quality": self.timing_quality.to_dict(),
            "segments": [s.to_dict() for s in self.segments],
            "spans": [s.to_dict() for s in self.spans],
            "vad_map": [v.to_dict() for v in self.vad_map],
            "provenance": copy.deepcopy(self.provenance),
        }

    @classmethod
    def from_dict(cls, data: Any) -> AsrDocument:
        m = _require_mapping(data, "AsrDocument")
        _reject_unknown_keys(
            m,
            {
                "schema_version",
                "language",
                "source_kind",
                "duration_ms",
                "timing_quality",
                "segments",
                "spans",
                "vad_map",
                "provenance",
            },
            "AsrDocument",
        )
        _require_missing_or_present(
            m,
            (
                "schema_version",
                "language",
                "source_kind",
                "duration_ms",
                "timing_quality",
                "segments",
                "spans",
            ),
            "AsrDocument",
        )
        raw_segments = _require_sequence(m["segments"], "AsrDocument.segments")
        raw_spans = _require_sequence(m["spans"], "AsrDocument.spans")
        raw_vad = _require_sequence(m.get("vad_map", ()), "AsrDocument.vad_map")
        raw_prov = m.get("provenance", {})
        return cls(
            schema_version=_require_str(m["schema_version"], "AsrDocument.schema_version"),
            language=_require_literal(m["language"], "AsrDocument.language", ("ja", "en")),
            source_kind=_require_literal(
                m["source_kind"], "AsrDocument.source_kind", ("whisper", "srt_import")
            ),
            duration_ms=_require_int(m["duration_ms"], "AsrDocument.duration_ms", min_value=0),
            timing_quality=TimingQuality.from_dict(m["timing_quality"]),
            segments=tuple(AsrSegment.from_dict(s) for s in raw_segments),
            spans=tuple(AsrSpan.from_dict(s) for s in raw_spans),
            vad_map=tuple(VadSpan.from_dict(v) for v in raw_vad),
            provenance=dict(_require_mapping(raw_prov, "AsrDocument.provenance")),
        )


# ---------------------------------------------------------------------------
# L2 Contract: PauseAnchor, SourceUnit, SourceUnitsDocument
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PauseAnchor:
    t_ms: int
    char_ratio: float
    gap_ms: int

    def __post_init__(self) -> None:
        _require_int(self.t_ms, "PauseAnchor.t_ms", min_value=0)
        ratio = _require_float(self.char_ratio, "PauseAnchor.char_ratio", gt=0.0, lt=1.0)
        object.__setattr__(self, "char_ratio", ratio)
        _require_int(self.gap_ms, "PauseAnchor.gap_ms", min_value=0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "t_ms": self.t_ms,
            "char_ratio": self.char_ratio,
            "gap_ms": self.gap_ms,
        }

    @classmethod
    def from_dict(cls, data: Any) -> PauseAnchor:
        m = _require_mapping(data, "PauseAnchor")
        _reject_unknown_keys(m, {"t_ms", "char_ratio", "gap_ms"}, "PauseAnchor")
        _require_missing_or_present(m, ("t_ms", "char_ratio", "gap_ms"), "PauseAnchor")
        return cls(
            t_ms=_require_int(m["t_ms"], "PauseAnchor.t_ms", min_value=0),
            char_ratio=_require_float(m["char_ratio"], "PauseAnchor.char_ratio", gt=0.0, lt=1.0),
            gap_ms=_require_int(m["gap_ms"], "PauseAnchor.gap_ms", min_value=0),
        )


@dataclass(frozen=True, slots=True)
class SourceUnit:
    id: str
    index: int
    start_ms: int
    end_ms: int
    text: str
    language: LanguageCode
    mode: SegmentMode
    anchors: tuple[PauseAnchor, ...] = ()
    source_segment_indices: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        _require_str(self.id, "SourceUnit.id", non_empty=True)
        _require_int(self.index, "SourceUnit.index", min_value=0)
        validate_timestamp_range(
            self.start_ms,
            self.end_ms,
            allow_equal=False,
            context=f"SourceUnit[{self.id}]",
        )
        _require_str(self.text, f"SourceUnit[{self.id}].text")
        _require_literal(self.language, f"SourceUnit[{self.id}].language", ("ja", "en"))
        _require_literal(self.mode, f"SourceUnit[{self.id}].mode", ("tight", "sentence"))
        if not isinstance(self.anchors, tuple):
            object.__setattr__(self, "anchors", tuple(self.anchors))
        if not isinstance(self.source_segment_indices, tuple):
            object.__setattr__(self, "source_segment_indices", tuple(self.source_segment_indices))
        _validate_anchors_in_range(
            self.anchors,
            self.start_ms,
            self.end_ms,
            context=f"SourceUnit[{self.id}]",
        )
        for i, seg_idx in enumerate(self.source_segment_indices):
            _require_int(
                seg_idx,
                f"SourceUnit[{self.id}].source_segment_indices[{i}]",
                min_value=0,
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "index": self.index,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "text": self.text,
            "language": self.language,
            "mode": self.mode,
            "anchors": [a.to_dict() for a in self.anchors],
            "source_segment_indices": list(self.source_segment_indices),
        }

    @classmethod
    def from_dict(cls, data: Any) -> SourceUnit:
        m = _require_mapping(data, "SourceUnit")
        _reject_unknown_keys(
            m,
            {
                "id",
                "index",
                "start_ms",
                "end_ms",
                "text",
                "language",
                "mode",
                "anchors",
                "source_segment_indices",
            },
            "SourceUnit",
        )
        _require_missing_or_present(
            m, ("id", "index", "start_ms", "end_ms", "text", "language", "mode"), "SourceUnit"
        )
        raw_anchors = _require_sequence(m.get("anchors", ()), "SourceUnit.anchors")
        raw_seg_indices = _require_sequence(
            m.get("source_segment_indices", ()), "SourceUnit.source_segment_indices"
        )
        return cls(
            id=_require_str(m["id"], "SourceUnit.id", non_empty=True),
            index=_require_int(m["index"], "SourceUnit.index", min_value=0),
            start_ms=_require_int(m["start_ms"], "SourceUnit.start_ms", min_value=0),
            end_ms=_require_int(m["end_ms"], "SourceUnit.end_ms", min_value=0),
            text=_require_str(m["text"], "SourceUnit.text"),
            language=_require_literal(m["language"], "SourceUnit.language", ("ja", "en")),
            mode=_require_literal(m["mode"], "SourceUnit.mode", ("tight", "sentence")),
            anchors=tuple(PauseAnchor.from_dict(a) for a in raw_anchors),
            source_segment_indices=tuple(
                _require_int(idx, f"SourceUnit.source_segment_indices[{i}]", min_value=0)
                for i, idx in enumerate(raw_seg_indices)
            ),
        )


@dataclass(frozen=True, slots=True)
class SourceUnitsDocument:
    language: LanguageCode
    mode: SegmentMode
    units: tuple[SourceUnit, ...]
    pause_anchors_ms: tuple[int, ...] = ()
    source_digest: str = ""
    binding_hash: str = ""
    schema_version: str = SOURCE_UNITS_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != SOURCE_UNITS_SCHEMA_VERSION:
            raise SchemaError(
                f"SourceUnitsDocument.schema_version must be {SOURCE_UNITS_SCHEMA_VERSION!r}, "
                f"got {self.schema_version!r}"
            )
        _require_literal(self.language, "SourceUnitsDocument.language", ("ja", "en"))
        _require_literal(self.mode, "SourceUnitsDocument.mode", ("tight", "sentence"))
        _require_str(self.source_digest, "SourceUnitsDocument.source_digest")
        _require_str(self.binding_hash, "SourceUnitsDocument.binding_hash")

        if not isinstance(self.units, tuple):
            object.__setattr__(self, "units", tuple(self.units))
        if not isinstance(self.pause_anchors_ms, tuple):
            object.__setattr__(self, "pause_anchors_ms", tuple(self.pause_anchors_ms))

        seen_ids: set[str] = set()
        for i, unit in enumerate(self.units):
            if not isinstance(unit, SourceUnit):
                raise SchemaError(
                    f"SourceUnitsDocument.units[{i}] must be SourceUnit, got {type(unit).__name__}"
                )
            if unit.index != i:
                raise SchemaError(
                    f"SourceUnitsDocument.units[{i}].index must be {i}, got {unit.index}"
                )
            if unit.id in seen_ids:
                raise SchemaError(f"Duplicate SourceUnit.id: {unit.id!r}")
            seen_ids.add(unit.id)
            if unit.language != self.language:
                raise SchemaError(
                    f"SourceUnit[{unit.id}].language={unit.language!r} "
                    f"!= document language {self.language!r}"
                )
            if unit.mode != self.mode:
                raise SchemaError(
                    f"SourceUnit[{unit.id}].mode={unit.mode!r} != document mode {self.mode!r}"
                )
        validate_monotonic_non_overlapping(self.units, context="SourceUnitsDocument.units")

        prev_anchor: int | None = None
        for i, t_ms in enumerate(self.pause_anchors_ms):
            val = _require_int(t_ms, f"SourceUnitsDocument.pause_anchors_ms[{i}]", min_value=0)
            if prev_anchor is not None and val < prev_anchor:
                raise SchemaError(
                    f"SourceUnitsDocument.pause_anchors_ms must be monotonic: "
                    f"{val} < {prev_anchor} at index {i}"
                )
            prev_anchor = val

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "language": self.language,
            "mode": self.mode,
            "source_digest": self.source_digest,
            "binding_hash": self.binding_hash,
            "pause_anchors_ms": list(self.pause_anchors_ms),
            "units": [u.to_dict() for u in self.units],
        }

    @classmethod
    def from_dict(cls, data: Any) -> SourceUnitsDocument:
        m = _require_mapping(data, "SourceUnitsDocument")
        _reject_unknown_keys(
            m,
            {
                "schema_version",
                "language",
                "mode",
                "source_digest",
                "binding_hash",
                "pause_anchors_ms",
                "units",
            },
            "SourceUnitsDocument",
        )
        _require_missing_or_present(m, ("language", "mode", "units"), "SourceUnitsDocument")
        raw_units = _require_sequence(m["units"], "SourceUnitsDocument.units")
        raw_anchors = _require_sequence(
            m.get("pause_anchors_ms", ()), "SourceUnitsDocument.pause_anchors_ms"
        )
        return cls(
            schema_version=_require_str(
                m.get("schema_version", SOURCE_UNITS_SCHEMA_VERSION),
                "SourceUnitsDocument.schema_version",
            ),
            language=_require_literal(
                m["language"], "SourceUnitsDocument.language", ("ja", "en")
            ),
            mode=_require_literal(
                m["mode"], "SourceUnitsDocument.mode", ("tight", "sentence")
            ),
            source_digest=_require_str(
                m.get("source_digest", ""), "SourceUnitsDocument.source_digest"
            ),
            binding_hash=_require_str(
                m.get("binding_hash", ""), "SourceUnitsDocument.binding_hash"
            ),
            pause_anchors_ms=tuple(
                _require_int(v, f"SourceUnitsDocument.pause_anchors_ms[{i}]", min_value=0)
                for i, v in enumerate(raw_anchors)
            ),
            units=tuple(SourceUnit.from_dict(u) for u in raw_units),
        )


# ---------------------------------------------------------------------------
# L3 Contract: TranslatedUnit, TranslationBatchDocument, TranslatedUnitsDocument
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TranslatedUnit:
    id: str
    index: int
    start_ms: int
    end_ms: int
    source_text: str
    text: str
    anchors: tuple[PauseAnchor, ...] = ()
    retried_stray_en: bool = False
    qc_warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_str(self.id, "TranslatedUnit.id", non_empty=True)
        _require_int(self.index, "TranslatedUnit.index", min_value=0)
        validate_timestamp_range(
            self.start_ms,
            self.end_ms,
            allow_equal=False,
            context=f"TranslatedUnit[{self.id}]",
        )
        _require_str(self.source_text, f"TranslatedUnit[{self.id}].source_text")
        _require_str(self.text, f"TranslatedUnit[{self.id}].text")
        _require_bool(self.retried_stray_en, f"TranslatedUnit[{self.id}].retried_stray_en")
        if not isinstance(self.anchors, tuple):
            object.__setattr__(self, "anchors", tuple(self.anchors))
        if not isinstance(self.qc_warnings, tuple):
            object.__setattr__(self, "qc_warnings", tuple(self.qc_warnings))
        _validate_anchors_in_range(
            self.anchors,
            self.start_ms,
            self.end_ms,
            context=f"TranslatedUnit[{self.id}]",
        )
        for i, warn in enumerate(self.qc_warnings):
            _require_str(warn, f"TranslatedUnit[{self.id}].qc_warnings[{i}]")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "index": self.index,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "source_text": self.source_text,
            "text": self.text,
            "anchors": [a.to_dict() for a in self.anchors],
            "retried_stray_en": self.retried_stray_en,
            "qc_warnings": list(self.qc_warnings),
        }

    @classmethod
    def from_dict(cls, data: Any) -> TranslatedUnit:
        m = _require_mapping(data, "TranslatedUnit")
        _reject_unknown_keys(
            m,
            {
                "id",
                "index",
                "start_ms",
                "end_ms",
                "source_text",
                "text",
                "anchors",
                "retried_stray_en",
                "qc_warnings",
            },
            "TranslatedUnit",
        )
        _require_missing_or_present(
            m, ("id", "index", "start_ms", "end_ms", "source_text", "text"), "TranslatedUnit"
        )
        raw_anchors = _require_sequence(m.get("anchors", ()), "TranslatedUnit.anchors")
        raw_warnings = _require_sequence(m.get("qc_warnings", ()), "TranslatedUnit.qc_warnings")
        return cls(
            id=_require_str(m["id"], "TranslatedUnit.id", non_empty=True),
            index=_require_int(m["index"], "TranslatedUnit.index", min_value=0),
            start_ms=_require_int(m["start_ms"], "TranslatedUnit.start_ms", min_value=0),
            end_ms=_require_int(m["end_ms"], "TranslatedUnit.end_ms", min_value=0),
            source_text=_require_str(m["source_text"], "TranslatedUnit.source_text"),
            text=_require_str(m["text"], "TranslatedUnit.text"),
            anchors=tuple(PauseAnchor.from_dict(a) for a in raw_anchors),
            retried_stray_en=_require_bool(
                m.get("retried_stray_en", False), "TranslatedUnit.retried_stray_en"
            ),
            qc_warnings=tuple(
                _require_str(w, f"TranslatedUnit.qc_warnings[{i}]")
                for i, w in enumerate(raw_warnings)
            ),
        )


@dataclass(frozen=True, slots=True)
class TranslationBatchDocument:
    batch_index: int
    start_unit_index: int
    end_unit_index: int
    binding_hash: str
    units: tuple[TranslatedUnit, ...]
    schema_version: str = TRANSLATION_BATCH_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != TRANSLATION_BATCH_SCHEMA_VERSION:
            raise SchemaError(
                f"TranslationBatchDocument.schema_version must be "
                f"{TRANSLATION_BATCH_SCHEMA_VERSION!r}, got {self.schema_version!r}"
            )
        _require_int(self.batch_index, "TranslationBatchDocument.batch_index", min_value=0)
        _require_int(
            self.start_unit_index, "TranslationBatchDocument.start_unit_index", min_value=0
        )
        _require_int(self.end_unit_index, "TranslationBatchDocument.end_unit_index", min_value=1)
        _require_str(
            self.binding_hash, "TranslationBatchDocument.binding_hash", non_empty=True
        )
        if not isinstance(self.units, tuple):
            object.__setattr__(self, "units", tuple(self.units))
        if not self.units:
            raise SchemaError("TranslationBatchDocument.units must not be empty")
        expected_end = self.start_unit_index + len(self.units)
        if self.end_unit_index != expected_end:
            raise SchemaError(
                f"TranslationBatchDocument.end_unit_index={self.end_unit_index} "
                f"must equal start_unit_index + len(units) ({expected_end})"
            )
        seen_ids: set[str] = set()
        for offset, unit in enumerate(self.units):
            if not isinstance(unit, TranslatedUnit):
                raise SchemaError(
                    f"TranslationBatchDocument.units[{offset}] must be TranslatedUnit, "
                    f"got {type(unit).__name__}"
                )
            expected_index = self.start_unit_index + offset
            if unit.index != expected_index:
                raise SchemaError(
                    f"TranslationBatchDocument.units[{offset}].index={unit.index} "
                    f"must equal {expected_index}"
                )
            if unit.id in seen_ids:
                raise SchemaError(f"Duplicate TranslatedUnit.id in batch: {unit.id!r}")
            seen_ids.add(unit.id)
        validate_monotonic_non_overlapping(
            self.units, context=f"TranslationBatchDocument[{self.batch_index}].units"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "batch_index": self.batch_index,
            "start_unit_index": self.start_unit_index,
            "end_unit_index": self.end_unit_index,
            "binding_hash": self.binding_hash,
            "units": [u.to_dict() for u in self.units],
        }

    @classmethod
    def from_dict(cls, data: Any) -> TranslationBatchDocument:
        m = _require_mapping(data, "TranslationBatchDocument")
        _reject_unknown_keys(
            m,
            {
                "schema_version",
                "batch_index",
                "start_unit_index",
                "end_unit_index",
                "binding_hash",
                "units",
            },
            "TranslationBatchDocument",
        )
        _require_missing_or_present(
            m,
            ("batch_index", "start_unit_index", "end_unit_index", "binding_hash", "units"),
            "TranslationBatchDocument",
        )
        raw_units = _require_sequence(m["units"], "TranslationBatchDocument.units")
        return cls(
            schema_version=_require_str(
                m.get("schema_version", TRANSLATION_BATCH_SCHEMA_VERSION),
                "TranslationBatchDocument.schema_version",
            ),
            batch_index=_require_int(
                m["batch_index"], "TranslationBatchDocument.batch_index", min_value=0
            ),
            start_unit_index=_require_int(
                m["start_unit_index"],
                "TranslationBatchDocument.start_unit_index",
                min_value=0,
            ),
            end_unit_index=_require_int(
                m["end_unit_index"], "TranslationBatchDocument.end_unit_index", min_value=1
            ),
            binding_hash=_require_str(
                m["binding_hash"], "TranslationBatchDocument.binding_hash", non_empty=True
            ),
            units=tuple(TranslatedUnit.from_dict(u) for u in raw_units),
        )


@dataclass(frozen=True, slots=True)
class TranslatedUnitsDocument:
    units: tuple[TranslatedUnit, ...]
    source_digest: str
    binding_hash: str
    schema_version: str = TRANSLATED_UNITS_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != TRANSLATED_UNITS_SCHEMA_VERSION:
            raise SchemaError(
                f"TranslatedUnitsDocument.schema_version must be "
                f"{TRANSLATED_UNITS_SCHEMA_VERSION!r}, got {self.schema_version!r}"
            )
        _require_str(self.source_digest, "TranslatedUnitsDocument.source_digest")
        _require_str(self.binding_hash, "TranslatedUnitsDocument.binding_hash")
        if not isinstance(self.units, tuple):
            object.__setattr__(self, "units", tuple(self.units))

        seen_ids: set[str] = set()
        for i, unit in enumerate(self.units):
            if not isinstance(unit, TranslatedUnit):
                raise SchemaError(
                    f"TranslatedUnitsDocument.units[{i}] must be TranslatedUnit, "
                    f"got {type(unit).__name__}"
                )
            if unit.index != i:
                raise SchemaError(
                    f"TranslatedUnitsDocument.units[{i}].index must be {i}, got {unit.index}"
                )
            if unit.id in seen_ids:
                raise SchemaError(f"Duplicate TranslatedUnit.id: {unit.id!r}")
            seen_ids.add(unit.id)
        validate_monotonic_non_overlapping(
            self.units, context="TranslatedUnitsDocument.units"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "source_digest": self.source_digest,
            "binding_hash": self.binding_hash,
            "units": [u.to_dict() for u in self.units],
        }

    @classmethod
    def from_dict(cls, data: Any) -> TranslatedUnitsDocument:
        m = _require_mapping(data, "TranslatedUnitsDocument")
        _reject_unknown_keys(
            m,
            {"schema_version", "source_digest", "binding_hash", "units"},
            "TranslatedUnitsDocument",
        )
        _require_missing_or_present(
            m, ("source_digest", "binding_hash", "units"), "TranslatedUnitsDocument"
        )
        raw_units = _require_sequence(m["units"], "TranslatedUnitsDocument.units")
        return cls(
            schema_version=_require_str(
                m.get("schema_version", TRANSLATED_UNITS_SCHEMA_VERSION),
                "TranslatedUnitsDocument.schema_version",
            ),
            source_digest=_require_str(
                m["source_digest"], "TranslatedUnitsDocument.source_digest"
            ),
            binding_hash=_require_str(
                m["binding_hash"], "TranslatedUnitsDocument.binding_hash"
            ),
            units=tuple(TranslatedUnit.from_dict(u) for u in raw_units),
        )


__all__ = [
    "ASR_SCHEMA_VERSION",
    "AsrDocument",
    "AsrSegment",
    "AsrSpan",
    "AsrToken",
    "MAX_JSON_BYTES",
    "PauseAnchor",
    "SOURCE_UNITS_SCHEMA_VERSION",
    "SchemaError",
    "SourceUnit",
    "SourceUnitsDocument",
    "TRANSLATED_UNITS_SCHEMA_VERSION",
    "TRANSLATION_BATCH_SCHEMA_VERSION",
    "TimingQuality",
    "TranslatedUnit",
    "TranslatedUnitsDocument",
    "TranslationBatchDocument",
    "VadSpan",
    "dumps_strict_json",
    "loads_strict_json",
    "read_json_file",
    "unicode_codepoint_len",
    "validate_monotonic_non_overlapping",
    "validate_timestamp_range",
    "validate_translated_alignment",
    "write_json_file",
]
