"""Translation prompt construction, response parsing and quality checks (pure functions)."""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from subja.core.glossary import format_glossary_section
from subja.schema import SourceUnit, TranslatedUnit

PROMPT_VERSIONS = {"en": "v3", "ja": "v5"}
CONTEXT_PREVIOUS_COUNT = 3

ENGLISH_WORD = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{3,}(?![A-Za-z0-9])")
STANDARD_ACRONYMS = frozenset(
    (
        "BGM PV OP ED CV RPG JRPG ARPG SRPG FPS TPS DLC AI VR AR PC PS4 PS5 HD FHD UHD 4K TV OVA OAD "
        "BD DVD CG CGI 3D 2D NPC BOSS HP MP EXP UI UX OST SE MV CM SNS WEB URL VIP MVP VS OK NG PRO MAX "
        "MOD MODS STEAM SWITCH XBOX BETA ALPHA DEMO PLAYSTATION MMO PVP PVE HDR DLSS FSR YOUTUBE DISCORD TWITTER "
        "IOS ANDROID WINDOWS MAC LINUX CPU GPU RAM SSD USB HDMI ONLINE OFFLINE UPDATE PATCH MODE MAP RANK BUILD "
        "COMBO SKILL QUEST ITEM EVENT SEASON PASS SERVER"
    )
    .lower()
    .split()
)


class TranslationParseError(ValueError):
    """Raised when a model response is not a valid 1:1 batch translation."""


# ---------------------------------------------------------------------------
# Input preparation and prompts
# ---------------------------------------------------------------------------


def collapse_repeats(text: str) -> str:
    """Fold a 12-240 character phrase repeated 3+ times into a single occurrence."""
    return re.sub(r"(.{12,240}?)(?:\1){2,}", r"\1", text)


def prepare_translation_items(texts: Sequence[str], start: int = 0) -> list[dict[str, Any]]:
    """Build ``{index, text}`` items with repeat folding applied (``index`` starts at ``start``)."""
    return [{"index": i, "text": collapse_repeats(text)} for i, text in enumerate(texts, start)]


def build_system_prompt(language: str, glossary: Sequence[Mapping[str, str]] | None = None) -> str:
    """System prompt for the batch translator (JA v5 / EN v3)."""
    if language not in ("ja", "en"):
        raise ValueError(f"language must be 'ja' or 'en', got {language!r}")
    if language == "ja":
        system = (
            "将日语游戏和动漫解说字幕译成简洁自然的简体中文。"
            "context_previous 仅用于保持上下文连贯，逐条翻译 items，并严格遵守提供的只读术语表。"
            "根据原文和术语表忠实翻译人名、角色名和片假名专名，严禁凭印象换成同一作品系列的其他角色。"
            "译文与原字幕时间轴严格一一对应。仅当同一个词被拆成两条相邻字幕时，才可拼接词根。"
            "严禁把下一条的副词、谓语或分句挪到本条。除本条原文、术语表和标准缩写中的英文外，严禁夹杂英文。"
            '只返回 JSON 对象 {"translations": [{"index": 0, "text": "简体中文"}]}。'
            "保留每个原始索引，每个索引只对应一条非空译文。"
            "口语停顿请优先使用自然的中文逗号、句号断句，避免用连续空格代替标点。"
            "遇到真实存在的影视、动画、游戏、漫画作品名或人名时，优先使用中文通行正式译名，"
            "避免生硬音译（若提供了术语表，仍须严格遵循术语表且严禁串换同系列其他角色名）。"
        )
        heading = "只读术语表"
    else:
        system = (
            "Translate English gaming and anime commentary subtitles into concise, natural Simplified Chinese. "
            "Use context_previous for continuity only. Translate every item in items. Strictly follow the read-only glossary. "
            "Translate person and character names, including katakana names, faithfully from the source and glossary. "
            "Never substitute another character from the same franchise based on prior knowledge. "
            "Preserve 1-to-1 timeline alignment. Only join a word root if a single source word is split across adjacent cues. "
            "Never pull adverbs, predicates, or clauses from a following item into the current item. "
            "Use English words only if they appear in the corresponding source item or glossary, or are standard acronyms. "
            'Return only a JSON object of the form {"translations": [{"index": 0, "text": "简体中文"}]}, '
            "with exactly one non-empty translation for each input index. Preserve the indices. "
            "Use natural Chinese commas and periods for spoken pauses rather than replacing punctuation with spaces. "
            "For real-world films, anime, games, manga titles, or person names, prefer the established official "
            "Simplified Chinese title/name instead of literal transliteration (always strictly following any provided "
            "glossary without substituting other characters from the same franchise). "
        )
        heading = "Read-only glossary"
    return system + format_glossary_section(glossary, heading)


