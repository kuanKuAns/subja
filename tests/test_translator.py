"""Unit tests for subja.core.translator (fictional sample text only)."""

from __future__ import annotations

import json

import pytest

from subja.core.translator import (
    ENGLISH_WORD,
    PROMPT_VERSIONS,
    STANDARD_ACRONYMS,
    QcRules,
    TranslationParseError,
    build_batch_messages,
    build_retry_system_prompt,
    build_system_prompt,
    collapse_repeats,
    find_stray_english_words,
    normalize_numbers,
    numeric_tokens,
    parse_batch_translations,
    prepare_translation_items,
    strip_json_fence,
    strip_think_blocks,
    translation_qc,
)
from subja.schema import SourceUnit, TranslatedUnit

GLOSSARY = [{"src": "青い港", "dst": "蓝港", "note": "地名"}, {"src": "Foo Bar", "dst": "Foo Bar"}]


class TestCollapseAndItems:
    def test_long_repeated_phrase_is_folded(self) -> None:
        phrase = "今日は天気がいいので散歩に行きます"
        assert len(phrase) >= 12
        assert collapse_repeats(phrase * 3) == phrase
        assert collapse_repeats("前置き。" + phrase * 5 + "おしまい") == "前置き。" + phrase + "おしまい"

    def test_short_or_twice_repeated_text_is_untouched(self) -> None:
        assert collapse_repeats("はい" * 10) == "はい" * 10
        phrase = "今日は天気がいいので散歩に行きます"
        assert collapse_repeats(phrase * 2) == phrase * 2
        assert collapse_repeats("") == ""

    def test_prepare_items_applies_collapse_and_offset(self) -> None:
        phrase = "今日は天気がいいので散歩に行きます"
        items = prepare_translation_items(["通常の行", phrase * 3], start=10)
        assert items == [{"index": 10, "text": "通常の行"}, {"index": 11, "text": phrase}]


class TestPrompts:
    def test_versions(self) -> None:
        assert PROMPT_VERSIONS == {"en": "v3", "ja": "v5"}

    def test_japanese_system_prompt_with_glossary(self) -> None:
        prompt = build_system_prompt("ja", GLOSSARY)
        assert prompt.startswith("将日语视频字幕译成简洁自然的简体中文。")
        assert "遇到真实存在的作品名、影视剧名、专有名词或人名时，优先使用中文通行正式译名，" in prompt
        assert '{"translations": [{"index": 0, "text": "简体中文"}]}' in prompt
        assert prompt.endswith("\n只读术语表:\n青い港 -> 蓝港 (地名)\nFoo Bar -> Foo Bar")

    def test_english_system_prompt(self) -> None:
        prompt = build_system_prompt("en", GLOSSARY)
        assert prompt.startswith("Translate English video subtitles into concise, natural Simplified Chinese. ")
        assert ("For real-world works, films, proper nouns, or person names, prefer the established official "
                in prompt)
        assert "\nRead-only glossary:\n" in prompt
        assert build_system_prompt("en", None).endswith("glossary without substituting other characters from the same franchise). ")

    def test_empty_glossary_adds_no_section(self) -> None:
        assert "术语表:" not in build_system_prompt("ja", [])

    def test_unknown_language_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            build_system_prompt("fr")

    def test_retry_prompt_asks_for_pure_chinese_and_keeps_glossary(self) -> None:
        prompt = build_retry_system_prompt(GLOSSARY)
        assert "严禁输出任何多余英文字母" in prompt
        assert "青い港 -> 蓝港 (地名)" in prompt


