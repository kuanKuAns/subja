"""Whisper timeline recovery: VAD map parsing, timestamp restoration and speech units.

Pure functions only: no file, network, subprocess or environment access. The caller
reads ``whisper.log`` / ``whisper.native.json`` and passes their contents in.
"""

from __future__ import annotations

import math
import re
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

from subja.schema import (
    ASR_SCHEMA_VERSION,
    AsrDocument,
    AsrSegment,
    AsrSpan,
    AsrToken,
    TimingQuality,
    VadSpan,
)

Unit = tuple[str, int, int]
TimedToken = tuple[str, int, int]
VadTuple = tuple[int, int, int, int]  # (vad_start, vad_end, orig_start, orig_end) in ms

JA_SENTENCE_END = "。！？?!"
JA_CLAUSE_END = "、…，"
JA_CLOSING_QUOTES = "」』）】》〉’”］｝〕〗〙〛)]}"
CLOSING_QUOTES = JA_CLOSING_QUOTES + "'\""
JA_CLOSING_PUNCTUATION = JA_SENTENCE_END + JA_CLAUSE_END + JA_CLOSING_QUOTES

# Conservative Japanese kinsoku sets: never start a cue with NO_START, never end with NO_END.
NO_START = frozenset("、。，．・：；？！ー々ゝゞヽヾぁぃぅぇぉっゃゅょゎァィゥェォッャュョヮヵヶ）］｝〉》」』】〕〗〙〛’”")
NO_END = frozenset("（［｛〈《「『【〔〖〘〚‘“")

JA_ATTACH = frozenset(JA_CLOSING_PUNCTUATION) | NO_START
JA_TOKEN_PUNCTUATION = re.compile(
    f"([{re.escape(JA_SENTENCE_END + JA_CLAUSE_END)}]+[{re.escape(CLOSING_QUOTES)}]*)"
)

_VAD_LINE = re.compile(
    r"vad_segment_info:\s*orig_start:\s*([0-9.]+),\s*orig_end:\s*([0-9.]+),"
    r"\s*vad_start:\s*([0-9.]+),\s*vad_end:\s*([0-9.]+)"
)

# Whisper special tokens (<|endoftext|> and above) never carry speech.
_SPECIAL_TOKEN_ID_MIN = 50257


class TimelineError(ValueError):
    """Raised when a Whisper payload does not have the expected shape."""


# ---------------------------------------------------------------------------
# Small text helpers shared with segment.py
# ---------------------------------------------------------------------------


def whisper_length(text: str, japanese: bool) -> int:
    """Visible length: whitespace-free code points for Japanese, stripped length otherwise."""
    return len(re.sub(r"\s", "", text)) if japanese else len(text.strip())


def sentence_end(text: str, japanese: bool) -> bool:
    text = text.rstrip().rstrip(CLOSING_QUOTES).rstrip()
    if japanese:
        return text.endswith(tuple(JA_SENTENCE_END))
    return text.endswith((".", "!", "?")) and not re.search(
        r"\b(?:Mr|Mrs|Ms|Dr|St|vs|Jr|Sr)\.$", text, re.I
    )


# ---------------------------------------------------------------------------
# VAD map
# ---------------------------------------------------------------------------


def parse_whisper_vad_map(log_text: str) -> list[VadTuple]:
    """Parse ``vad_segment_info`` lines of ``whisper.log`` into sorted millisecond tuples."""
    spans: list[VadTuple] = []
    for line in log_text.splitlines():
        match = _VAD_LINE.search(line)
        if not match:
            continue
        try:
            orig_start, orig_end, vad_start, vad_end = (
                round(float(value) * 1000) for value in match.groups()
            )
        except (ValueError, OverflowError):
            continue
        if vad_start < vad_end and orig_start <= orig_end:
            spans.append((vad_start, vad_end, orig_start, orig_end))
    return sorted(spans)


def vad_tuples_to_spans(vad_map: Sequence[VadTuple] | None) -> tuple[VadSpan, ...]:
    """Convert VAD tuples to schema spans, keeping only strictly monotonic entries."""
    out: list[VadSpan] = []
    for vad_start, vad_end, orig_start, orig_end in vad_map or ():
        if not (vad_start < vad_end and orig_start < orig_end):
            continue
        if out and (vad_start < out[-1].vad_end_ms or orig_start < out[-1].orig_end_ms):
            continue
        out.append(VadSpan(vad_start, vad_end, orig_start, orig_end))
    return tuple(out)


