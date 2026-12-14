"""Subtitle segmentation: tight regrouping, hallucination filtering and sentence merging.

Pure functions only. Operates on :class:`subja.schema.AsrDocument` spans and produces
``SourceUnit`` lists for the translation layer.
"""

from __future__ import annotations

import math
import re
import unicodedata
from bisect import bisect_left
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from itertools import groupby
from typing import Literal

from subja.core.timeline import (
    CLOSING_QUOTES,
    JA_CLAUSE_END,
    JA_CLOSING_PUNCTUATION,
    Unit,
    sentence_end,
    whisper_length,
)
from subja.schema import AsrDocument, PauseAnchor, SourceUnit, VadSpan

Cue = tuple[str, int, int]
Pacing = Literal["tight", "sentence"]

JA_KATAKANA = r"[\u30a1-\u30fa\u30fc\u30fb\u30fd-\u30ff]"
JA_UNSAFE_BOUNDARY = re.compile(
    rf"(?:{JA_KATAKANA}{JA_KATAKANA}|[\u4e00-\u9fff\u3400-\u4dbf々][\u3041-\u3096])"
)
JA_PARTICLE_END = tuple("はがをにでとものてへやか")
JA_VERB_TAILS = (
    "いたり", "だった", "している", "ました", "ですが", "でした", "ている", "ていた",
    "ない", "なかった", "れる", "られる", "する", "した", "ある", "あった", "いる", "いた",
    "なる", "なった", "こと", "もの", "そう", "よう", "かも", "よね", "だね", "です", "ます", "だ", "た",
)

TIGHT_SEGMENT_SEAL_GAP_MS = 350
TIGHT_MAX_MERGE_MS = 6500
TIGHT_HARD_MAX_MS = 7000
SENTENCE_MAX_MS = 10000
SENTENCE_MAX_CHARS = 65
SENTENCE_SEAL_GAP_MS = 800
PADDING_MS = 80


@dataclass(frozen=True, slots=True)
class SpeechCue:
    """A regrouped speech cue with the Whisper segments it was built from."""

    text: str
    start_ms: int
    end_ms: int
    source_segment_indices: tuple[int, ...] = ()


# ---------------------------------------------------------------------------
# Text predicates
# ---------------------------------------------------------------------------


def is_punctuation_only(text: str) -> bool:
    """True when ``text`` has visible characters and all of them are punctuation."""
    return bool(text.strip()) and all(
        c.isspace() or unicodedata.category(c).startswith("P") for c in text
    )


def strip_punctuation(text: str) -> str:
    edges = "".join(
        ch for ch in set(text) if ch.isspace() or unicodedata.category(ch).startswith("P")
    )
    return text.strip(edges)


def whisper_size(text: str, japanese: bool) -> int:
    return whisper_length(text, True) if japanese else len(text.split())


def japanese_verb_tail(text: str) -> bool:
    body = strip_punctuation("".join(text.split()))
    return 0 < len(body) <= 6 and body.endswith(JA_VERB_TAILS)


def _ends_ellipsis(text: str) -> bool:
    return text.rstrip().rstrip(CLOSING_QUOTES).rstrip().endswith("…")


def _is_tiny_tail_unit(text: str, dur_ms: int, japanese: bool) -> bool:
    return japanese and whisper_length(text, True) <= 2 and dur_ms < 300


def _max_vad_silence_gap(vad_map: Sequence[VadSpan], t_start: int, t_end: int) -> int:
    first = bisect_left(vad_map, t_start - 100, key=lambda span: span.orig_end_ms)
    largest = 0
    for i in range(first, len(vad_map) - 1):
        a_end, b_start = vad_map[i].orig_end_ms, vad_map[i + 1].orig_start_ms
        if a_end > t_end or b_start > t_end + 100:
            break
        if b_start >= t_start:
            largest = max(largest, b_start - a_end)
    return largest


def join_whisper_text(left: str, right: str, japanese: bool) -> str:
    separator = "" if japanese or right[0] in CLOSING_QUOTES + ".,!?;:%" or left[-1] in "([{" else " "
    return left + separator + right