class TestBatchMessages:
    SOURCE = [f"原文{i}" for i in range(10)]
    TARGET = [f"译文{i}" for i in range(10)]

    def _context(self, start: int, translated: list[str]) -> list[dict[str, str]]:
        batch = [{"index": start, "text": self.SOURCE[start]}]
        messages = build_batch_messages("SYS", self.SOURCE, translated, batch)
        assert [m["role"] for m in messages] == ["system", "user"]
        assert messages[0]["content"] == "SYS"
        payload = json.loads(messages[1]["content"])
        assert payload["items"] == batch
        return payload["context_previous"]

    def test_context_has_the_three_previous_pairs(self) -> None:
        assert self._context(5, self.TARGET[:5]) == [
            {"source_text": "原文2", "translated_text": "译文2"},
            {"source_text": "原文3", "translated_text": "译文3"},
            {"source_text": "原文4", "translated_text": "译文4"},
        ]

    def test_context_is_shorter_near_the_start(self) -> None:
        assert self._context(0, []) == []
        assert self._context(2, self.TARGET[:2]) == [
            {"source_text": "原文0", "translated_text": "译文0"},
            {"source_text": "原文1", "translated_text": "译文1"},
        ]

    def test_context_only_contains_translated_items(self) -> None:
        assert self._context(5, self.TARGET[:4]) == [
            {"source_text": "原文2", "translated_text": "译文2"},
            {"source_text": "原文3", "translated_text": "译文3"},
        ]

    def test_non_ascii_is_not_escaped(self) -> None:
        messages = build_batch_messages("S", self.SOURCE, self.TARGET, [{"index": 0, "text": "日本語"}])
        assert "日本語" in messages[1]["content"]

    def test_empty_batch_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            build_batch_messages("S", self.SOURCE, self.TARGET, [])


class TestResponseParsing:
    OK = '{"translations": [{"index": 4, "text": "甲"}, {"index": 5, "text": " 乙 "}]}'

    def test_valid_object(self) -> None:
        assert parse_batch_translations(self.OK, {4, 5}) == {4: "甲", 5: "乙"}
        assert parse_batch_translations(self.OK, [5, 4]) == {4: "甲", 5: "乙"}

    def test_think_blocks_and_fences_are_stripped(self) -> None:
        wrapped = "<think>先想一想\n{not json}</think>\n```json\n" + self.OK + "\n```"
        assert parse_batch_translations(wrapped, {4, 5}) == {4: "甲", 5: "乙"}
        assert parse_batch_translations("<THINK>x</THINK>" + self.OK, {4, 5}) == {4: "甲", 5: "乙"}

    def test_helpers(self) -> None:
        assert strip_think_blocks("a<think>b</think>c") == "ac"
        assert strip_json_fence("```\n[1]\n```") == "[1]"
        assert strip_json_fence("  plain ") == "plain"

    def test_bare_list_requires_allow_list(self) -> None:
        bare = '[{"index": 0, "text": "甲"}]'
        assert parse_batch_translations(bare, {0}, allow_list=True) == {0: "甲"}
        with pytest.raises(TranslationParseError):
            parse_batch_translations(bare, {0})

    @pytest.mark.parametrize(
        "content",
        [
            '{"translations": [{"index": 4, "text": "甲"}]}',  # missing item
            '{"translations": [{"index": 4, "text": "甲"}, {"index": 5, "text": "乙"}, {"index": 6, "text": "丙"}]}',
            '{"translations": [{"index": 4, "text": "甲"}, {"index": 6, "text": "乙"}]}',  # shifted index
            '{"translations": [{"index": 4, "text": "甲"}, {"index": 4, "text": "乙"}]}',  # duplicate index
            '{"translations": [{"index": "4", "text": "甲"}, {"index": 5, "text": "乙"}]}',
            '{"translations": [{"index": true, "text": "甲"}, {"index": 5, "text": "乙"}]}',
            '{"translations": [{"index": 4.0, "text": "甲"}, {"index": 5, "text": "乙"}]}',
            '{"translations": [{"index": 4, "text": ""}, {"index": 5, "text": "乙"}]}',
            '{"translations": [{"index": 4, "text": "  "}, {"index": 5, "text": "乙"}]}',
            '{"translations": [{"index": 4, "text": 7}, {"index": 5, "text": "乙"}]}',
            '{"translations": [{"index": 4}, {"index": 5, "text": "乙"}]}',
            '{"translations": ["甲", "乙"]}',
            '{"translations": "甲乙"}',
            '{"items": []}',
            '"just text"',
            "not json at all",
            "",
            '{"translations": [{"index": 4, "text": "甲"}, {"index": 5, "text": "乙"}',  # truncated
            '{"translations": [], "translations": []}',  # duplicate keys
            '{"translations": [{"index": 4, "text": "甲"}, {"index": NaN, "text": "乙"}]}',
        ],
    )
    def test_invalid_responses_are_rejected(self, content: str) -> None:
        with pytest.raises(TranslationParseError):
            parse_batch_translations(content, {4, 5})

    def test_pathologically_nested_json_is_rejected(self) -> None:
        with pytest.raises(TranslationParseError):
            parse_batch_translations("[" * 100000, {0})