def build_retry_system_prompt(glossary: Sequence[Mapping[str, str]] | None = None) -> str:
    """System prompt for the stray-English clean retranslation (no previous draft is shown)."""
    system = (
        "将每条日语字幕直接翻译为纯正简体中文，只允许使用中文汉字、数字与中文标点"
        "（原文和术语表中的专名及标准缩写除外），严禁输出任何多余英文字母。"
        "严格遵守只读术语表，保留原始索引。"
        '只返回 JSON 对象 {"translations": [{"index": 0, "text": "简体中文"}]}。'
    )
    return system + format_glossary_section(glossary, "只读术语表")


def build_batch_messages(
    system: str,
    source_texts: Sequence[str],
    translated_texts: Sequence[str],
    batch: Sequence[Mapping[str, Any]],
) -> list[dict[str, str]]:
    """Chat messages for one batch, with up to 3 preceding (source, translation) pairs as context."""
    if not batch:
        raise ValueError("batch must not be empty")
    start = batch[0]["index"]
    context = [
        {"source_text": source_texts[i], "translated_text": translated_texts[i]}
        for i in range(max(0, start - CONTEXT_PREVIOUS_COUNT), start)
        if i < len(translated_texts) and i < len(source_texts)
    ]
    prompt = {"context_previous": context, "items": list(batch)}
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
    ]


# ---------------------------------------------------------------------------
# Response parsing
# ---------------------------------------------------------------------------


def strip_think_blocks(content: str) -> str:
    return re.sub(r"<think>.*?</think>", "", content, flags=re.I | re.S)


def strip_json_fence(content: str) -> str:
    content = content.strip()
    fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", content, flags=re.I | re.S)
    return fence[1] if fence else content


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise TranslationParseError(f"duplicate JSON key {key!r}")
        out[key] = value
    return out


def _reject_constant(token: str) -> Any:
    raise TranslationParseError(f"non-finite JSON constant {token!r}")


def parse_batch_translations(
    content: str,
    indices: Collection[int],
    *,
    allow_list: bool = False,
) -> dict[int, str]:
    """Parse a model reply into ``{index: text}`` requiring exactly the requested indices."""
    expected = set(indices)
    try:
        cleaned = strip_json_fence(strip_think_blocks(content))
        parsed = json.loads(
            cleaned, object_pairs_hook=_reject_duplicates, parse_constant=_reject_constant
        )
        items = parsed if allow_list else None
        if isinstance(parsed, dict):
            items = parsed.get("translations")
        if not isinstance(items, list) or len(items) != len(expected):
            raise TranslationParseError("translations must be a list matching the requested items")
        translations: dict[int, str] = {}
        for item in items:
            index, text = item["index"], item["text"]
            if (
                type(index) is not int
                or index in translations
                or not isinstance(text, str)
                or not text.strip()
            ):
                raise TranslationParseError("invalid or duplicate translation entry")
            translations[index] = text.strip()
    except TranslationParseError:
        raise
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise TranslationParseError(f"invalid translation JSON: {type(exc).__name__}") from None
    if translations.keys() != expected:
        raise TranslationParseError("translation indices do not match the requested batch")
    return translations


# ---------------------------------------------------------------------------
# Stray English detection
# ---------------------------------------------------------------------------