# ---------------------------------------------------------------------------
# Tight regrouping
# ---------------------------------------------------------------------------


def split_whisper_span(
    span: Sequence[Unit], japanese: bool, pacing: Pacing | None = None
) -> list[list[Unit]]:
    """Split one run of units into cues that respect length, duration and safe boundaries."""
    tight_ja = japanese and pacing == "tight"
    target, soft_max, minimum = (32, 36, 5) if japanese else (52, 66, 3)
    clauses = tuple(JA_CLAUSE_END if japanese else ",;:—")
    result: list[list[Unit]] = []
    pending: list[list[Unit]] = [list(span)]
    while pending:
        span = pending.pop()
        text = "".join(unit[0] for unit in span)
        length = whisper_length(text, japanese)
        duration = span[-1][2] - span[0][1]
        duration_only = length <= soft_max
        if duration_only and duration <= 5500:
            result.append(list(span))
            continue
        parts = max(2, math.ceil(duration / 5500), math.ceil(length / target) if length > soft_max * 2 else 2)
        ideal = length / parts
        window = min(length, target * 2) if length > soft_max * 2 else length
        leading = len(text) - len(text.lstrip())
        lower_balance = 0.25 if tight_ja else 0.35
        tail_end = len(strip_punctuation("".join(text.split()))) if tight_ja else 0
        first_cut, last_cut = 0, len(text)
        if not duration_only:
            if japanese:
                first_cut, last_cut = minimum, length - minimum
            else:
                words = list(re.finditer(r"\S+", text))
                if len(words) < minimum:
                    result.append(list(span))
                    continue
                first_cut, last_cut = words[minimum - 1].start() + 1, words[-minimum].end() - 1
        best = fallback = None
        allow_fallback = duration_only and pacing == "tight" and duration > TIGHT_HARD_MAX_MS
        offset = 0
        for i, (unit, _, end) in enumerate(span[:-1], 1):
            offset += whisper_length(unit, True) if japanese else len(unit)
            if not first_cut <= offset <= last_cut:
                continue
            width = offset if japanese else offset - leading - (len(unit) - len(unit.rstrip()))
            if width > 0.75 * window and best is not None and not (best[0] or best[1]):
                break
            distance = abs(width - ideal)
            balanced = lower_balance * window <= width <= 0.75 * window
            left = unit.rstrip()
            clause_end = left.rstrip(CLOSING_QUOTES).endswith(clauses)
            gap = max(0, span[i][1] - end)
            needs_fallback = duration_only and not (clause_end or gap >= 700)
            if needs_fallback and not allow_fallback:
                continue
            unsafe_boundary = japanese and bool(
                JA_UNSAFE_BOUNDARY.fullmatch(left[-1:] + span[i][0].lstrip()[:1])
            )
            if tight_ja and (
                unsafe_boundary
                or (
                    tail_end - width <= 6
                    and japanese_verb_tail("".join(item[0] for item in span[i:]))
                )
            ):
                continue
            particle_end = japanese and not unsafe_boundary and left.endswith(JA_PARTICLE_END)
            key = (
                unsafe_boundary,
                not balanced,
                0 if balanced else distance,
                not clause_end,
                japanese and not particle_end,
                -gap,
                distance,
                i,
            )
            if needs_fallback:
                if fallback is None or key < fallback:
                    fallback = key
            elif best is None or key < best:
                best = key
        if best is None:
            best = fallback
        if best is None:
            result.append(list(span))
        else:
            split = best[-1]
            pending.extend((span[split:], span[:split]))
    return result


def whisper_pause_seals(buffer: Sequence[Unit], next_units: Sequence[Unit], tight_ja: bool) -> bool:
    gap = next_units[0][1] - buffer[-1][2]
    if tight_ja and 700 <= gap < 1000:
        return (
            next_units[-1][2] - buffer[0][1] > 10000
            or sum(whisper_length(item[0], True) for item in (*buffer, *next_units)) > 65
        )
    return gap >= 700