class TestStrayEnglish:
    def test_acronym_list_is_complete_and_lowercase(self) -> None:
        assert len(STANDARD_ACRONYMS) == 97
        assert all(word == word.lower() for word in STANDARD_ACRONYMS)
        assert {"bgm", "ps5", "4k", "boss", "playstation", "server"} <= STANDARD_ACRONYMS

    def test_english_word_regex_needs_three_standalone_letters(self) -> None:
        assert ENGLISH_WORD.findall("Boss は強い ab PS5 x2fast hello_world 4K ok Level") == [
            "Boss",
            "hello",
            "world",
            "Level",
        ]

    def test_stray_words_are_reported_sorted_and_lowercase(self) -> None:
        source = [{"index": 0, "text": "ゲームの話"}, {"index": 1, "text": "こんにちは"}]
        translated = {0: "关于 Zebra 和 apple 的游戏", 1: "你好"}
        assert find_stray_english_words(source, translated, []) == {0: ["apple", "zebra"]}

    def test_acronyms_source_words_and_glossary_words_are_exempt(self) -> None:
        source = [{"index": 0, "text": "Level の BOSS と Quest"}]
        translated = {0: "Level BOSS quest 蓝港 Foo Bar Boss 战斗"}
        assert find_stray_english_words(source, translated, GLOSSARY) == {}

    def test_glossary_source_side_english_is_also_exempt(self) -> None:
        glossary = [{"src": "Delta Force", "dst": "三角洲"}]
        source = [{"index": 0, "text": "テスト"}]
        assert find_stray_english_words(source, {0: "delta FORCE 部队"}, glossary) == {}
        assert find_stray_english_words(source, {0: "delta FORCE 部队"}, None) == {0: ["delta", "force"]}

    def test_exemption_is_per_item(self) -> None:
        source = [{"index": 0, "text": "Zebra"}, {"index": 1, "text": "たのしい"}]
        translated = {0: "zebra 斑马", 1: "zebra 斑马"}
        assert find_stray_english_words(source, translated, []) == {1: ["zebra"]}


class TestNumbers:
    def test_numeric_tokens(self) -> None:
        assert numeric_tokens("価格は1,234.5円で３０％引き") == ["1234.5", "30%"]
        assert numeric_tokens("no digits") == []

    def test_chinese_two_digit_numbers_fold_to_digits(self) -> None:
        assert normalize_numbers("二十五個") == ["25"]
        assert normalize_numbers("十本") == ["10"]
        assert normalize_numbers("九十九次") == ["99"]
        assert normalize_numbers("三十、四十五分") == ["30", "45"]

    def test_chinese_numbers_in_larger_numerals_are_left_alone(self) -> None:
        assert normalize_numbers("百二十個") == []

    def test_triple_a_folds_to_3a(self) -> None:
        assert normalize_numbers("AAA作品") == ["3"]
        assert normalize_numbers("3A作品") == ["3"]
        assert normalize_numbers("AAAB") == []

    def test_title_numerals_are_caller_supplied(self) -> None:
        assert normalize_numbers("Foo Quest V の話") == []
        assert normalize_numbers("Foo Quest V の話", title_numerals=["Foo Quest"]) == ["5"]
        assert normalize_numbers("foo quest viii", title_numerals=["Foo Quest"]) == ["8"]
        assert normalize_numbers("Foo Quest Vita", title_numerals=["Foo Quest"]) == []


def make_pair(
    index: int,
    source: str,
    target: str,
    start: int,
    end: int,
) -> tuple[SourceUnit, TranslatedUnit]:
    uid = f"u-{index + 1:06d}"
    return (
        SourceUnit(id=uid, index=index, start_ms=start, end_ms=end, text=source, language="ja", mode="tight"),
        TranslatedUnit(id=uid, index=index, start_ms=start, end_ms=end, source_text=source, text=target),
    )