def remap_vad_timestamp(ms: int, vad_map: Sequence[VadTuple] | None) -> int:
    """Map a timestamp on the concatenated VAD timeline back to the original media timeline."""
    if not vad_map:
        return ms
    index = bisect_right(vad_map, ms, key=lambda span: span[0]) - 1
    if index < 0:
        return vad_map[0][2]
    start, end, orig_start, orig_end = vad_map[index]
    if ms > end:
        if index == len(vad_map) - 1:
            return orig_end
        # Padding between concatenated pieces corresponds to the original silence gap.
        next_start, _, next_orig_start, _ = vad_map[index + 1]
        start, end, orig_start, orig_end = end, next_start, orig_end, next_orig_start
    if end == start:
        return orig_start
    return orig_start + round((ms - start) * (orig_end - orig_start) / (end - start))


def restore_whisper_times(
    tokens: Sequence[TimedToken],
    seg_start: int,
    seg_end: int | None,
    vad_map: Sequence[VadTuple] | None,
) -> list[TimedToken]:
    """Restore token times to the original timeline when the VAD mapping fits the segment better."""
    tokens = list(tokens)
    bounds = [(start, end) for text, start, end in tokens if text.strip()]
    if seg_end is None or not bounds:
        return tokens
    start, end = min(a for a, _ in bounds), max(b for _, b in bounds)
    if vad_map:
        mapped_start = remap_vad_timestamp(start, vad_map)
        mapped_end = remap_vad_timestamp(end, vad_map)
        raw_overflow = max(seg_start - start, end - seg_end, 0)
        mapped_overflow = max(seg_start - mapped_start, mapped_end - seg_end, 0)
        raw_distance = max(abs(seg_start - start), abs(seg_end - end))
        mapped_distance = max(abs(seg_start - mapped_start), abs(seg_end - mapped_end))
        if (raw_overflow > 150 and mapped_overflow < raw_overflow) or (
            mapped_overflow <= raw_overflow and mapped_distance + 150 < raw_distance
        ):
            return [
                (text, remap_vad_timestamp(a, vad_map), remap_vad_timestamp(b, vad_map))
                for text, a, b in tokens
            ]
    elif vad_map is None and start < end < seg_start:
        scale = (seg_end - seg_start) / (end - start)
        return [
            (text, seg_start + round((a - start) * scale), seg_start + round((b - start) * scale))
            for text, a, b in tokens
        ]
    return tokens


# ---------------------------------------------------------------------------
# Speech units
# ---------------------------------------------------------------------------


class _SegmentResult(NamedTuple):
    units: list[Unit]
    tokens: list[tuple[str, int, int, int | None]]
    clamped: int
    vad_changed: bool


