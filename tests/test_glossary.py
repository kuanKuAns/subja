"""Unit tests for subja.core.glossary (fictional sample text only)."""

from __future__ import annotations

import pytest

from subja.core.glossary import (
    MAX_GLOSSARY_ENTRIES,
    MODEL_CONTROL_TOKENS,
    GlossaryError,
    clean_text,
    format_glossary_section,
    normalize_glossary,
    sanitize_asr_prompt,
)


class TestSanitizeAsrPrompt:
    def test_none_stays_none(self) -> None:
        assert sanitize_asr_prompt(None, "ja") is None

    def test_urls_control_chars_and_whitespace_are_removed(self) -> None:
        raw = "  村の名前\x07、 森\n\tの地図  https://example.test/a?b=1  www.example.test/x  "
        assert sanitize_asr_prompt(raw, "ja") == "村の名前、 森 の地図"

    def test_edge_punctuation_is_trimmed(self) -> None:
        assert sanitize_asr_prompt("「テスト用語」。", "ja") == "テスト用語"
        assert sanitize_asr_prompt("...Alpha, Beta!!", "en") == "Alpha, Beta"

    def test_length_limits_depend_on_language(self) -> None:
        text = "あ" * 200
        assert len(sanitize_asr_prompt(text, "ja") or "") == 80
        assert len(sanitize_asr_prompt("a" * 200, "en") or "") == 120

    def test_truncated_text_has_its_trailing_punctuation_trimmed(self) -> None:
        text = "あ" * 79 + "、" + "い" * 10
        assert sanitize_asr_prompt(text, "ja") == "あ" * 79

    def test_empty_after_cleaning_is_none(self) -> None:
        assert sanitize_asr_prompt("  。。。  ", "ja") is None
        assert sanitize_asr_prompt("https://example.test/only", "en") is None

    def test_non_string_is_rejected(self) -> None:
        with pytest.raises(GlossaryError, match="INVALID_ASR_PROMPT"):
            sanitize_asr_prompt(123, "ja")  # type: ignore[arg-type]


class TestNormalizeGlossary:
    def test_basic_entries_are_cleaned(self) -> None:
        raw = [
            {"src": " 青い港 ", "dst": "蓝港", "note": " 地名\n"},
            {"src": "ルナ", "dst": "露娜"},
            {"src": "モモ", "dst": "桃桃", "note": "   "},
        ]
        assert normalize_glossary(raw) == [
            {"src": "青い港", "dst": "蓝港", "note": "地名"},
            {"src": "ルナ", "dst": "露娜"},
            {"src": "モモ", "dst": "桃桃"},
        ]

    def test_duplicates_and_empty_entries_are_skipped(self) -> None:
        raw = [
            {"src": "ルナ", "dst": "露娜"},
            {"src": "ルナ", "dst": "另一个"},
            {"src": "", "dst": "空"},
            {"src": "空", "dst": "  "},
        ]
        assert normalize_glossary(raw) == [{"src": "ルナ", "dst": "露娜"}]

    def test_empty_list_is_valid(self) -> None:
        assert normalize_glossary([]) == []

    def test_forty_entries_are_accepted(self) -> None:
        raw = [{"src": f"語{i}", "dst": f"词{i}"} for i in range(MAX_GLOSSARY_ENTRIES)]
        assert len(normalize_glossary(raw, strict=True)) == 40

    def test_entries_beyond_forty_are_ignored_by_default(self) -> None:
        raw = [{"src": f"語{i}", "dst": f"词{i}"} for i in range(55)]
        result = normalize_glossary(raw)
        assert len(result) == 40
        assert result[-1]["src"] == "語39"

    def test_strict_mode_rejects_more_than_forty_entries(self) -> None:
        raw = [{"src": f"語{i}", "dst": f"词{i}"} for i in range(41)]
        with pytest.raises(GlossaryError, match="more than 40"):
            normalize_glossary(raw, strict=True)

    @pytest.mark.parametrize(
        ("key", "limit"),
        [("src", 64), ("dst", 64), ("note", 40)],
    )
    def test_field_length_limits(self, key: str, limit: int) -> None:
        ok = {"src": "元", "dst": "译", "note": "注"}
        ok[key] = "あ" * limit
        assert normalize_glossary([ok])[0][key] == "あ" * limit
        bad = dict(ok)
        bad[key] = "あ" * (limit + 1)
        with pytest.raises(GlossaryError, match=f"{key!r}"):
            normalize_glossary([bad])

    @pytest.mark.parametrize("token", MODEL_CONTROL_TOKENS)
    @pytest.mark.parametrize("key", ["src", "dst", "note"])
    def test_model_control_tokens_are_rejected(self, token: str, key: str) -> None:
        entry = {"src": "元", "dst": "译", "note": "注"}
        entry[key] = f"前{token}後"
        with pytest.raises(GlossaryError, match="control token"):
            normalize_glossary([entry])

    @pytest.mark.parametrize(
        "raw",
        [
            {"src": "a", "dst": "b"},
            ["not an object"],
            [{"src": 1, "dst": "b"}],
            [{"src": "a"}],
            [{"src": "a", "dst": "b", "note": 5}],
        ],
    )
    def test_structural_errors(self, raw: object) -> None:
        with pytest.raises(GlossaryError):
            normalize_glossary(raw)

    def test_length_is_counted_after_whitespace_cleanup(self) -> None:
        entry = {"src": "あ" * 64 + "   \n ", "dst": "译"}
        assert normalize_glossary([entry])[0]["src"] == "あ" * 64


class TestFormatting:
    def test_empty_glossary_renders_nothing(self) -> None:
        assert format_glossary_section([], "只读术语表") == ""
        assert format_glossary_section(None, "Read-only glossary") == ""

    def test_entries_with_and_without_notes(self) -> None:
        glossary = [{"src": "青い港", "dst": "蓝港", "note": "地名"}, {"src": "ルナ", "dst": "露娜"}]
        assert format_glossary_section(glossary, "只读术语表") == "\n只读术语表:\n青い港 -> 蓝港 (地名)\nルナ -> 露娜"

    def test_clean_text_collapses_whitespace_and_drops_controls(self) -> None:
        assert clean_text(" a\x00b \n\t c ") == "ab c"