def run_qc(pairs, duration_ms: int = 600_000, language: str = "ja", **kwargs):
    sources = [p[0] for p in pairs]
    translations = [p[1] for p in pairs]
    return translation_qc(sources, translations, duration_ms, language, **kwargs)


def codes(report) -> list[str]:
    return [issue.code for issue in report.issues]


class TestTranslationQc:
    def test_clean_translation_passes(self) -> None:
        report = run_qc(
            [
                make_pair(0, "今日は晴れです。", "今天天气晴朗。", 0, 2000),
                make_pair(1, "散歩に行きます。", "我去散步。", 2500, 4500),
            ]
        )
        assert report.status == "PASS" and report.issues == ()
        assert report.to_dict() == {
            "status": "PASS",
            "issues": [],
            "semantic_completeness": "NOT_PROVEN_BY_HEURISTICS",
        }

    def test_mapping_mismatch(self) -> None:
        a = make_pair(0, "今日は晴れです。", "今天天气晴朗。", 0, 2000)
        b = make_pair(0, "散歩に行きます。", "我去散步。", 0, 2000)
        b_other = (b[0], TranslatedUnit(id="u-999999", index=0, start_ms=0, end_ms=2000, source_text="x", text="我去散步。"))
        report = translation_qc([a[0]], [b_other[1]], 10_000, "ja")
        assert codes(report)[0] == "SEGMENT_MAPPING"
        assert report.status == "NEEDS_ATTENTION"

    def test_text_hygiene_issues(self) -> None:
        pairs = [
            make_pair(0, "今日は晴れです。", "今天天气晴朗。", 0, 2000),
            make_pair(1, "今日は晴れです。", "今天天气晴朗。", 2000, 4000),  # duplicate text
            make_pair(2, "散歩に行きます。", "   ", 4000, 6000),  # empty
            make_pair(3, "散歩に行きます。", "第一行\n\n第二行", 6000, 8000),
            make_pair(4, "散歩に行きます。", "坏\ufffd字符", 8000, 10000),
        ]
        report = run_qc(pairs)
        assert set(codes(report)) >= {"DUPLICATE_TEXT", "EMPTY_TEXT", "BLANK_LINE_IN_CUE", "ENCODING_OR_CONTROL"}
        assert report.status == "NEEDS_ATTENTION"

    def test_truncation_versus_source_continuation(self) -> None:
        truncated = run_qc([make_pair(0, "終わりです。", "结束了...", 0, 2000)])
        assert codes(truncated) == ["POSSIBLE_TRUNCATION"]
        continuing = run_qc([make_pair(0, "それでも私は", "但是我…", 0, 2000)])
        assert codes(continuing) == ["SOURCE_CONTINUATION"]
        assert continuing.status == "PASS_WITH_WARNINGS"

    def test_number_mismatch_and_equivalence(self) -> None:
        mismatch = run_qc([make_pair(0, "三個のアイテム", "4个道具", 0, 2000)])
        assert codes(mismatch) == ["NUMBER_MISMATCH"]
        equivalent = run_qc([make_pair(0, "二十個のアイテム", "20个道具", 0, 2000)])
        assert equivalent.status == "PASS"
        same = run_qc([make_pair(0, "レベル30に到達", "达到30级", 0, 2000)])
        assert same.status == "PASS"

    def test_title_numerals_option_removes_roman_numeral_mismatch(self) -> None:
        pair = make_pair(0, "Foo Quest V を遊ぶ", "玩Foo Quest 5", 0, 2000)
        assert codes(run_qc([pair])) == ["NUMBER_MISMATCH"]
        assert run_qc([pair], title_numerals=["Foo Quest"]).status == "PASS"

    def test_omission_ratio_is_configurable(self) -> None:
        pair = make_pair(0, "今日はとても長い説明をしますので聞いてください", "好", 0, 4000)
        assert codes(run_qc([pair])) == ["TRANSLATION_OMISSION"]
        assert run_qc([pair], rules=QcRules(min_translation_ratio=0.0)).status == "PASS"

    def test_timing_and_ordering_checks(self) -> None:
        src_a, tr_a = make_pair(0, "今日は晴れです。", "今天天气晴朗。", 1000, 3000)
        src_b, _ = make_pair(1, "散歩に行きます。", "我去散步。", 3000, 5000)
        shifted = TranslatedUnit(id=src_b.id, index=1, start_ms=2500, end_ms=5000, source_text="x", text="我去散步。")
        report = translation_qc([src_a, src_b], [tr_a, shifted], 600_000, "ja")
        assert {"TRANSLATION_TIMING", "OVERLAP_OR_ORDER"} <= set(codes(report))

    def test_duration_overrun(self) -> None:
        report = run_qc([make_pair(0, "今日は晴れです。", "今天天气晴朗。", 0, 5200)], duration_ms=5000)
        assert codes(report) == ["BEYOND_DURATION"]
        assert run_qc([make_pair(0, "今日は晴れです。", "今天天气晴朗。", 0, 5050)], duration_ms=5000).status == "PASS"

    def test_japanese_source_remains(self) -> None:
        kana = run_qc([make_pair(0, "今日は晴れです。", "今日はいい天気ですね。", 0, 2000)])
        assert "JAPANESE_SOURCE_REMAINS" in codes(kana)
        copied = run_qc([make_pair(0, "晴天", "晴天", 0, 2000)])
        assert "JAPANESE_SOURCE_REMAINS" not in codes(copied)  # no kana, nothing to flag
        same = run_qc([make_pair(0, "ゲーム開始", "ゲーム開始", 0, 2000)])
        assert "JAPANESE_SOURCE_REMAINS" in codes(same)
        english = run_qc([make_pair(0, "ゲーム開始", "ゲーム開始", 0, 2000)], language="en")
        assert "JAPANESE_SOURCE_REMAINS" not in codes(english)

    def test_translation_wrapper_prefix(self) -> None:
        report = run_qc([make_pair(0, "今日は晴れです。", "译文：今天天气晴朗。", 0, 2000)])
        assert codes(report) == ["TRANSLATION_WRAPPER"]

    def test_long_gap_and_stretch_are_non_blocking_warnings_with_ranges(self) -> None:
        pairs = [
            make_pair(0, "今日は晴れです。", "今天天气晴朗。", 1000, 3000),
            make_pair(1, "散歩に行きます。", "我去散步。", 12_000, 14_000),  # 9s gap after 00:03
            make_pair(2, "ずっと話します。", "我一直在讲。", 14_000, 26_000),  # 12s cue
        ]
        report = run_qc(pairs)
        warnings = [(i.id, i.code, i.range) for i in report.issues]
        assert warnings == [
            ("u-000002", "ASR_LONG_GAP_OR_STRETCH", "00:03-00:12"),
            ("u-000003", "ASR_LONG_GAP_OR_STRETCH", "00:14-00:26"),
        ]
        assert report.status == "PASS_WITH_WARNINGS"
        assert report.to_dict()["issues"][0] == {
            "code": "ASR_LONG_GAP_OR_STRETCH",
            "id": "u-000002",
            "range": "00:03-00:12",
        }

    def test_gap_of_exactly_eight_seconds_is_fine(self) -> None:
        pairs = [
            make_pair(0, "今日は晴れです。", "今天天气晴朗。", 0, 2000),
            make_pair(1, "散歩に行きます。", "我去散步。", 10_000, 12_000),
        ]
        assert run_qc(pairs).status == "PASS"

    def test_blocking_issue_overrides_warnings(self) -> None:
        pairs = [
            make_pair(0, "今日は晴れです。", "今天天气晴朗。", 1000, 20_000),
            make_pair(1, "散歩に行きます。", "译文：我去散步。", 20_000, 22_000),
        ]
        report = run_qc(pairs)
        assert report.status == "NEEDS_ATTENTION"
        assert {"ASR_LONG_GAP_OR_STRETCH", "TRANSLATION_WRAPPER"} <= set(codes(report))