def whisper_groups(
    units: Iterable[Unit], japanese: bool, pacing: Pacing | None = None
) -> list[list[Unit]]:
    tight_ja = japanese and pacing == "tight"
    out: list[list[Unit]] = []
    buffer: list[Unit] = []
    for unit in units:
        if (
            buffer
            and whisper_pause_seals(buffer, [unit], tight_ja)
            and whisper_size("".join(item[0] for item in buffer), japanese) >= (8 if japanese else 5)
        ):
            unsafe = tight_ja and bool(
                JA_UNSAFE_BOUNDARY.fullmatch(buffer[-1][0].rstrip()[-1:] + unit[0].lstrip()[:1])
            )
            tiny_tail = tight_ja and _is_tiny_tail_unit(unit[0], unit[2] - unit[1], True)
            if not ((unsafe or tiny_tail) and unit[1] - buffer[-1][2] < 2000):
                out.extend(split_whisper_span(buffer, japanese, pacing))
                buffer = []
        buffer.append(unit)
        if sentence_end(unit[0], japanese):
            out.extend(split_whisper_span(buffer, japanese, pacing))
            buffer = []
    if buffer:
        out.extend(split_whisper_span(buffer, japanese, pacing))
    return out


def merge_whisper_fragments(
    cues: Sequence[Cue], japanese: bool, pacing: Pacing | None = None
) -> list[Cue]:
    """Merge short or punctuation-only fragments into neighbours and drop leftover punctuation."""
    return _merge_whisper_fragments(cues, japanese, pacing, ())


def _merge_whisper_fragments(
    cues: Sequence[Cue], japanese: bool, pacing: Pacing | None, vad_map: Sequence[VadSpan]
) -> list[Cue]:
    tight = pacing == "tight"
    cues = list(cues)
    index = 0
    while index < len(cues):
        text, start, end = cues[index]
        tiny_tail = tight and _is_tiny_tail_unit(text, end - start, japanese)
        if japanese and tight and index and (japanese_verb_tail(text) or tiny_tail):
            previous, prev_start, prev_end = cues[index - 1]
            merged = previous + text
            merged_end = max(prev_end, end)
            gap = max(start - prev_end, _max_vad_silence_gap(vad_map, prev_end, start))
            if (
                not sentence_end(previous, True)
                and not _ends_ellipsis(previous)
                and gap < (600 if tiny_tail else TIGHT_SEGMENT_SEAL_GAP_MS)
                and merged_end - prev_start <= TIGHT_HARD_MAX_MS
                and (
                    not tiny_tail
                    or (whisper_length(merged, True) <= 36 and merged_end - prev_start <= TIGHT_MAX_MERGE_MS)
                )
            ):
                cues[index - 1 : index + 1] = [(merged, prev_start, merged_end)]
                continue
        punct = is_punctuation_only(text)
        complete = japanese and not tiny_tail and text.rstrip(CLOSING_QUOTES).endswith(("！", "？", "!", "?"))
        short = whisper_size(text, japanese) <= (4 if japanese else 2)
        if not punct and (complete or (end - start >= 700 and not short)):
            index += 1
            continue
        options = []
        for neighbor in (index - 1, index + 1):
            if not 0 <= neighbor < len(cues):
                continue
            left, right = sorted((index, neighbor))
            a, a_start, a_end = cues[left]
            b, b_start, b_end = cues[right]
            left_sealed = sentence_end(a, japanese) or (tight and japanese and _ends_ellipsis(a))
            if left_sealed and not is_punctuation_only(b):
                continue
            merged = join_whisper_text(a, b, japanese)
            merged_end = max(a_end, b_end)
            gap = b_start - a_end
            gap_limit = 600
            if tight and not punct:
                gap = max(gap, _max_vad_silence_gap(vad_map, a_end, b_start))
                gap_limit = TIGHT_SEGMENT_SEAL_GAP_MS
            if (
                gap < gap_limit
                and whisper_length(merged, japanese) <= (36 if japanese else 72)
                and merged_end - a_start <= TIGHT_MAX_MERGE_MS
            ):
                n_start, n_end = cues[neighbor][1:]
                options.append(
                    ((not (punct and neighbor < index), n_end - n_start, neighbor), left, (merged, a_start, merged_end))
                )
        if options:
            _, left, cue = min(options)
        elif punct and len(cues) > 1 and (
            index or not sentence_end(text, japanese) or is_punctuation_only(cues[1][0])
        ):
            # Keep stray punctuation with its neighbor's timing when the gap or cap prevents a timed merge.
            neighbor = index - 1 if index else index + 1
            left, right = sorted((index, neighbor))
            cue = (join_whisper_text(cues[left][0], cues[right][0], japanese), *cues[neighbor][1:])
        else:
            index += 1
            continue
        cues[left : left + 2] = [cue]
        index = left
    return [cue for cue in cues if not is_punctuation_only(cue[0])]


