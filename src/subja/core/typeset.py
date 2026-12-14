"""Chinese subtitle post-processing, delimiter-safe rebalancing, and balanced line wrapping.

Pure functions only: operates on export views (``DisplayCue``) and never mutates
L3 ``TranslatedUnit`` cache records.
"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from itertools import accumulate
from typing import Any, Literal

from subja.core.segment import strip_punctuation
from subja.core.timeline import CLOSING_QUOTES, NO_END, NO_START
from subja.schema import PauseAnchor, TranslatedUnit

DEFAULT_MAX_CHARS_PER_LINE = 20
DEFAULT_MAX_LINES = 2
DEFAULT_SENTENCE_MAX_CUE_CHARS = 26
DEFAULT_TIGHT_MAX_CUE_CHARS = 40
REBALANCE_MAX_GAP_MS = 250
REBALANCE_MAX_SHIFT_MS = 1000

# 258-entry Japanese/Traditional variant to Simplified Chinese export-view table.
CJK_VARIANT_TO_SIMPLIFIED = str.maketrans({
    "鎧": "铠", "剣": "剑", "劍": "剑", "槍": "枪", "獨": "独", "竜": "龙", "龍": "龙",
    "撃": "击", "獣": "兽", "戦": "战", "闘": "斗", "備": "备", "発": "发", "売": "卖",
    "変": "变", "実": "实", "験": "验", "対": "对", "関": "关", "経": "经", "続": "续",
    "選": "选", "択": "择", "気": "气", "薬": "药", "術": "术", "敵": "敌", "無": "无",
    "弾": "弹", "導": "导", "強": "强", "楽": "乐", "悪": "恶", "広": "广", "転": "转",
    "軽": "轻", "鉄": "铁", "銀": "银", "鋼": "钢", "錬": "炼", "鍛": "锻", "鉱": "矿",
    "鍵": "键", "鎖": "锁", "護": "护", "証": "证", "評": "评", "説": "说", "調": "调",
    "論": "论", "試": "试", "設": "设", "計": "计", "記": "记", "訳": "译", "認": "认",
    "識": "识", "議": "议", "講": "讲", "謝": "谢", "購": "购", "賞": "赏", "贈": "赠",
    "費": "费", "資": "资", "質": "质", "買": "买", "猟": "猎", "獲": "获", "現": "现",
    "環": "环", "産": "产", "異": "异", "監": "监", "盤": "盘", "砕": "碎", "確": "确",
    "種": "种", "積": "积", "節": "节", "築": "筑", "簡": "简", "組": "组", "結": "结",
    "統": "统", "絵": "绘", "絶": "绝", "継": "继", "維": "维", "総": "总", "緑": "绿",
    "線": "线", "編": "编", "練": "练", "織": "织", "義": "义", "習": "习", "聞": "闻",
    "聴": "听", "職": "职", "脳": "脑", "艦": "舰", "芸": "艺", "華": "华", "葉": "叶",
    "蔵": "藏", "衛": "卫", "衝": "冲", "襲": "袭", "裏": "里", "補": "补", "製": "制",
    "複": "复", "見": "见", "規": "规", "視": "视", "覚": "觉", "覧": "览", "親": "亲",
    "観": "观", "連": "连", "進": "进", "遅": "迟", "遊": "游", "運": "运", "過": "过",
    "達": "达", "違": "违", "遠": "远", "適": "适", "遺": "遗", "還": "还", "長": "长",
    "門": "门", "閉": "闭", "開": "开", "間": "间", "陣": "阵", "陰": "阴", "陸": "陆",
    "険": "险", "陽": "阳", "隊": "队", "階": "阶", "際": "际", "隠": "隐", "隣": "邻",
    "雑": "杂", "離": "离", "難": "难", "雲": "云", "電": "电", "霊": "灵", "霧": "雾",
    "響": "响", "頂": "顶", "項": "项", "順": "顺", "預": "预", "領": "领", "頭": "头",
    "頻": "频", "頼": "赖", "題": "题", "額": "额", "顔": "颜", "願": "愿", "類": "类",
    "顧": "顾", "風": "风", "飛": "飞", "飯": "饭", "飲": "饮", "飾": "饰", "養": "养",
    "館": "馆", "馬": "马", "駆": "驱", "騎": "骑", "驚": "惊", "髪": "发", "魚": "鱼",
    "鮮": "鲜", "鳥": "鸟", "鳴": "鸣", "鶏": "鸡", "麗": "丽", "麺": "面", "黒": "黑",
    "齢": "龄", "亀": "龟", "語": "语", "話": "话", "書": "书", "読": "读", "動": "动",
    "車": "车", "輪": "轮", "銃": "铳", "録": "录", "鏡": "镜", "鐘": "钟", "専": "专",
    "伝": "传", "優": "优", "傷": "伤", "個": "个", "単": "单", "図": "图", "団": "团",
    "囲": "围", "圧": "压", "堅": "坚", "報": "报", "場": "场", "壊": "坏", "夢": "梦",
    "奪": "夺", "層": "层", "島": "岛", "帯": "带", "師": "师", "応": "应", "廃": "废",
    "従": "从", "復": "复", "態": "态", "慣": "惯", "拡": "扩", "挙": "举", "換": "换",
    "損": "损", "機": "机", "殺": "杀", "権": "权", "極": "极", "様": "样", "構": "构",
    "標": "标", "樹": "树", "橋": "桥", "検": "检", "歩": "步", "歯": "齿", "歴": "历",
    "決": "决", "沢": "泽", "済": "济", "減": "减", "測": "测", "準": "准", "滅": "灭",
    "満": "满", "漢": "汉", "焼": "烧", "熱": "热", "愛": "爱", "為": "为",
})

ZH_DEPENDENT_TAILS = (
    "的", "了", "着", "过", "地", "得", "存在", "时候", "的事", "的话", "之中", "之后", "之前", "那样",
)
ZH_DANGLING_WORDS = (
    "为", "把", "被", "在", "从", "对", "与", "和", "及", "以及", "关于", "作为", "以",
)
ZH_FORWARD_TAILS = (
    "但是", "不过", "因为", "所以", "如果", "虽然", "而且", "并且", "首先", "然后", "接着",
    "的", "地", "得", "了", "着", "把", "被", "将", "在", "从", "向", "对", "与", "和", "跟",
    "及", "以", "而", "但",
)
ZH_NO_CUE_START = NO_START | frozenset("的了着地得吗呢吧啊")
ZH_PHRASE_STARTS = (
    "但是", "不过", "而且", "所以", "因此", "因为", "如果", "虽然", "同时", "然后", "接着",
    "另外", "此外", "或者", "以及", "并且", "只是", "其实", "也就是说", "换句话说",
    "甚至", "不仅", "另一方面",
)
ZH_PAUSE_PUNCTUATION = ("，", "、", "——")
ZH_SENTENCE_END = ("。", "！", "？")
_ZH_ALL_SENTENCE_END = ("。", "！", "？", "!", "?")
_ZH_MODAL_ENDINGS = tuple("吧啊呢嘛啦哦呀哟")
PAIRED_DELIMITERS: dict[str, str] = dict(zip("《「『“（(", "》」』”）)"))
_PAIRED_CLOSERS = frozenset(PAIRED_DELIMITERS.values())
ZH_PAUSE_NEIGHBOR = re.compile(r"[\u3400-\u9fff《「『“（，。！？；、：》」』”）]")

ZH_PUNCTUATED_LEAD_INS = (
    "前作", "续作", "不过", "但是", "然后", "所以", "而且", "因为", "其实", "另外", "同时",
    "于是", "接着", "其中", "比如", "例如", "虽然", "如果", "或者",
)
ZH_SPOKEN_LEAD_INS = (
    "但", "但是", "然后", "所以", "而且", "不过", "因为", "其实", "真的是", "确实",
    "虽然", "如果", "或者", "于是", "另外", "同时", "其中",
)
ZH_CLAUSE_STARTS = (
    "但", "不过", "所以", "因为", "而且", "然后", "其实", "另外", "同时", "或者",
    "虽然", "如果", "怎么", "那么",
)
ZH_SUBJECT_PREDICATES = (
    "已经", "觉得", "看", "想", "感觉", "大概", "就", "也", "都", "还",
    "会", "能", "要", "在", "是", "没", "不", "挺", "很", "真",
)
ZH_NUMBER_UNITS = re.compile(r"百分点|小时|分钟|日元|美元|[亿万千百%年月天周秒遍次个部集话名位元]")
ZH_HEAD_BOUNDARY = re.compile(
    rf"(?:(?!(?<=\d)[.,:](?=\d))[，。！？、；：,.!?;:])+[{re.escape(CLOSING_QUOTES)}]*|\s+"
)


@dataclass(frozen=True, slots=True)
class DisplayCue:
    """Export-view subtitle cue derived from L3 translations without mutating L3 cache."""

    id: str
    start_ms: int
    end_ms: int
    text: str
    source_text: str = ""


def normalize_cjk_variant_chars(text: str) -> str:
    """Normalize Japanese/Traditional CJK variants into Simplified Chinese (export view only)."""
    return text.translate(CJK_VARIANT_TO_SIMPLIFIED)


# ---------------------------------------------------------------------------
# Kinsoku layout helpers (Unicode code point aware)
# ---------------------------------------------------------------------------


def layout_units(text: str) -> list[str]:
    """Keep combining marks, variation selectors, ZWJ sequences, and ASCII words together."""
    result: list[str] = []
    for ch in text:
        attach = (
            bool(unicodedata.combining(ch))
            or unicodedata.category(ch) in ("Mn", "Mc", "Me")
            or ch == "\u200d"
            or (bool(result) and result[-1].endswith("\u200d"))
            or 0x1F3FB <= ord(ch) <= 0x1F3FF
        )
        if result and (
            attach
            or (ch.isascii() and ch.isalnum() and result[-1].isascii() and result[-1].isalnum())
        ):
            result[-1] += ch
        else:
            result.append(ch)
    return result


def layout_wrap(text: str, limit: int) -> list[str] | None:
    """Dynamic programming wrap enforcing conservative kinsoku boundaries."""
    tokens = layout_units(text)
    n = len(tokens)
    scores: dict[int, int] = {n: 0}
    next_break: dict[int, int] = {}
    for i in range(n - 1, -1, -1):
        width = 0
        for j in range(i + 1, n + 1):
            width += len(tokens[j - 1])
            if width > limit:
                break
            if j < n and (tokens[j][0] in NO_START or tokens[j - 1][-1] in NO_END):
                continue
            if j not in scores:
                continue
            score = (
                10000
                + (limit - width) ** 2
                + scores[j]
                - (100 if tokens[j - 1][-1] in "。！？、" else 0)
            )
            if i not in scores or score < scores[i]:
                scores[i] = score
                next_break[i] = j
    if 0 not in scores:
        return None
    lines: list[str] = []
    i = 0
    while i < n:
        j = next_break[i]
        lines.append("".join(tokens[i:j]))
        i = j
    return lines


# ---------------------------------------------------------------------------
# Paired delimiters and Chinese split predicates
# ---------------------------------------------------------------------------


def chinese_dependent_tail(text: str) -> bool:
    return text.startswith(ZH_DEPENDENT_TAILS) and len(strip_punctuation(text)) <= 6


def _paired_protected_indices(text: str, max_span_len: int | None = None) -> set[int]:
    openings: list[tuple[str, int]] = []
    protected: set[int] = set()
    for close, char in enumerate(text):
        if char in PAIRED_DELIMITERS:
            openings.append((PAIRED_DELIMITERS[char], close))
        elif char in _PAIRED_CLOSERS:
            for index in range(len(openings) - 1, -1, -1):
                expected, start = openings[index]
                if char == expected:
                    openings.pop(index)
                    if max_span_len is None or close - start + 1 <= max_span_len:
                        protected.update(range(start + 1, close + 1))
                    break
    return protected


def _balanced_chinese_delimiters(text: str) -> bool:
    pending: list[str] = []
    for char in text:
        if char in PAIRED_DELIMITERS:
            pending.append(PAIRED_DELIMITERS[char])
        elif char in _PAIRED_CLOSERS and (not pending or pending.pop() != char):
            return False
    return not pending


def chinese_split_points(
    text: str,
    max_word_chars: int | None = None,
    *,
    max_paired_chars: int | None = None,
) -> Iterator[tuple[int, str, str]]:
    """Yield legal cue boundaries while preserving matched pairs and wrappable words."""
    protected = _paired_protected_indices(text, max_paired_chars)
    units = layout_units(text)
    if max_word_chars is not None:
        units = [
            piece
            for unit in units
            for piece in (
                unit
                if len(unit) > max_word_chars and unit.isascii() and unit.isalnum()
                else [unit]
            )
        ]
    offset = 0
    for unit in units[:-1]:
        offset += len(unit)
        if offset in protected:
            continue
        left, right = text[:offset].rstrip(), text[offset:].lstrip()
        if (
            left
            and right
            and right[0] not in ZH_NO_CUE_START
            and left[-1] not in NO_END
            and not left.endswith(ZH_DANGLING_WORDS)
            and (left[-1], right[0]) != ("—", "—")
            and not chinese_dependent_tail(right)
        ):
            yield offset, left, right


# ---------------------------------------------------------------------------
# Balanced two-line wrapping
# ---------------------------------------------------------------------------


def _wrap_balanced_two_lines(text: str, max_chars: int = DEFAULT_MAX_CHARS_PER_LINE) -> list[str] | None:
    if len(text) <= max_chars:
        return [text]
    if len(text) > 2 * max_chars:
        return None

    no_start = NO_START | frozenset("，。！？；、：,.!?;:" + CLOSING_QUOTES)
    no_end = NO_END | frozenset('([{"\'')
    starters = (
        "但是", "不过", "所以", "因为", "而且", "然后", "因此", "同时", "并且", "比如", "例如", "虽然",
        "如果", "只要", "只有", "就是", "而是", "还是", "或者", "以及", "对于", "关于", "作为", "通过",
        "这一点", "那一点", "这一", "那一", "一点", "一下子", "其实", "只是", "甚至", "不仅",
        "另外", "此外", "另一方面", "也就是说", "换句话说",
    )
    protected = {
        idx
        for match in re.finditer(r"[A-Za-z0-9]+(?:[-/][A-Za-z0-9]+)+|[这那]一点|排行榜", text)
        for idx in range(match.start() + 1, match.end())
    }
    protected.update(_paired_protected_indices(text, max_chars))
    best_score: tuple[int, bool, bool, int, int] | None = None
    best_lines: list[str] | None = None
    idx = 0
    for unit in layout_units(text)[:-1]:
        idx += len(unit)
        if idx in protected:
            continue
        left, right = text[:idx].strip(), text[idx:].strip()
        if not (0 < len(left) <= max_chars and 0 < len(right) <= max_chars):
            continue
        if left[-1] in no_end or right[0] in no_start:
            continue
        if left.endswith("—") and right.startswith("—"):
            continue

        ending = left.rstrip(CLOSING_QUOTES)
        balance = abs(len(left) - len(right))
        if ending.endswith(ZH_SENTENCE_END):
            tier = 0
        elif ending.endswith(("；", *ZH_PAUSE_PUNCTUATION)) or right.startswith("——"):
            tier = 1
        elif ending.endswith("："):
            tier = 2
        else:
            tier = 4
        tiny = min(len(strip_punctuation(left)), len(strip_punctuation(right))) < 4
        if tier < 3:
            score = (tier, False, tiny, 0, balance)
        elif (
            not tiny
            and (text[idx - 1].isspace() or text[idx].isspace())
            and ZH_PAUSE_NEIGHBOR.search(left[-1] + right[0])
        ):
            score = (3, False, False, 0, balance)
        else:
            if (
                right[0] in "上中下里内外的得地了着过们吗吧呢啊呀"
                or left[-1] in "得地很挺太超最但而并且我你他她它"
            ):
                continue
            subtier = 0 if right.startswith(starters) else 1 if left[-1] in "的了着过" else 2
            score = (
                tier,
                left.endswith(ZH_DANGLING_WORDS),
                min(len(left), len(right)) <= 4,
                subtier,
                balance,
            )
        if best_score is None or score < best_score:
            best_score, best_lines = score, [left, right]
    return best_lines


def _wrap_chinese_lines(text: str, limit: int, *, hard: bool = False) -> list[str] | None:
    """Use kinsoku DP layout, keeping short matched pairs together in fallback."""
    lines = layout_wrap(text, limit)
    protected = _paired_protected_indices(text, limit)
    if lines is not None and not protected.intersection(accumulate(map(len, lines))):
        return [line.strip() for line in lines if line.strip()] if len(lines) > 1 else lines
    if not hard and not protected:
        return None

    tokens: list[str] = []
    offset = 0
    for token in layout_units(text):
        if offset in protected and tokens:
            tokens[-1] += token
        else:
            tokens.append(token)
        offset += len(token)
    wrapped: list[str] = []
    line = ""
    for token in tokens:
        if line and len(line) + len(token) > limit:
            wrapped.append(line)
            line = ""
        if len(token) <= limit:
            line += token
        else:
            pieces = [token[i : i + limit] for i in range(0, len(token), limit)]
            wrapped.extend(pieces[:-1])
            line = pieces[-1]
    if line:
        wrapped.append(line)
    return [item.strip() for item in wrapped if item.strip()] if len(wrapped) > 1 else wrapped


def wrap_chinese_cue(
    text: str,
    max_chars_per_line: int = DEFAULT_MAX_CHARS_PER_LINE,
    max_lines: int = DEFAULT_MAX_LINES,
    *,
    hard: bool = False,
) -> str | None:
    lines = _wrap_balanced_two_lines(text, max_chars_per_line) if max_lines == 2 else None
    if lines is None:
        lines = _wrap_chinese_lines(text, max_chars_per_line, hard=hard)
    return "\n".join(lines) if lines and len(lines) <= max_lines else None


# ---------------------------------------------------------------------------
# Bad break rebalancing across adjacent cues
# ---------------------------------------------------------------------------


def _chinese_forward_shift(left: str, protected: set[int]) -> tuple[str, str] | None:
    for pattern, max_tail, endings in (
        (rf"[。！？!?]+[{re.escape(CLOSING_QUOTES)}]*", 6, None),
        (r"[，、；：]", 5, ZH_FORWARD_TAILS),
    ):
        for match in reversed(list(re.finditer(pattern, left))):
            cut = match.end()
            if cut in protected:
                continue
            head, tail = left[:cut].rstrip(), left[cut:].strip()
            visible_tail = strip_punctuation(tail)
            tail_width = len(visible_tail if endings is None else tail)
            if (
                visible_tail
                and tail_width <= max_tail
                and not any(ch in _ZH_ALL_SENTENCE_END for ch in tail)
                and len(strip_punctuation(head)) >= 4
                and (
                    tail.endswith(endings) if endings is not None else (
                        not any(ch in "，、；：,;:" for ch in tail)
                        and not visible_tail.endswith(_ZH_MODAL_ENDINGS)
                    )
                )
            ):
                return head, tail
    return None


def _chinese_backward_pull(
    left: str,
    right: str,
    protected: set[int],
) -> tuple[str, str, int] | None:
    if (
        left.rstrip(CLOSING_QUOTES).rstrip().endswith(_ZH_ALL_SENTENCE_END)
        or left.endswith(("；", "：", *PAIRED_DELIMITERS))
    ):
        return None

    match = re.search(rf"[。！？]+[{re.escape(CLOSING_QUOTES)}]*", right)
    if not match:
        return None
    cut = match.end()
    head, rest = right[:cut].strip(), right[cut:].strip()
    visible_head = len(strip_punctuation(head))
    if (
        visible_head > 5
        or len(strip_punctuation(rest)) < 2
        or len(left) + cut in protected
        or cut in _paired_protected_indices(right)
    ):
        return None

    # A closer can belong to the previous cue, but openings in head must close in head.
    pending: list[str] = []
    for char in head:
        if char in PAIRED_DELIMITERS:
            pending.append(PAIRED_DELIMITERS[char])
        elif char in pending:
            pending.remove(char)
    if pending:
        return None
    return head, rest, visible_head


def _chinese_phrase_cuts(left: str, right: str, protected: set[int]) -> Iterator[int]:
    """Offer forward shifts before backward pulls, in source-text offsets."""
    # 1. Punctuated lead-ins (and linking verbs before digits/quotes)
    for match in reversed(list(re.finditer(r"[，、；：]", left))):
        cut = match.end()
        if cut in protected:
            continue
        tail = left[cut:].strip()
        if 1 <= len(tail) <= 6 and not any(mark in tail for mark in ZH_SENTENCE_END):
            if tail in ZH_PUNCTUATED_LEAD_INS or (
                tail.endswith(("占", "是", "有", "为", "在"))
                and re.match(r"^(?:\d|[%％《「『“])", right)
            ):
                yield cut
        break

    # 2. Spoken space lead-ins
    for match in reversed(list(re.finditer(r"\s+", left))):
        cut = match.start()
        if cut == 0 or cut in protected or not ZH_PAUSE_NEIGHBOR.fullmatch(left[cut - 1]):
            continue
        tail = left[match.end() :]
        if 1 <= len(tail) <= 6 and not any(mark in tail for mark in ZH_SENTENCE_END):
            if tail in ZH_SPOKEN_LEAD_INS or (
                tail.endswith(("的", "得", "地", "占"))
                and (
                    tail.startswith(("所以", "但", "而且", "然后", "不过"))
                    or not right.startswith(ZH_CLAUSE_STARTS)
                )
            ):
                yield cut
        break

    # 3. Pronoun subject-predicate boundary
    before_subject = left[:-1].rstrip()
    if (
        left
        and left[-1] in "我你他她它"
        and before_subject
        and not before_subject.endswith("告诉")
        and before_subject[-1] not in "给对向跟和让叫把被替帮找问于的了爱看听教送离"
        and right.startswith(ZH_SUBJECT_PREDICATES)
    ):
        yield len(left) - 1

    # 4. Number + unit boundary (protecting decimals / time colons via ZH_HEAD_BOUNDARY)
    number = re.search(r"\d+(?:\.\d+)?[个位条次名种家部款倍]?$", left)
    unit = ZH_NUMBER_UNITS.match(right) if number else None
    if unit and number is not None:
        boundary = ZH_HEAD_BOUNDARY.match(right, unit.end())
        if boundary:
            yield len(left) + boundary.end()
        yield number.start()

    # 5. Degree adverb / 的 / 得 boundary
    if (
        left.endswith(("非常", "特别", "有点", "比较", "的", "得", "挺", "很", "太", "超"))
        and not right.startswith(ZH_CLAUSE_STARTS)
    ):
        boundary = ZH_HEAD_BOUNDARY.search(right)
        if boundary and 1 <= len(strip_punctuation(right[: boundary.start()])) <= 4:
            yield len(left) + boundary.end()


def _cue_boundary(left: DisplayCue, right: DisplayCue) -> int:
    return (left.end_ms + right.start_ms) // 2


def _shift_within_limit(prev: DisplayCue, row: DisplayCue, midpoint: int) -> bool:
    return all(
        abs(midpoint - original) <= REBALANCE_MAX_SHIFT_MS
        for original in (_cue_boundary(prev, row), prev.end_ms, row.start_ms)
    )


def _merge_source_text(left: str, right: str) -> str:
    if not left:
        return right
    if not right:
        return left
    sep = " " if re.fullmatch(r"[A-Za-z0-9]{2}", left[-1] + right[0]) else ""
    return left + sep + right


def rebalance_chinese_bad_breaks(
    rows: Sequence[DisplayCue],
    pause_anchors: Sequence[int] | None = None,
    *,
    max_cue_chars: int | None = None,
    max_chars_per_line: int = DEFAULT_MAX_CHARS_PER_LINE,
    max_lines: int = DEFAULT_MAX_LINES,
) -> list[DisplayCue]:
    """Repair dependent phrases across nearby cue boundaries, using ASR pauses for timing."""
    anchors = list(pause_anchors) if pause_anchors is not None else []
    output: list[DisplayCue] = []
    for row in rows:
        if not output:
            output.append(row)
            continue
        prev = output[-1]
        left = prev.text.replace("\n", "").strip()
        right = row.text.replace("\n", "").strip()
        gap = row.start_ms - prev.end_ms
        if not left or not right or gap >= REBALANCE_MAX_GAP_MS:
            output.append(row)
            continue

        def display(text: str) -> str | None:
            if max_cue_chars is None:
                return text
            if len(text) <= max_cue_chars:
                return wrap_chinese_cue(text, max_chars_per_line, max_lines)
            return None

        t0, t1 = prev.start_ms, row.end_ms
        duration = t1 - t0
        joined = left + right
        protected = _paired_protected_indices(joined)

        # Stage 1: Forward shift (sentence-end residual <= 6, or clause residual <= 5)
        shift = _chinese_forward_shift(left, protected)
        if shift and duration >= 900:
            head, tail = shift
            separator = " " if re.fullmatch(r"[A-Za-z0-9]{2}", tail[-1] + right[0]) else ""
            shown_a, shown_b = display(head), display(tail + separator + right)
            estimate = prev.end_ms - round((prev.end_ms - t0) * len(tail) / len(left))
            midpoint = max(t0 + 450, min(t1 - 450, estimate))
            if shown_a and shown_b and t0 < midpoint < t1 and _shift_within_limit(prev, row, midpoint):
                output[-1] = replace(prev, end_ms=midpoint, text=shown_a)
                output.append(replace(row, start_ms=midpoint, text=shown_b))
                continue

        # Stage 2: 5-class phrase heuristic cuts
        left_complete = left.rstrip(CLOSING_QUOTES).rstrip().endswith(_ZH_ALL_SENTENCE_END)
        if duration >= 900 and not left_complete:
            matched_phrase = False
            for cut in _chinese_phrase_cuts(left, right, protected):
                if cut in protected:
                    continue
                a, b = joined[:cut].strip(), joined[cut:].strip()
                if (
                    len(strip_punctuation(a)) < 4
                    or len(strip_punctuation(b)) < 2
                    or not (_balanced_chinese_delimiters(a) and _balanced_chinese_delimiters(b))
                ):
                    continue
                shown_a, shown_b = display(a), display(b)
                if not shown_a or not shown_b:
                    continue
                if cut < len(left):
                    estimate = prev.end_ms - round((prev.end_ms - t0) * (len(left) - len(a)) / len(left))
                else:
                    estimate = row.start_ms + round((t1 - row.start_ms) * (len(right) - len(b)) / len(right))
                midpoint = max(t0 + 450, min(t1 - 450, estimate))
                if not _shift_within_limit(prev, row, midpoint):
                    continue
                output[-1] = replace(prev, end_ms=midpoint, text=shown_a)
                output.append(replace(row, start_ms=midpoint, text=shown_b))
                matched_phrase = True
                break
            if matched_phrase:
                continue

        # Stage 3: Backward pull of short sentence ending (<= 5 visible chars)
        pull = _chinese_backward_pull(left, right, protected) if duration >= 900 else None
        if pull:
            head, rest, visible_head = pull
            separator = " " if re.fullmatch(r"[A-Za-z0-9]{2}", left[-1] + head[0]) else ""
            shown_a, shown_b = display(left + separator + head), display(rest)
            right_visible = max(1, len(strip_punctuation(right)))
            estimate = row.start_ms + round((t1 - row.start_ms) * visible_head / right_visible)
            midpoint = max(t0 + 450, min(t1 - 450, estimate))
            if shown_a and shown_b and t0 < midpoint < t1 and _shift_within_limit(prev, row, midpoint):
                output[-1] = replace(prev, end_ms=midpoint, text=shown_a)
                output.append(replace(row, start_ms=midpoint, text=shown_b))
                continue

        # Stage 4: Dependent tail / dangling word fallback with ±600ms anchor snapping
        if (
            left_complete
            or not (chinese_dependent_tail(right) or left.endswith(ZH_DANGLING_WORDS))
        ):
            output.append(row)
            continue

        separator = " " if re.fullmatch(r"[A-Za-z0-9]{2}", left[-1] + right[0]) else ""
        combined = left + separator + right
        best: tuple[tuple[bool, bool, int], int, str, str] | None = None
        for _, a, b in chinese_split_points(combined, max_paired_chars=max_cue_chars):
            if min(len(strip_punctuation(a)), len(strip_punctuation(b))) <= 4:
                continue
            key = (
                not a.rstrip(CLOSING_QUOTES).rstrip().endswith((*ZH_PAUSE_PUNCTUATION, "；", "：")),
                not b.startswith(ZH_PHRASE_STARTS),
                abs(len(a) - len(b)),
            )
            if best is None or key < best[0]:
                shown_a, shown_b = display(a), display(b)
                if shown_a and shown_b:
                    best = (key, len(a), shown_a, shown_b)

        if best is None:
            merged = display(combined)
            if merged and (
                len(combined) <= 9
                or (len(combined) <= (max_cue_chars or 20) and duration <= 6500)
            ):
                output[-1] = replace(
                    prev,
                    end_ms=t1,
                    text=merged,
                    source_text=_merge_source_text(prev.source_text, row.source_text),
                )
            else:
                output.append(row)
            continue

        _, width, shown_a, shown_b = best
        estimate = t0 + round(duration * width / len(combined))
        original = _cue_boundary(prev, row)
        minimum = 500 if duration >= 1000 else 1
        low, high = t0 + minimum, t1 - minimum
        lo = bisect_left(anchors, max(low, original - 600, estimate - 600))
        hi = bisect_right(anchors, min(high, original + 600, estimate + 600))
        midpoint = min(
            anchors[lo:hi],
            key=lambda t: (abs(t - estimate), t),
            default=max(low, min(high, estimate)),
        )
        if not _shift_within_limit(prev, row, midpoint):
            output.append(row)
            continue
        output[-1] = replace(prev, end_ms=midpoint, text=shown_a)
        output.append(replace(row, start_ms=midpoint, text=shown_b))
    return output


# ---------------------------------------------------------------------------
# Post-translation sentence splitting & long subtitle wrapping
# ---------------------------------------------------------------------------


def punctuation_chunks(
    paragraph: str,
    max_chars_per_line: int,
    max_lines: int,
) -> list[str] | None:
    capacity = max_chars_per_line * max_lines
    protected = _paired_protected_indices(paragraph, capacity)
    breaks = {0: 0, len(paragraph): 0}
    for match in re.finditer(r"[。！？；，、：]+", paragraph):
        if match.end() < len(paragraph) and match.end() not in protected:
            strength = max(
                4 if ch in ZH_SENTENCE_END else 3 if ch == "；" else 1 if ch == "：" else 2
                for ch in match[0]
            )
            breaks[match.end()] = strength
    if len(breaks) < 3:
        return None
    return _wrap_chunks_at_breaks(paragraph, breaks, max_chars_per_line, max_lines, capacity)


def _paired_fallback_chunks(
    text: str,
    max_chars_per_line: int,
    max_lines: int,
    capacity: int,
) -> list[str] | None:
    protected = _paired_protected_indices(text, capacity)
    breaks = {0: 0, len(text): 0}
    offset = 0
    for unit in layout_units(text):
        end = offset + len(unit)
        cuts = range(offset + 1, end + 1) if len(unit) > min(capacity, max_chars_per_line) else (end,)
        breaks.update((cut, 0) for cut in cuts if cut not in protected)
        offset = end
    return _wrap_chunks_at_breaks(text, breaks, max_chars_per_line, max_lines, capacity, hard=True)


def _wrap_chunks_at_breaks(
    paragraph: str,
    breaks: Mapping[int, int],
    max_chars_per_line: int,
    max_lines: int,
    capacity: int,
    *,
    hard: bool = False,
) -> list[str] | None:
    """Minimize cue count, then balance lengths with a preference for stronger breaks."""
    positions = sorted(breaks)
    scores: dict[int, tuple[int, int]] = {len(paragraph): (0, 0)}
    choices: dict[int, tuple[int, str]] = {}
    for index in range(len(positions) - 2, -1, -1):
        start = positions[index]
        for next_index in range(index + 1, len(positions)):
            end = positions[next_index]
            width = end - start
            if width > capacity:
                break
            if end not in scores:
                continue
            wrapped = wrap_chinese_cue(paragraph[start:end], max_chars_per_line, max_lines, hard=hard)
            if wrapped is None:
                continue
            count, balance = scores[end]
            score = (count + 1, balance + width**2 - max_chars_per_line * breaks[end])
            if start not in scores or score < scores[start]:
                scores[start] = score
                choices[start] = (end, wrapped)
    if 0 not in choices:
        return None
    chunks: list[str] = []
    start = 0
    while start < len(paragraph):
        start, chunk = choices[start]
        chunks.append(chunk)
    return chunks


def sentence_translation_chunks(
    text: str,
    max_chars_per_line: int = DEFAULT_MAX_CHARS_PER_LINE,
    max_lines: int = DEFAULT_MAX_LINES,
    max_cue_chars: int = DEFAULT_SENTENCE_MAX_CUE_CHARS,
) -> list[str] | None:
    """Find the fewest display cues, favoring natural breaks and balanced lengths."""
    if len(text) <= max_cue_chars:
        wrapped = wrap_chinese_cue(text, max_chars_per_line, max_lines)
        if wrapped:
            return [wrapped]

    breaks = {0: 0, len(text): 0}
    for offset, left, right in chinese_split_points(
        text,
        max_word_chars=max_chars_per_line,
        max_paired_chars=max_cue_chars,
    ):
        left = left.rstrip(CLOSING_QUOTES).rstrip()
        if left.endswith((*ZH_SENTENCE_END, "；")):
            rank = 4
        elif left.endswith(ZH_PAUSE_PUNCTUATION):
            rank = 3
        elif left.endswith("："):
            rank = 2
        else:
            rank = int(right.startswith(ZH_PHRASE_STARTS))
        breaks[offset] = rank

    positions = sorted(breaks)
    scores: dict[int, tuple[int, int, int, int, int, int]] = {len(text): (0, 0, 0, 0, 0, 0)}
    choices: dict[int, tuple[int, str]] = {}
    for i in range(len(positions) - 2, -1, -1):
        start = positions[i]
        for j in range(i + 1, len(positions)):
            end = positions[j]
            chunk = text[start:end].strip()
            width = len(chunk)
            if width > max_cue_chars:
                break
            if end not in scores or len(strip_punctuation(chunk)) <= 4:
                continue
            count, strong, clause, colon, phrase, balance = scores[end]
            rank = breaks[end]
            score = (
                count + 1,
                strong - (rank == 4),
                clause - (rank == 3),
                colon - (rank == 2),
                phrase - (rank == 1),
                balance + width**2,
            )
            if start not in scores or score < scores[start]:
                wrapped = wrap_chinese_cue(chunk, max_chars_per_line, max_lines)
                if wrapped:
                    scores[start] = score
                    choices[start] = (end, wrapped)

    if 0 not in choices:
        if _paired_protected_indices(text):
            return _paired_fallback_chunks(text, max_chars_per_line, max_lines, max_cue_chars)
        return None
    start = 0
    chunks: list[str] = []
    while start < len(text):
        start, chunk = choices[start]
        chunks.append(chunk)
    return chunks


def _anchor_fields(anchor: PauseAnchor | Mapping[str, Any]) -> tuple[int, int]:
    if isinstance(anchor, PauseAnchor):
        return anchor.t_ms, anchor.gap_ms
    return int(anchor["t_ms"]), int(anchor["gap_ms"])


def split_sentence_translation_rows(
    rows: Sequence[DisplayCue],
    anchors_by_id: Mapping[str, Sequence[PauseAnchor | Mapping[str, Any]]] | None = None,
    *,
    max_chars_per_line: int = DEFAULT_MAX_CHARS_PER_LINE,
    max_lines: int = DEFAULT_MAX_LINES,
    max_cue_chars: int = DEFAULT_SENTENCE_MAX_CUE_CHARS,
) -> list[DisplayCue]:
    """Lay out sentence translations and snap cuts to admissible pauses (±800ms, >=700ms/cue)."""
    if max_cue_chars <= 0:
        raise ValueError(f"max_cue_chars must be positive, got {max_cue_chars}")
    anchors_map = anchors_by_id or {}
    used_ids = {row.id for row in rows}
    output: list[DisplayCue] = []
    for row in rows:
        text = row.text.replace("\n", "").strip()
        chunks = sentence_translation_chunks(text, max_chars_per_line, max_lines, max_cue_chars)
        t0, t1 = row.start_ms, row.end_ms
        duration = t1 - t0
        if not chunks or len(chunks) > duration:
            for part in split_long_subtitle_rows(
                [row],
                max_chars_per_line=max_chars_per_line,
                max_lines=max_lines,
                max_cue_chars=max_cue_chars,
            ):
                cue_id = part.id
                if cue_id != row.id:
                    while cue_id in used_ids:
                        cue_id += "-split"
                    used_ids.add(cue_id)
                output.append(replace(part, id=cue_id))
            continue
        if len(chunks) == 1:
            output.append(replace(row, text=chunks[0]))
            continue

        weights = [len(chunk.replace("\n", "")) for chunk in chunks]
        total_weight = sum(weights)
        minimum = 700 if duration >= 700 * len(chunks) else 1
        anchors = [_anchor_fields(a) for a in anchors_map.get(row.id, ())]
        start = t0
        consumed = 0
        for i, (chunk, weight) in enumerate(zip(chunks, weights), 1):
            consumed += weight
            end = t1
            remaining = len(chunks) - i
            if remaining:
                ideal = t0 + round(duration * consumed / total_weight)
                fallback = max(start + minimum, min(t1 - minimum * remaining, ideal))
                candidates = (
                    (t_ms, gap_ms)
                    for t_ms, gap_ms in anchors
                    if abs(t_ms - ideal) <= 800
                    and start + 700 <= t_ms <= t1 - 700 * remaining
                )
                chosen = min(
                    candidates,
                    key=lambda a: (abs(a[0] - ideal), -a[1], a[0]),
                    default=None,
                )
                end = chosen[0] if chosen is not None else fallback
            cue_id = f"{row.id}-p{i}"
            while cue_id in used_ids:
                cue_id += "-split"
            used_ids.add(cue_id)
            output.append(
                replace(row, id=cue_id, start_ms=start, end_ms=end, text=chunk)
            )
            start = end
    return output


def split_long_subtitle_rows(
    rows: Sequence[DisplayCue],
    *,
    max_chars_per_line: int = DEFAULT_MAX_CHARS_PER_LINE,
    max_lines: int = DEFAULT_MAX_LINES,
    min_chunk_ms: int = 100,
    max_cue_chars: int | None = None,
) -> list[DisplayCue]:
    """Wrap display text (<=20 chars/line, <=2 lines) and split oversized rows with contiguous timing."""
    min_chunk_ms = max(1, min_chunk_ms)
    output: list[DisplayCue] = []
    used_ids = {row.id for row in rows}
    for row in rows:
        paragraphs = row.text.split("\n")
        text = "".join(paragraphs)
        if len(paragraphs) > 1 and _paired_protected_indices(
            text, max_chars_per_line
        ).intersection(accumulate(map(len, paragraphs))):
            paragraphs = [text]

        lines: list[str] = []
        for paragraph in paragraphs:
            wrapped: list[str] | None = None
            if max_lines == 2 and len(paragraphs) == 1:
                wrapped = _wrap_balanced_two_lines(paragraph, max_chars_per_line)
            if wrapped is None:
                wrapped = _wrap_chinese_lines(paragraph, max_chars_per_line, hard=True)
            lines.extend(wrapped or [paragraph])

        if len(lines) > 1:
            lines = [line.strip() for line in lines]
        needs_shorter_cues = max_cue_chars is not None and sum(map(len, lines)) > max_cue_chars
        if len(lines) <= max_lines and not needs_shorter_cues:
            output.append(replace(row, text="\n".join(lines)))
            continue

        start = row.start_ms
        duration = max(1, row.end_ms - start)
        chunks = (
            punctuation_chunks(paragraphs[0], max_chars_per_line, max_lines)
            if len(paragraphs) == 1
            else None
        )
        if needs_shorter_cues:
            chunks = _paired_fallback_chunks(text, max_chars_per_line, max_lines, max_cue_chars)
        if not chunks:
            chunks = [
                "\n".join(lines[i : i + max_lines]) for i in range(0, len(lines), max_lines)
            ]
            capacity = max_chars_per_line * max_lines
            protected = _paired_protected_indices(text, capacity)
            if protected:
                offset = 0
                for index, line in enumerate(lines, 1):
                    offset = text.index(line, offset) + len(line)
                    if index % max_lines == 0 and offset in protected:
                        chunks = (
                            _paired_fallback_chunks(text, max_chars_per_line, max_lines, capacity)
                            or chunks
                        )
                        break
        if len(chunks) > duration:
            chunks[duration - 1 :] = ["\n".join(chunks[duration - 1 :])]
        if len(chunks) == 1:
            output.append(replace(row, end_ms=start + duration, text=chunks[0]))
            continue

        base = min_chunk_ms if duration >= min_chunk_ms * len(chunks) else 1
        remaining = duration - base * len(chunks)
        weights = [max(1, len(chunk.replace("\n", ""))) for chunk in chunks]
        total_weight = sum(weights)
        consumed = 0
        for index, (chunk, weight) in enumerate(zip(chunks, weights), 1):
            consumed += weight
            end = row.start_ms + base * index + remaining * consumed // total_weight
            cue_id = f"{row.id}-p{index}"
            while cue_id in used_ids:
                cue_id += "-split"
            used_ids.add(cue_id)
            output.append(replace(row, id=cue_id, start_ms=start, end_ms=end, text=chunk))
            start = end
    return output


def typeset_translated_units(
    units: Sequence[TranslatedUnit],
    *,
    mode: Literal["tight", "sentence"] = "tight",
    pause_anchors_ms: Sequence[int] | None = None,
    max_cue_chars: int | None = None,
    max_chars_per_line: int = DEFAULT_MAX_CHARS_PER_LINE,
    max_lines: int = DEFAULT_MAX_LINES,
) -> list[DisplayCue]:
    """Build export-view DisplayCues from L3 TranslatedUnits without mutating input units."""
    if mode not in ("tight", "sentence"):
        raise ValueError(f"mode must be 'tight' or 'sentence', got {mode!r}")

    view = [
        DisplayCue(
            id=u.id,
            start_ms=u.start_ms,
            end_ms=u.end_ms,
            text=normalize_cjk_variant_chars(u.text),
            source_text=u.source_text,
        )
        for u in units
    ]
    anchors = (
        list(pause_anchors_ms)
        if pause_anchors_ms is not None
        else [_cue_boundary(left, right) for left, right in zip(view, view[1:])]
    )
    anchors_by_id = {u.id: u.anchors for u in units if u.anchors}

    view = rebalance_chinese_bad_breaks(
        view,
        anchors,
        max_chars_per_line=max_chars_per_line,
        max_lines=max_lines,
    )
    if mode == "sentence":
        effective_max = (
            DEFAULT_SENTENCE_MAX_CUE_CHARS if max_cue_chars is None else max_cue_chars
        )
        view = split_sentence_translation_rows(
            view,
            anchors_by_id,
            max_chars_per_line=max_chars_per_line,
            max_lines=max_lines,
            max_cue_chars=effective_max,
        )
        view = rebalance_chinese_bad_breaks(
            view,
            anchors,
            max_cue_chars=effective_max,
            max_chars_per_line=max_chars_per_line,
            max_lines=max_lines,
        )
    view = split_long_subtitle_rows(
        view,
        max_chars_per_line=max_chars_per_line,
        max_lines=max_lines,
    )
    if mode == "tight":
        effective_max = (
            DEFAULT_TIGHT_MAX_CUE_CHARS if max_cue_chars is None else max_cue_chars
        )
        if effective_max < max_chars_per_line * max_lines:
            view = split_long_subtitle_rows(
                view, max_chars_per_line=max_chars_per_line, max_lines=max_lines,
                max_cue_chars=effective_max,
            )
        view = rebalance_chinese_bad_breaks(
            view,
            anchors,
            max_cue_chars=effective_max,
            max_chars_per_line=max_chars_per_line,
            max_lines=max_lines,
        )
    return view


__all__ = [
    "CJK_VARIANT_TO_SIMPLIFIED",
    "DEFAULT_MAX_CHARS_PER_LINE",
    "DEFAULT_MAX_LINES",
    "DEFAULT_SENTENCE_MAX_CUE_CHARS",
    "DEFAULT_TIGHT_MAX_CUE_CHARS",
    "DisplayCue",
    "PAIRED_DELIMITERS",
    "ZH_CLAUSE_STARTS",
    "ZH_DANGLING_WORDS",
    "ZH_DEPENDENT_TAILS",
    "ZH_FORWARD_TAILS",
    "ZH_HEAD_BOUNDARY",
    "ZH_NO_CUE_START",
    "ZH_NUMBER_UNITS",
    "ZH_PAUSE_NEIGHBOR",
    "ZH_PAUSE_PUNCTUATION",
    "ZH_PHRASE_STARTS",
    "ZH_PUNCTUATED_LEAD_INS",
    "ZH_SENTENCE_END",
    "ZH_SPOKEN_LEAD_INS",
    "ZH_SUBJECT_PREDICATES",
    "chinese_dependent_tail",
    "chinese_split_points",
    "layout_units",
    "layout_wrap",
    "normalize_cjk_variant_chars",
    "punctuation_chunks",
    "rebalance_chinese_bad_breaks",
    "sentence_translation_chunks",
    "split_long_subtitle_rows",
    "split_sentence_translation_rows",
    "typeset_translated_units",
    "wrap_chinese_cue",
]
