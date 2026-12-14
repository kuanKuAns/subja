"""Unit tests for subja.core.segment (fictional sample text only)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from subja.core.segment import (
    SpeechCue,
    build_sentence_segments,
    build_tight_source_units,
    filter_whisper_hallucinations,
    is_punctuation_only,
    japanese_verb_tail,
    join_whisper_text,
    merge_whisper_fragments,
    regroup_whisper_transcription,
    segment_asr_document,
    split_whisper_span,
    strip_punctuation,
    whisper_groups,
    whisper_pause_seals,
)
from subja.schema import SourceUnitsDocument, VadSpan
from tests.helpers import document, segment

Unit = tuple[str, int, int]


def units(*items: tuple[str, int, int]) -> list[Unit]:
    """Build consecutive units from ``(text, duration_ms, gap_before_ms)``."""
    out: list[Unit] = []
    now = 0
    for text, duration, gap in items:
        now += gap
        out.append((text, now, now + duration))
        now += duration
    return out


def texts(groups: list[list[Unit]]) -> list[list[str]]:
    return [[u[0] for u in group] for group in groups]


def filler(n: int, tail: str = "") -> str:
    base = "朝の散歩道で小さな花を見つけた" * 6
    return base[: n - len(tail)] + tail


class TestPunctuation:
    @pytest.mark.parametrize("text", ["。", "…", "！？", " 、 ", "「」", "?!", "。」"])
    def test_punctuation_only(self, text: str) -> None:
        assert is_punctuation_only(text)

    @pytest.mark.parametrize("text", ["", "   ", "あ。", "。a", "123", "ー"])
    def test_not_punctuation_only(self, text: str) -> None:
        assert not is_punctuation_only(text)

    def test_strip_punctuation(self) -> None:
        assert strip_punctuation(" 「こんにちは」。 ") == "こんにちは"
        assert strip_punctuation("，，、") == ""

    def test_join_whisper_text(self) -> None:
        assert join_whisper_text("今日は", "晴れ", True) == "今日は晴れ"
        assert join_whisper_text("good", "morning", False) == "good morning"
        assert join_whisper_text("good", ".", False) == "good."
        assert join_whisper_text("see (", "note", False) == "see (note"


class TestHallucinationFilter:
    def test_drops_credit_lines(self) -> None:
        cues = [
            ("字幕作成: テスト太郎", 0, 1000),
            ("Subtitles by the Example community", 1100, 2000),
            ("Transcribed by Someone", 2100, 3000),
            ("www.amara.org", 3100, 4000),
            ("今日は晴れですね", 4100, 5000),
        ]
        assert filter_whisper_hallucinations(cues) == [("今日は晴れですね", 4100, 5000)]

    def test_repeated_closing_is_dropped_but_a_single_one_is_kept(self) -> None:
        single = [("今日はここまで", 0, 1000), ("ご視聴ありがとうございました", 1100, 2000)]
        assert filter_whisper_hallucinations(single) == single
        doubled = [
            ("ご視聴ありがとうございました。", 0, 1000),
            ("視聴いただきありがとうございました", 1100, 2000),
            ("次の話題です", 2100, 3000),
        ]
        assert filter_whisper_hallucinations(doubled) == [("次の話題です", 2100, 3000)]

    def test_three_identical_short_cues_collapse_to_the_first(self) -> None:
        cues = [("はい", 0, 300), ("はい", 400, 700), ("はい", 800, 1100), ("次です", 1200, 1800)]
        assert filter_whisper_hallucinations(cues) == [("はい", 0, 300), ("次です", 1200, 1800)]

    def test_thank_you_for_watching_loop_is_removed_entirely(self) -> None:
        cues = [(" Thank you for watching!", i * 1000, i * 1000 + 900) for i in range(3)]
        cues.append((" See you next time.", 4000, 5000))
        assert filter_whisper_hallucinations(cues) == [(" See you next time.", 4000, 5000)]

    def test_looping_garbage_is_removed(self) -> None:
        cues = [("あいあいあいあいあいあいあい", 0, 2000), ("ちゃんとした文章です", 2100, 3000)]
        assert filter_whisper_hallucinations(cues) == [("ちゃんとした文章です", 2100, 3000)]

    def test_regular_text_is_untouched_and_ordered(self) -> None:
        cues = [("今日は晴れ", 0, 800), ("明日は雨", 900, 1700), ("今日は晴れ", 1800, 2600)]
        assert filter_whisper_hallucinations(cues) == cues


class TestSplitWhisperSpan:
    def test_short_fast_span_is_unchanged(self) -> None:
        span = units(("今日は", 800, 0), ("いい天気です", 1200, 0))
        assert split_whisper_span(span, True, "tight") == [span]

    def test_long_japanese_span_splits_after_a_clause_comma(self) -> None:
        span = units(
            ("新しい町に着いたので", 1800, 0),
            ("まずは宿を探して、", 1800, 0),
            ("それから市場へ向かい", 1800, 0),
            ("おいしい果物を買いました", 1800, 0),
        )
        assert texts(split_whisper_span(span, True, "tight")) == [
            ["新しい町に着いたので", "まずは宿を探して、"],
            ["それから市場へ向かい", "おいしい果物を買いました"],
        ]

    def test_split_pieces_cover_the_span_in_order(self) -> None:
        span = units(*[(filler(12), 1500, 0) for _ in range(8)])
        pieces = split_whisper_span(span, True, "tight")
        assert len(pieces) > 1
        assert [u for piece in pieces for u in piece] == span
        assert all(piece[-1][2] - piece[0][1] <= 5500 for piece in pieces)

    def test_katakana_runs_are_not_cut(self) -> None:
        # The pause after "ゲーム" falls between two katakana characters and must be skipped.
        risky = units(
            ("朝は新しいゲーム", 1800, 0),
            ("クリアの話を", 1800, 900),
            ("してから", 1800, 700),
            ("散歩に出かけます", 1800, 0),
        )
        assert texts(split_whisper_span(risky, True, "tight"))[0] == ["朝は新しいゲーム", "クリアの話を"]
        # The same layout with a hiragana boundary is free to cut at the first pause.
        safe = units(
            ("朝は新しいゲームを", 1800, 0),
            ("クリアの話を", 1800, 900),
            ("してから", 1800, 700),
            ("散歩に出かけます", 1800, 0),
        )
        assert texts(split_whisper_span(safe, True, "tight"))[0] == ["朝は新しいゲームを"]

    def test_kanji_followed_by_okurigana_is_not_cut(self) -> None:
        span = units(
            ("昨日の夜に見", 1800, 0),
            ("た映画の話を", 1800, 900),
            ("してから", 1800, 700),
            ("散歩に出かけます", 1800, 0),
        )
        assert texts(split_whisper_span(span, True, "tight"))[0] == ["昨日の夜に見", "た映画の話を"]

    def test_tight_japanese_never_strands_a_verb_tail(self) -> None:
        span = units(("明日は友達と公園で", 2500, 0), ("遊ぶ予定", 2000, 0), ("です", 1500, 800))
        assert texts(split_whisper_span(span, True, "tight")) == [["明日は友達と公園で", "遊ぶ予定", "です"]]
        # Without tight pacing the pause is a legal cut point.
        assert texts(split_whisper_span(span, True, "sentence")) == [
            ["明日は友達と公園で", "遊ぶ予定"],
            ["です"],
        ]

    def test_english_span_splits_at_clause_punctuation(self) -> None:
        span = [
            (" we went to the market and", 0, 2500),
            (" bought some fresh bread,", 2500, 5000),
            (" then it was time", 5000, 7000),
            (" to head back home", 7000, 9000),
        ]
        assert texts(split_whisper_span(span, False, "tight")) == [
            [" we went to the market and", " bought some fresh bread,"],
            [" then it was time", " to head back home"],
        ]

    def test_english_span_with_too_few_words_is_kept_whole(self) -> None:
        span = [(" hello", 0, 3000), (" world", 3000, 7000)]
        assert split_whisper_span(span, False, "tight") == [span]


class TestPauseSealsAndGroups:
    def test_tight_japanese_only_seals_mid_pauses_when_long(self) -> None:
        buffer = units(("今日はとても天気が良くて", 2000, 0))
        mid = [("散歩に出かけたいです", 2800, 4500)]  # 800ms gap
        assert whisper_pause_seals(buffer, mid, True) is False
        assert whisper_pause_seals(buffer, mid, False) is True
        assert whisper_pause_seals(buffer, [("散歩", 3000, 3500)], True) is True  # 1000ms gap
        assert whisper_pause_seals(buffer, [("散歩", 2600, 3500)], False) is False  # 600ms gap

    def test_tight_japanese_mid_pause_seals_when_over_the_length_cap(self) -> None:
        buffer = units((filler(40), 3000, 0))
        nxt = [(filler(30), 3800, 5000)]
        assert whisper_pause_seals(buffer, nxt, True) is True

    def test_groups_break_at_sentence_ends(self) -> None:
        stream = units(("今日は晴れです。", 1500, 0), ("散歩に行きます", 1500, 0))
        assert texts(whisper_groups(stream, True, "tight")) == [["今日は晴れです。"], ["散歩に行きます"]]

    def test_short_buffers_are_not_sealed_by_pauses(self) -> None:
        stream = units(("はい", 300, 0), ("そうです", 500, 1200))
        assert texts(whisper_groups(stream, True, "tight")) == [["はい", "そうです"]]

    @pytest.mark.parametrize("left, right, duration", [
        ("青く光っているレー", "ザーが見える", 800),
        ("灯台から小さな船を見", "たと聞いた", 800),
        ("灯台の光が見える", "よ!", 100),
    ])
    def test_word_and_tiny_tail_survive_shorter_pause_seals(self, left, right, duration) -> None:
        for gap, expected in [(1200, [[left, right]]), (2000, [[left], [right]])]:
            stream = units((left, 1200, 0), (right, duration, gap))
            assert texts(whisper_groups(stream, True, "tight")) == expected


class TestVerbTailAndMerge:
    def test_verb_tail_detection(self) -> None:
        assert japanese_verb_tail("そうですが")
        assert japanese_verb_tail("です。")
        assert not japanese_verb_tail("今日は天気がいいですが")  # longer than 6 characters
        assert not japanese_verb_tail("")

    def test_tight_pacing_pulls_a_trailing_verb_tail_into_the_previous_cue(self) -> None:
        cues = [("明日は友達と公園で遊ぶ予定", 0, 3000), ("そうですが", 3200, 4400)]
        assert merge_whisper_fragments(cues, True, "tight") == [("明日は友達と公園で遊ぶ予定そうですが", 0, 4400)]
        assert merge_whisper_fragments(cues, True, "sentence") == cues

    def test_verb_tail_is_not_pulled_across_a_sentence_end(self) -> None:
        cues = [("明日は友達と公園で遊ぶ予定です。", 0, 3000), ("そうですが", 3200, 4400)]
        assert merge_whisper_fragments(cues, True, "tight") == cues

    def test_verb_tail_pull_respects_the_350ms_pause(self) -> None:
        cues = [("月の裏で船を待つ予定", 0, 1500), ("そうですが", 1850, 2650)]
        assert merge_whisper_fragments(cues, True, "tight") == cues

    def test_short_fragments_merge_with_the_closest_neighbour(self) -> None:
        cues = [("今日は", 0, 300), ("晴れ", 350, 700), ("ですね", 800, 1600)]
        assert merge_whisper_fragments(cues, True, "tight") == [("今日は晴れですね", 0, 1600)]

    def test_trailing_and_leading_punctuation_cues_are_absorbed(self) -> None:
        trailing = [("今日は晴れですね。", 0, 1600), ("、", 1650, 1700)]
        assert merge_whisper_fragments(trailing, True, "tight") == [("今日は晴れですね。、", 0, 1700)]
        leading = [("、", 0, 100), ("今日は晴れですね", 150, 1600)]
        assert merge_whisper_fragments(leading, True, "tight") == [("、今日は晴れですね", 0, 1600)]

    def test_completed_sentence_does_not_swallow_the_next_fragment(self) -> None:
        cues = [("今日は晴れですね。", 0, 1600), ("よかった", 1700, 2900)]
        assert merge_whisper_fragments(cues, True, "tight") == cues

    def test_merge_is_pure(self) -> None:
        cues = [("今日は", 0, 300), ("晴れ", 350, 700)]
        snapshot = list(cues)
        merge_whisper_fragments(cues, True, "tight")
        assert cues == snapshot

    def test_a_cap_prevents_merging_distant_fragments(self) -> None:
        cues = [("おはよう", 0, 300), ("ございます", 2000, 3000)]
        assert merge_whisper_fragments(cues, True, "tight") == cues


class TestRegroupWhisperTranscription:
    def test_long_pause_between_segments_makes_separate_cues(self) -> None:
        doc = document(
            segment([("今日はいい天気ですね。", 1000, 3000)]),
            segment([("散歩に行きましょう", 4200, 6000)]),
        )
        cues = regroup_whisper_transcription(doc, "tight")
        assert [(c.text, c.start_ms, c.end_ms, c.source_segment_indices) for c in cues] == [
            ("今日はいい天気ですね。", 1000, 3000, (0,)),
            ("散歩に行きましょう", 4200, 6000, (1,)),
        ]

    def test_continuing_sentence_across_segments_is_one_cue(self) -> None:
        doc = document(segment([("今日は天気が", 1000, 2500)]), segment([("とてもいいです", 2600, 4200)]))
        cues = regroup_whisper_transcription(doc, "tight")
        assert [(c.text, c.start_ms, c.end_ms, c.source_segment_indices) for c in cues] == [
            ("今日は天気がとてもいいです", 1000, 4200, (0, 1))
        ]

    @pytest.mark.parametrize("gap, sentence_count", [(500, 1), (800, 2)])
    def test_mid_length_pause_depends_on_pacing(self, gap, sentence_count) -> None:
        doc = document(
            segment([("灯台の光を目印に", 1000, 3000)]),
            segment([("月の港へ向かう", 3000 + gap, 5500)]),
        )
        tight = regroup_whisper_transcription(doc, "tight")
        sentence = regroup_whisper_transcription(doc, "sentence")
        assert [c.text for c in tight] == ["灯台の光を目印に", "月の港へ向かう"]
        assert len(sentence) == sentence_count
        assert "".join(c.text for c in sentence) == "灯台の光を目印に月の港へ向かう"

    @pytest.mark.parametrize("span_gap, vad_map", [
        (350, ()),
        (210, (VadSpan(0, 990, 0, 990), VadSpan(1190, 1800, 1390, 2000))),
    ])
    def test_tight_preserves_a_pause_between_short_unpunctuated_cues(self, span_gap, vad_map) -> None:
        doc = document(segment([("月の町", 0, 1080)]), segment([("星の港", 1080 + span_gap, 2000)]))
        # Keep the span timing so the second case exercises a VAD gap larger than the visible gap.
        doc = replace(doc, vad_map=vad_map)
        assert [c.text for c in regroup_whisper_transcription(doc)] == ["月の町", "星の港"]

    def test_ellipsis_seals_a_tight_cue_at_the_l1_boundary(self) -> None:
        doc = document(segment([("月の町…」", 0, 1000)]), segment([("星の港", 1100, 2100)]))
        assert [c.text for c in regroup_whisper_transcription(doc)] == ["月の町…」", "星の港"]

    @pytest.mark.parametrize("chunk_size", [2, 6])
    def test_tight_continuous_speech_splits_at_safe_boundaries(self, chunk_size) -> None:
        words = ["月のレー", "ザーを調べて", "港で船を見", "た朝の話", "星へ出発", "月の駅前"]
        stream = units(*[(text, 2000, 0) for text in words])
        doc = document(*(segment(stream[i:i + chunk_size]) for i in range(0, len(stream), chunk_size)))
        cues = regroup_whisper_transcription(doc)
        assert "".join(c.text for c in cues) == "".join(words)
        assert all(c.end_ms - c.start_ms <= 7000 for c in cues)
        assert not any(c.text.endswith(("レー", "船を見")) for c in cues)

    def test_tight_padding_keeps_a_7000ms_cue_within_the_cap(self) -> None:
        doc = document(segment([("月の港から灯台を眺める", 100, 7100)], seg_from=0, seg_to=7200))
        [cue] = regroup_whisper_transcription(doc)
        assert (cue.start_ms, cue.end_ms) == (100, 7100)

    def test_tiny_trailing_particle_attaches_after_a_segment_pause(self) -> None:
        doc = document(segment([("灯台に着いた", 0, 1200)]), segment([("よ!", 1650, 1750)]))
        [cue] = regroup_whisper_transcription(doc)
        assert (cue.text, cue.start_ms, cue.end_ms, cue.source_segment_indices) == (
            "灯台に着いたよ!", 0, 1750, (0, 1),
        )

    def test_padding_is_limited_by_the_whisper_segment(self) -> None:
        doc = document(
            segment([("おはようございます", 1000, 1900)], seg_from=1000, seg_to=1950),
            segment([("よろしくお願いします", 3000, 4000)], seg_from=2990, seg_to=4030),
        )
        cues = regroup_whisper_transcription(doc, "tight")
        assert [(c.start_ms, c.end_ms) for c in cues] == [(1000, 1950), (2990, 4030)]

    def test_cues_never_overlap_and_have_positive_duration(self) -> None:
        doc = document(
            segment([("おはよう", 1000, 1500)], seg_from=900, seg_to=1700),
            segment([("ございます", 1500, 2100)], seg_from=1400, seg_to=2300),
            segment([("今日もよろしく", 2200, 3100)], seg_from=2100, seg_to=3200),
        )
        cues = regroup_whisper_transcription(doc, "sentence")
        assert all(c.start_ms < c.end_ms for c in cues)
        assert all(cues[i].end_ms <= cues[i + 1].start_ms for i in range(len(cues) - 1))

    def test_english_segments_join_with_a_space_and_split_at_sentence_ends(self) -> None:
        doc = document(
            segment([(" we went to the market", 0, 2000)]),
            segment([(" and bought bread.", 2100, 3500)]),
            segment([(" Then we left.", 5000, 6000)]),
            language="en",
        )
        cues = regroup_whisper_transcription(doc, "tight")
        assert [(c.text, c.start_ms, c.end_ms) for c in cues] == [
            ("we went to the market and bought bread.", 0, 3500),
            ("Then we left.", 5000, 6000),
        ]

    def test_english_words_split_across_segments_get_a_separator(self) -> None:
        doc = document(segment([(" Hello", 0, 500)]), segment([("there", 500, 900)]), language="en")
        assert [c.text for c in regroup_whisper_transcription(doc, "tight")] == ["Hello there"]

    def test_closing_punctuation_stays_with_the_previous_cue(self) -> None:
        doc = document(segment([("今日は晴れですか", 0, 1500), ("？", 1500, 1600)]), segment([("」はい", 1700, 2500)]))
        cues = regroup_whisper_transcription(doc, "tight")
        assert [c.text for c in cues] == ["今日は晴れですか？」", "はい"]

    def test_empty_document_gives_no_cues(self) -> None:
        doc = document(segment([("あ", 0, 100)]))
        empty = type(doc)(
            schema_version=doc.schema_version,
            language="ja",
            source_kind="whisper",
            duration_ms=0,
            timing_quality=doc.timing_quality,
            segments=(),
            spans=(),
        )
        assert regroup_whisper_transcription(empty, "tight") == []

    def test_invalid_pacing_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            regroup_whisper_transcription(document(segment([("あ", 0, 100)])), "fast")  # type: ignore[arg-type]


def cue(text: str, start: int, end: int, *segments: int) -> SpeechCue:
    return SpeechCue(text, start, end, tuple(segments))


class TestBuildSentenceSegments:
    def test_seals_at_a_sentence_end(self) -> None:
        cues = [cue("今日は晴れです。", 0, 1000, 0), cue("散歩します", 1100, 2000, 1)]
        units_, anchors = build_sentence_segments(cues, "ja")
        assert [(u.id, u.index, u.text, u.mode) for u in units_] == [
            ("u-000001", 0, "今日は晴れです。", "sentence"),
            ("u-000002", 1, "散歩します", "sentence"),
        ]
        assert anchors == ()

    def test_gap_of_800ms_seals_but_799ms_does_not(self) -> None:
        near = build_sentence_segments([cue("今日は", 0, 500), cue("晴れです", 1299, 2000)], "ja")[0]
        assert [u.text for u in near] == ["今日は晴れです"]
        far = build_sentence_segments([cue("今日は", 0, 500), cue("晴れです", 1300, 2000)], "ja")[0]
        assert [u.text for u in far] == ["今日は", "晴れです"]

    def test_anchors_record_boundaries_with_char_ratio_and_gap(self) -> None:
        cues = [
            cue("今日は", 0, 500, 0),
            cue("とても", 600, 1100, 1),
            cue("いい天気です", 1150, 2000, 1, 2),
        ]
        units_, pause_anchors = build_sentence_segments(cues, "ja")
        (unit,) = units_
        assert unit.text == "今日はとてもいい天気です"
        assert [(a.t_ms, a.char_ratio, a.gap_ms) for a in unit.anchors] == [
            (550, 0.25, 100),
            (1125, 0.5, 50),
        ]
        assert unit.source_segment_indices == (0, 1, 2)
        assert pause_anchors == (550, 1125)

    def test_sixty_five_character_cap_cuts_at_the_last_unit_without_natural_boundary(self) -> None:
        cues = [cue(filler(20), i * 2100, i * 2100 + 2000) for i in range(4)]
        units_, _ = build_sentence_segments(cues, "ja")
        assert [len(u.text) for u in units_] == [60, 20]

    def test_cap_backtracks_to_a_natural_comma_boundary(self) -> None:
        cues = [
            cue(filler(20), 0, 2000),
            cue(filler(20, "、"), 2100, 4100),
            cue(filler(20), 4200, 6200),
            cue(filler(20), 6300, 8300),
        ]
        units_, _ = build_sentence_segments(cues, "ja")
        assert [len(u.text) for u in units_] == [40, 40]
        assert units_[0].text.endswith("、")

    def test_ten_second_cap_splits_long_runs(self) -> None:
        cues = [cue("前半の話です", 0, 6000), cue("後半の話です", 6100, 12000)]
        units_, _ = build_sentence_segments(cues, "ja")
        assert [u.text for u in units_] == ["前半の話です", "後半の話です"]

    def test_english_sentence_end_and_spacing(self) -> None:
        cues = [cue("we went home.", 0, 1500), cue("it rained", 1600, 2500), cue("all night", 2600, 3500)]
        units_, _ = build_sentence_segments(cues, "en")
        assert [u.text for u in units_] == ["we went home.", "it rained all night"]
        assert all(u.language == "en" for u in units_)

    def test_output_forms_a_valid_source_units_document(self) -> None:
        cues = [cue("今日は晴れです。", 0, 1000, 0), cue("散歩します", 1100, 2000, 1)]
        units_, anchors = build_sentence_segments(cues, "ja")
        SourceUnitsDocument(language="ja", mode="sentence", units=units_, pause_anchors_ms=anchors)

    def test_no_cues(self) -> None:
        assert build_sentence_segments([], "ja") == ((), ())


class TestSourceUnitEntryPoints:
    def test_tight_units(self) -> None:
        cues = [cue("今日は晴れです。", 0, 1000, 0), cue("散歩します", 1100, 2000, 1)]
        units_, anchors = build_tight_source_units(cues, "ja")
        assert [(u.id, u.mode, u.source_segment_indices, u.anchors) for u in units_] == [
            ("u-000001", "tight", (0,), ()),
            ("u-000002", "tight", (1,), ()),
        ]
        assert anchors == ()

    @pytest.mark.parametrize("gap, sentence_count", [(500, 1), (800, 2)])
    def test_segment_asr_document_dispatches_on_mode(self, gap, sentence_count) -> None:
        doc = document(
            segment([("灯台の光を目印に", 1000, 3000)]),
            segment([("月の港へ向かう", 3000 + gap, 5500)]),
        )
        tight, tight_anchors = segment_asr_document(doc, "tight")
        sentence, sentence_anchors = segment_asr_document(doc, "sentence")
        assert [u.mode for u in tight] == ["tight", "tight"] and tight_anchors == ()
        assert [u.mode for u in sentence] == ["sentence"] * sentence_count
        assert sentence_anchors == ()
        # the tight result is a valid L2 container
        SourceUnitsDocument(language="ja", mode="tight", units=tight)

    def test_invalid_mode(self) -> None:
        with pytest.raises(ValueError):
            segment_asr_document(document(segment([("あ", 0, 100)])), "bogus")  # type: ignore[arg-type]