def filter_whisper_hallucinations(cues: Iterable[Cue]) -> list[Cue]:
    """Drop credit lines, repeated closings and looping garbage that Whisper hallucinates."""
    closings = {"ご視聴ありがとうございました", "視聴いただきありがとうございました"}

    def normalized(cue: Cue) -> str:
        key = " ".join(cue[0].split()).rstrip(" 。！？、.!?,…").casefold()
        if strip_punctuation(key) in closings:
            return "ご視聴ありがとうございました"
        return key

    out: list[Cue] = []
    for key, run_iter in groupby(cues, key=normalized):
        run = list(run_iter)
        credit = strip_punctuation(key)
        if (
            "amara.org" in credit
            or re.match(r"(?:subtitles|transcribed|captioned) by(?:\s*:\s*|\s+)\S", credit)
            or re.fullmatch(r"(?:字幕作成|字幕提供)(?:\s*[:：]\s*\S.*)?", credit)
        ):
            continue
        if credit in closings and len(run) >= 2:
            continue
        if len(key) <= 25 and len(run) >= 3:
            if credit == "thank you for watching":
                continue
            run = run[:1]
        for cue in run:
            compact = "".join(cue[0].casefold().split())
            repeated = any(
                4 * len(match[0]) >= 3 * len(compact)
                for width in range(2, min(len(compact) // 4, 12) + 1)
                for match in re.finditer(
                    rf"(.{{{width}}})(?:[、，,.。!?！？…]*\1){{3,}}[、，,.。!?！？…]*", compact
                )
            )
            if not repeated:
                out.append(cue)
    return out


def _segment_indices(starts: list[int], doc: AsrDocument, raw_start: int, raw_end: int) -> tuple[int, ...]:
    found: set[int] = set()
    j = bisect_left(starts, raw_start)
    while j < len(doc.spans) and doc.spans[j].start_ms <= raw_end:
        span = doc.spans[j]
        if span.end_ms <= raw_end:
            found.add(span.segment_index)
        j += 1
    return tuple(sorted(found))


def regroup_whisper_transcription(doc: AsrDocument, pacing: Pacing = "tight") -> list[SpeechCue]:
    """Regroup ASR spans into timed cues with +/-80ms padding bounded by the Whisper segment."""
    if pacing not in ("tight", "sentence"):
        raise ValueError(f"pacing must be 'tight' or 'sentence', got {pacing!r}")
    japanese = doc.language == "ja"
    tight = pacing == "tight"

    # Consecutive spans of one Whisper segment form that segment's unit list.
    segment_units: list[tuple[int, list[Unit]]] = []
    for span in doc.spans:
        unit = (span.text, span.start_ms, span.end_ms)
        if segment_units and segment_units[-1][0] == span.segment_index:
            segment_units[-1][1].append(unit)
        else:
            segment_units.append((span.segment_index, [unit]))

    streams: list[list[Unit]] = []
    stream: list[Unit] = []
    # Keep segment bounds for padding even when a cue spans segments or absorbs a fragment.
    start_bounds: dict[int, int] = {}
    end_bounds: dict[int, int] = {}
    for segment_index, units in segment_units:
        if segment_index < len(doc.segments):
            seg = doc.segments[segment_index]
            seg_start, seg_end = seg.start_ms, seg.end_ms
        else:
            seg_start, seg_end = min(u[1] for u in units), max(u[2] for u in units)
        if stream:
            prev = stream[-1][0]
            first, start, end = units[0]
            if tight:
                span_gap = start - stream[-1][2]
                vad_gap = _max_vad_silence_gap(doc.vad_map, stream[-1][2], start)
                merged_dur = units[-1][2] - stream[0][1]
                merged_len = whisper_length("".join(u[0] for u in (*stream, *units)), japanese)
                seal = (
                    sentence_end(prev, japanese)
                    or (japanese and _ends_ellipsis(prev))
                    or max(span_gap, vad_gap) >= TIGHT_SEGMENT_SEAL_GAP_MS
                    or merged_dur > TIGHT_MAX_MERGE_MS
                    or merged_len > (36 if japanese else 72)
                )
            else:
                seal = sentence_end(prev, japanese) or whisper_pause_seals(stream, units, False)
            if seal:
                streams.append(stream)
                stream = []
            elif (
                not japanese
                and not prev[-1].isspace()
                and not first[0].isspace()
                and (first[0].isalnum() or first[0] in "'\"‘“«‹")
            ):
                units[0] = (" " + first, start, end)
        stream.extend(units)
        seg_floor = max(seg_start, units[0][1] - PADDING_MS)
        for _, start, end in units:
            start_bounds[start] = min(start_bounds.get(start, seg_floor), seg_floor)
            limit = seg_end if seg_end else end + PADDING_MS
            end_bounds[end] = max(end_bounds.get(end, limit), limit)
    streams.append(stream)
    cues: list[Cue] = [
        ("".join(unit[0] for unit in group).strip(), group[0][1], group[-1][2])
        for current in streams
        for group in whisper_groups(current, japanese, pacing)
    ]

    output: list[list] = []  # [text, start, end, raw_start, raw_end]
    prev_raw_end = 0
    for text, raw_start, raw_end in filter_whisper_hallucinations(
        _merge_whisper_fragments(cues, japanese, pacing, doc.vad_map)
    ):
        start = max(start_bounds[raw_start], raw_start - PADDING_MS)
        end = min(end_bounds[raw_end], raw_end + PADDING_MS)
        if tight and raw_end - raw_start <= TIGHT_HARD_MAX_MS:
            start = max(start, raw_end - TIGHT_HARD_MAX_MS)
            end = min(end, start + TIGHT_HARD_MAX_MS)
        if japanese:
            speech = text.lstrip(JA_CLOSING_PUNCTUATION).lstrip()
            if speech != text and output:
                output[-1][0] += text[: len(text) - len(speech)].rstrip()
            if not speech:
                continue
            text = speech
        if output and start < output[-1][2]:
            prev_start, prev_end = output[-1][1], output[-1][2]
            boundary = (start + prev_end) // 2
            if prev_raw_end <= raw_start:
                boundary = min(raw_start, max(prev_raw_end, boundary))
            start = max(start, prev_start + 1, min(end - 1, boundary))
            output[-1][2] = min(start, prev_end)
        output.append([text, start, max(start + 1, end), raw_start, raw_end])
        prev_raw_end = raw_end

    starts = [span.start_ms for span in doc.spans]
    return [
        SpeechCue(text, start, end, _segment_indices(starts, doc, raw_start, raw_end))
        for text, start, end, raw_start, raw_end in output
    ]


# ---------------------------------------------------------------------------
# Source units
# ---------------------------------------------------------------------------


def _unit_id(index: int) -> str:
    return f"u-{index + 1:06d}"


def build_tight_source_units(
    cues: Sequence[SpeechCue], language: Literal["ja", "en"]
) -> tuple[tuple[SourceUnit, ...], tuple[int, ...]]:
    """Wrap tight cues as ``SourceUnit`` rows (no anchors, no document-level pause anchors)."""
    units = tuple(
        SourceUnit(
            id=_unit_id(i),
            index=i,
            start_ms=cue.start_ms,
            end_ms=cue.end_ms,
            text=cue.text,
            language=language,
            mode="tight",
            source_segment_indices=cue.source_segment_indices,
        )
        for i, cue in enumerate(cues)
    )
    return units, ()


def build_sentence_segments(
    cues: Sequence[SpeechCue], language: Literal["ja", "en"]
) -> tuple[tuple[SourceUnit, ...], tuple[int, ...]]:
    """Merge cues into sentences (<=10000ms, <=65 chars) and keep boundary pause anchors."""
    japanese = language == "ja"
    units: list[SourceUnit] = []

    def join(parts: Sequence[SpeechCue]) -> str:
        text = parts[0].text
        for part in parts[1:]:
            text = join_whisper_text(text, part.text, japanese)
        return text

    def fits(parts: Sequence[SpeechCue]) -> bool:
        return (
            parts[-1].end_ms - parts[0].start_ms <= SENTENCE_MAX_MS
            and whisper_length(join(parts), True) <= SENTENCE_MAX_CHARS
        )

    def seal(parts: Sequence[SpeechCue]) -> None:
        text = join(parts)
        total = max(1, whisper_length(text, True))
        consumed = 0
        anchors: list[PauseAnchor] = []
        for left, right in zip(parts, parts[1:]):
            consumed += whisper_length(left.text, True)
            ratio = consumed / total
            if 0.0 < ratio < 1.0:
                anchors.append(
                    PauseAnchor(
                        t_ms=(left.end_ms + right.start_ms) // 2,
                        char_ratio=ratio,
                        gap_ms=max(0, right.start_ms - left.end_ms),
                    )
                )
        index = len(units)
        units.append(
            SourceUnit(
                id=_unit_id(index),
                index=index,
                start_ms=parts[0].start_ms,
                end_ms=parts[-1].end_ms,
                text=text,
                language=language,
                mode="sentence",
                anchors=tuple(anchors),
                source_segment_indices=tuple(
                    sorted({i for part in parts for i in part.source_segment_indices})
                ),
            )
        )

    buffer: list[SpeechCue] = []
    for cue in cues:
        if buffer:
            prev = buffer[-1]
            if (
                sentence_end(prev.text, True)
                or (not japanese and sentence_end(prev.text, False))
                or cue.start_ms - prev.end_ms >= SENTENCE_SEAL_GAP_MS
            ):
                seal(buffer)
                buffer = []
            elif not fits(buffer + [cue]):
                cut = len(buffer)
                for i in range(cut - 1, 0, -1):
                    left, right = buffer[i - 1 : i + 1]
                    natural = (
                        left.text.rstrip(CLOSING_QUOTES).rstrip().endswith(("、", "，", ","))
                        or right.start_ms - left.end_ms >= 350
                    )
                    if (
                        natural
                        and whisper_length(strip_punctuation(join(buffer[:i])), True) >= 6
                        and not (japanese and japanese_verb_tail(join(buffer[i:])))
                        and fits(buffer[i:] + [cue])
                    ):
                        cut = i
                        break
                seal(buffer[:cut])
                buffer = buffer[cut:]
        buffer.append(cue)
    if buffer:
        seal(buffer)

    anchors_ms = tuple(sorted({a.t_ms for unit in units for a in unit.anchors}))
    return tuple(units), anchors_ms


def segment_asr_document(
    doc: AsrDocument, mode: Pacing = "tight"
) -> tuple[tuple[SourceUnit, ...], tuple[int, ...]]:
    """L2 entry point: regroup an ASR document and return ``(units, pause_anchors_ms)``."""
    cues = regroup_whisper_transcription(doc, mode)
    if mode == "tight":
        return build_tight_source_units(cues, doc.language)
    return build_sentence_segments(cues, doc.language)