def find_stray_english_words(
    source_items: Sequence[Mapping[str, Any]],
    translated_map: Mapping[int, str],
    glossary: Sequence[Mapping[str, str]] | None,
) -> dict[int, list[str]]:
    """Return English words in translations that are neither acronyms, glossary nor in the source."""
    glossary_words = {
        word.lower()
        for item in glossary or ()
        for key in ("src", "dst")
        for word in ENGLISH_WORD.findall(item[key])
    }
    allowed = STANDARD_ACRONYMS | glossary_words
    stray: dict[int, list[str]] = {}
    for item in source_items:
        index = item["index"]
        source_words = {word.lower() for word in ENGLISH_WORD.findall(item["text"])}
        words = {word.lower() for word in ENGLISH_WORD.findall(translated_map[index])} - allowed - source_words
        if words:
            stray[index] = sorted(words)
    return stray


# ---------------------------------------------------------------------------
# Numbers
# ---------------------------------------------------------------------------

_ROMAN_VALUES = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7, "VIII": 8, "IX": 9, "X": 10}
_ROMAN_PATTERN = "|".join(sorted(_ROMAN_VALUES, key=len, reverse=True))
_CN_DIGITS = "零一二三四五六七八九"


def numeric_tokens(text: str) -> list[str]:
    tokens = re.findall(r"[+-]?\d+(?:[.,]\d+)*%?", unicodedata.normalize("NFKC", text))
    return [
        t.replace(",", "") if re.fullmatch(r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?%?", t) else t
        for t in tokens
    ]


def normalize_numbers(text: str, *, title_numerals: Sequence[str] = ()) -> list[str]:
    """Numeric tokens after folding equivalent spellings.

    Folds ``AAA`` -> ``3A``, Chinese two-digit numbers (``二十五`` -> ``25``) before common
    counters or punctuation, and a trailing Roman numeral after any title in ``title_numerals``.
    """
    if title_numerals:
        titles = "|".join(re.escape(t) for t in title_numerals)
        text = re.sub(
            rf"({titles})\s*({_ROMAN_PATTERN})(?![A-Za-z0-9])",
            lambda m: f"{m[1]} {_ROMAN_VALUES[m[2].upper()]}",
            text,
            flags=re.I,
        )
    text = re.sub(r"(?<![A-Za-z0-9])AAA(?![A-Za-z0-9])", "3A", text, flags=re.I)

    def convert(match: re.Match[str]) -> str:
        left, _, right = match[0].partition("十")
        return str((_CN_DIGITS.index(left) if left else 1) * 10 + (_CN_DIGITS.index(right) if right else 0))

    text = re.sub(
        r"(?<![\d零一二三四五六七八九十百千万])[一二三四五六七八九]?十[一二三四五六七八九]?"
        r"(?=\s*(?:[本个個支把款级級层層次秒分钟分時年月日位人条條]|[，。！？、,.!?]|$))",
        convert,
        text,
    )
    return numeric_tokens(text)


# ---------------------------------------------------------------------------
# Translation QC
# ---------------------------------------------------------------------------

NON_BLOCKING_QC_CODES = frozenset({"SOURCE_CONTINUATION", "ASR_LONG_GAP_OR_STRETCH"})


@dataclass(frozen=True, slots=True)
class QcRules:
    min_translation_ratio: float = 0.2
    long_gap_ms: int = 8000
    long_cue_ms: int = 10000
    duration_slack_ms: int = 50


@dataclass(frozen=True, slots=True)
class QcIssue:
    code: str
    id: str | None = None
    range: str | None = None

    def to_dict(self) -> dict[str, str | None]:
        out: dict[str, str | None] = {"code": self.code, "id": self.id}
        if self.range is not None:
            out["range"] = self.range
        return out


@dataclass(frozen=True, slots=True)
class QcReport:
    status: str  # PASS | PASS_WITH_WARNINGS | NEEDS_ATTENTION
    issues: tuple[QcIssue, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "issues": [issue.to_dict() for issue in self.issues],
            "semantic_completeness": "NOT_PROVEN_BY_HEURISTICS",
        }


def _mmss(ms: int) -> str:
    seconds = max(0, int(ms)) // 1000
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def translation_qc(
    sources: Sequence[SourceUnit],
    translations: Sequence[TranslatedUnit],
    duration_ms: int,
    language: str,
    rules: QcRules = QcRules(),
    *,
    title_numerals: Sequence[str] = (),
) -> QcReport:
    """Structural and heuristic checks on translated units against their source units."""
    issues: list[QcIssue] = []
    if [s.id for s in sources] != [t.id for t in translations]:
        issues.append(QcIssue("SEGMENT_MAPPING"))

    seen_ids: set[str] = set()
    last_end = 0
    previous_text: str | None = None
    prev_end: int | None = None
    for i, row in enumerate(translations):
        def flag(code: str, range_: str | None = None, row_id: str = row.id) -> None:
            issues.append(QcIssue(code, row_id, range_))

        text = row.text
        if "\n\n" in text:
            flag("BLANK_LINE_IN_CUE")
        if row.id in seen_ids:
            flag("DUPLICATE_ID")
        seen_ids.add(row.id)

        valid_time = (
            type(row.start_ms) is int and type(row.end_ms) is int and 0 <= row.start_ms < row.end_ms
        )
        if not valid_time:
            flag("TIMESTAMP")
            prev_end = None
            continue
        if duration_ms > 0 and row.end_ms > duration_ms + rules.duration_slack_ms:
            flag("BEYOND_DURATION")
        if row.start_ms < last_end:
            flag("OVERLAP_OR_ORDER")
        if not text.strip():
            flag("EMPTY_TEXT")
        if previous_text is not None and text == previous_text:
            flag("DUPLICATE_TEXT")
        if "\ufffd" in text or any(ord(c) < 32 and c != "\n" for c in text):
            flag("ENCODING_OR_CONTROL")

        source = sources[i] if i < len(sources) and sources[i].id == row.id else None
        if text.rstrip().endswith(("...", "…")):
            original = source.text.rstrip().rstrip("”」』\"）)") if source else None
            if original is not None and (
                not original.endswith((".", "!", "?", "。", "！", "？")) or original.endswith("...")
            ):
                flag("SOURCE_CONTINUATION")
            else:
                flag("POSSIBLE_TRUNCATION")
        if source is not None:
            if (row.start_ms, row.end_ms) != (source.start_ms, source.end_ms):
                flag("TRANSLATION_TIMING")
            if numeric_tokens(text) != numeric_tokens(source.text) and normalize_numbers(
                text, title_numerals=title_numerals
            ) != normalize_numbers(source.text, title_numerals=title_numerals):
                flag("NUMBER_MISMATCH")
            if len(text) < len(source.text) * rules.min_translation_ratio:
                flag("TRANSLATION_OMISSION")

        if prev_end is not None and row.start_ms - prev_end > rules.long_gap_ms:
            flag("ASR_LONG_GAP_OR_STRETCH", f"{_mmss(prev_end)}-{_mmss(row.start_ms)}")
        if row.end_ms - row.start_ms > rules.long_cue_ms:
            flag("ASR_LONG_GAP_OR_STRETCH", f"{_mmss(row.start_ms)}-{_mmss(row.end_ms)}")
        prev_end = row.end_ms
        last_end = row.end_ms
        previous_text = text

        kana = len(re.findall(r"[ぁ-ゖァ-ヺ]", text))
        han = len(re.findall(r"[㐀-鿿]", text))
        original_text = source.text if source else ""
        if language == "ja" and kana and (kana * 2 >= kana + han or text.strip() == original_text.strip()):
            flag("JAPANESE_SOURCE_REMAINS")
        if re.match(r"^\s*(?:原句|原文|译文|翻译)\s*[:：]", text):
            flag("TRANSLATION_WRAPPER")

    if not issues:
        status = "PASS"
    elif any(issue.code not in NON_BLOCKING_QC_CODES for issue in issues):
        status = "NEEDS_ATTENTION"
    else:
        status = "PASS_WITH_WARNINGS"
    return QcReport(status=status, issues=tuple(issues))