def _ms(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TimelineError(f"{name} must be a number, got {type(value).__name__}")
    if isinstance(value, float) and not math.isfinite(value):
        raise TimelineError(f"{name} must be finite")
    return int(value)


def has_whisper_tokens(native_payload: Mapping[str, Any]) -> bool:
    transcription = native_payload.get("transcription", [])
    return any(
        isinstance(seg, Mapping) and isinstance(seg.get("tokens"), list) and seg["tokens"]
        for seg in transcription
    )


def _process_segment(
    segment: Mapping[str, Any],
    japanese: bool,
    seg_start: int,
    seg_end: int | None,
    vad_map: Sequence[VadTuple] | None,
) -> _SegmentResult:
    raw_tokens = segment.get("tokens") or [segment]
    timed: list[TimedToken] = []
    token_ids: list[int | None] = []
    for token in raw_tokens:
        if not isinstance(token, Mapping) or not isinstance(token.get("text"), str):
            raise TimelineError("Whisper token must be an object with a string 'text'")
        text = "".join(ch for ch in token["text"] if ord(ch) >= 32)
        token_id = token.get("id")
        if (
            not text
            or text.strip() == "[BLANK_AUDIO]"
            or re.fullmatch(r"\[_.*\]", text.strip())
            or (type(token_id) is int and token_id >= _SPECIAL_TOKEN_ID_MIN)
        ):
            continue
        offsets = token.get("offsets", {})
        if not isinstance(offsets, Mapping):
            raise TimelineError("Whisper token offsets must be an object")
        start = _ms(offsets.get("from", seg_start), "token offsets.from")
        end = max(start, _ms(offsets.get("to", start), "token offsets.to"))
        timed.append((text, start, end))
        token_ids.append(token_id if type(token_id) is int and token_id >= 0 else None)

    restored = restore_whisper_times(timed, seg_start, seg_end, vad_map)
    vad_changed = restored != timed

    clamped_tokens: list[tuple[str, int, int, int | None]] = []
    fragments: list[Unit] = []
    for (text, start, end), token_id in zip(restored, token_ids):
        start, end = max(start, seg_start), max(end, seg_start)
        if seg_end is not None:
            start, end = min(start, seg_end), min(end, seg_end)
        clamped_tokens.append((text, start, end, token_id))
        if text.startswith("\ufffd") and fragments and fragments[-1][0].endswith("\ufffd"):
            prev, start, prev_end = fragments.pop()
            text, end = prev + text, max(prev_end, end)
        fragments.append((text, start, end))

    # Recover broken UTF-8 from the segment text when all surviving characters align.
    joined = "".join(text for text, _, _ in fragments)
    replacements: Any = iter(())
    original = segment.get("text", "")
    if not isinstance(original, str):
        original = ""
    if "\ufffd" in joined and "\ufffd" not in original:
        pattern = "(.*?)".join(re.escape(part) for part in re.split(r"\ufffd+", joined.strip()))
        clean = "".join(ch for ch in original if ord(ch) >= 32).strip()
        match = re.fullmatch(pattern, clean)
        if match:
            replacements = iter(match.groups())

    parts: list[Unit] = []
    for text, start, end in fragments:
        if "\ufffd" in text:
            text = re.sub(r"\ufffd+", lambda _: next(replacements, ""), text)
        pieces = JA_TOKEN_PUNCTUATION.split(text) if japanese else [text]
        parts.extend((piece, start, end) for piece in pieces if piece)

    units: list[Unit] = []
    for text, start, end in parts:
        if not text.strip():
            if text and units:
                prev, prev_start, prev_end = units[-1]
                units[-1] = (prev + text, prev_start, prev_end)
            continue
        if units:
            prev, prev_start, prev_end = units[-1]
            if japanese:
                attach = (
                    text.lstrip()[0] in JA_ATTACH
                    or prev.rstrip()[-1] in NO_END
                    or bool(re.search(r"[A-Za-z0-9]$", prev) and re.match(r"[A-Za-z0-9]", text))
                )
            else:
                attach = (
                    not text[0].isspace()
                    and not prev[-1].isspace()
                    and (not sentence_end(prev, False) or text[0] in CLOSING_QUOTES + ".!?")
                )
            if attach:
                units[-1] = (prev + text, prev_start, max(prev_end, end))
                continue
        units.append((text, start, end))

    # Whisper can stretch the leading tokens from the decode window start to the next spoken token.
    stretched_durations: list[int] = []
    for text, start, end in units:
        char_len = max(1, whisper_length(text, True))
        dur = end - start
        if not (
            dur > 800 * char_len
            and ((dur > 2500 and len(units) > 1) or (char_len <= 4 and dur > 1500))
        ):
            break
        stretched_durations.append(max(400, 300 * char_len))
    if stretched_durations:
        # Pack the units together at the end of the stretch to avoid gaps within words.
        last = len(stretched_durations) - 1
        anchor = units[last][2]
        for i in range(last, -1, -1):
            text, start, _ = units[i]
            new_start = max(start, anchor - stretched_durations[i])
            units[i] = (text, new_start, anchor)
            anchor = new_start
    return _SegmentResult(units, clamped_tokens, len(stretched_durations), vad_changed)


def whisper_units_with_stats(
    segment: Mapping[str, Any],
    japanese: bool,
    seg_start: int,
    seg_end: int | None,
    vad_map: Sequence[VadTuple] | None = None,
) -> tuple[list[Unit], int]:
    """Return speech units of one Whisper segment and the number of leading-stretch clamps."""
    result = _process_segment(segment, japanese, seg_start, seg_end, vad_map)
    return result.units, result.clamped


def whisper_units(
    segment: Mapping[str, Any],
    japanese: bool,
    seg_start: int,
    seg_end: int | None,
    vad_map: Sequence[VadTuple] | None = None,
) -> list[Unit]:
    """Return restored, UTF-8 repaired and stretch-clamped speech units of one segment."""
    return _process_segment(segment, japanese, seg_start, seg_end, vad_map).units


# ---------------------------------------------------------------------------
# AsrDocument construction
# ---------------------------------------------------------------------------


def build_asr_document(
    native_payload: Mapping[str, Any],
    language: str,
    *,
    vad_map: Sequence[VadTuple] | None = None,
    duration_ms: int | None = None,
    provenance: Mapping[str, Any] | None = None,
) -> AsrDocument:
    """Build an ``AsrDocument`` from a parsed ``whisper-cli -ojf`` payload.

    Only segments that yield at least one speech unit are kept; they are renumbered
    contiguously. Timestamps are made monotonic so schema invariants always hold.
    """
    if language not in ("ja", "en"):
        raise TimelineError(f"language must be 'ja' or 'en', got {language!r}")
    transcription = native_payload.get("transcription", [])
    if isinstance(transcription, (str, bytes)) or not isinstance(transcription, Sequence):
        raise TimelineError("'transcription' must be a list")
    japanese = language == "ja"
    with_tokens = has_whisper_tokens(native_payload)

    segments: list[AsrSegment] = []
    spans: list[AsrSpan] = []
    prev_seg_end = 0
    prev_span_end = 0
    vad_applied = False
    clamped_total = 0
    for raw in transcription:
        if not isinstance(raw, Mapping):
            raise TimelineError("transcription entries must be objects")
        offsets = raw.get("offsets", {})
        if not isinstance(offsets, Mapping):
            raise TimelineError("segment offsets must be an object")
        seg_start = max(0, _ms(offsets.get("from", 0), "segment offsets.from"))
        seg_end = (
            max(seg_start, _ms(offsets["to"], "segment offsets.to")) if "to" in offsets else None
        )
        result = _process_segment(raw, japanese, seg_start, seg_end, vad_map)
        if not result.units:
            continue
        vad_applied = vad_applied or result.vad_changed
        clamped_total += result.clamped

        has_seg_tokens = bool(raw.get("tokens"))
        start = max(seg_start, prev_seg_end)
        end_raw = seg_end if seg_end is not None else max(u[2] for u in result.units)
        end = max(end_raw, start + 1)
        text = raw.get("text", "")
        text = "".join(ch for ch in text if ord(ch) >= 32).strip() if isinstance(text, str) else ""
        tokens = (
            tuple(
                AsrToken(text=t, start_ms=a, end_ms=b, token_id=i)
                for t, a, b, i in result.tokens
            )
            if has_seg_tokens
            else ()
        )
        segment_index = len(segments)
        segments.append(
            AsrSegment(index=segment_index, start_ms=start, end_ms=end, text=text, tokens=tokens)
        )
        prev_seg_end = end

        kind = "token_unit" if has_seg_tokens else "segment_fallback"
        for unit_text, unit_start, unit_end in result.units:
            span_start = max(unit_start, prev_span_end)
            span_end = max(unit_end, span_start + 1)
            spans.append(
                AsrSpan(
                    index=len(spans),
                    start_ms=span_start,
                    end_ms=span_end,
                    text=unit_text,
                    segment_index=segment_index,
                    source_kind=kind,
                )
            )
            prev_span_end = span_end

    spans_vad = vad_tuples_to_spans(vad_map)
    mode = "segment_only" if not with_tokens else (
        "token_vad_restored" if vad_applied else "token_raw"
    )
    quality = TimingQuality(
        mode=mode,
        has_tokens=with_tokens,
        vad_applied=vad_applied,
        vad_segments_count=len(vad_map or ()),
        stretched_clamped_count=clamped_total,
    )
    total = duration_ms
    if total is None:
        total = max((s.end_ms for s in segments), default=0)
    return AsrDocument(
        schema_version=ASR_SCHEMA_VERSION,
        language="ja" if japanese else "en",
        source_kind="whisper",
        duration_ms=total,
        timing_quality=quality,
        segments=tuple(segments),
        spans=tuple(spans),
        vad_map=spans_vad,
        provenance=dict(provenance or {}),
    )
