"""Unit tests for subja.core.timeline (fictional sample text only)."""

from __future__ import annotations

import pytest

from subja.core.timeline import (
    TimelineError,
    build_asr_document,
    has_whisper_tokens,
    parse_whisper_vad_map,
    remap_vad_timestamp,
    restore_whisper_times,
    sentence_end,
    vad_tuples_to_spans,
    whisper_length,
    whisper_units,
    whisper_units_with_stats,
)
from subja.schema import AsrDocument, read_json_file, write_json_file
from tests.helpers import document, payload, segment, token


class TestParseVadMap:
    def test_parses_and_sorts_millisecond_tuples(self) -> None:
        log = "\n".join(
            [
                "whisper_vad: noise line",
                "vad_segment_info: orig_start: 12.500, orig_end: 14.000, vad_start: 3.000, vad_end: 4.500",
                "vad_segment_info: orig_start: 1.0, orig_end: 3.25, vad_start: 0.0, vad_end: 2.25",
            ]
        )
        assert parse_whisper_vad_map(log) == [
            (0, 2250, 1000, 3250),
            (3000, 4500, 12500, 14000),
        ]

    def test_rejects_inverted_or_degenerate_entries(self) -> None:
        log = "\n".join(
            [
                "vad_segment_info: orig_start: 1.0, orig_end: 2.0, vad_start: 5.0, vad_end: 5.0",
                "vad_segment_info: orig_start: 9.0, orig_end: 2.0, vad_start: 0.0, vad_end: 1.0",
                "vad_segment_info: orig_start: 2.0, orig_end: 2.0, vad_start: 0.0, vad_end: 1.0",
            ]
        )
        # equal orig bounds are kept by the parser, the other two are dropped
        assert parse_whisper_vad_map(log) == [(0, 1000, 2000, 2000)]

    def test_empty_or_unrelated_log(self) -> None:
        assert parse_whisper_vad_map("") == []
        assert parse_whisper_vad_map("system_info: n_threads = 4\n") == []

    def test_spans_conversion_drops_degenerate_and_overlapping(self) -> None:
        spans = vad_tuples_to_spans(
            [(0, 1000, 100, 1100), (500, 900, 1200, 1300), (1000, 2000, 1500, 1500), (1000, 2000, 1500, 2500)]
        )
        assert [(s.vad_start_ms, s.orig_start_ms) for s in spans] == [(0, 100), (1000, 1500)]
        assert vad_tuples_to_spans(None) == ()


class TestRemap:
    VAD = [(0, 1000, 5000, 6000), (1000, 2000, 9000, 10000)]

    def test_empty_map_is_identity(self) -> None:
        assert remap_vad_timestamp(1234, []) == 1234
        assert remap_vad_timestamp(1234, None) == 1234

    def test_linear_inside_pieces_and_clamping(self) -> None:
        assert remap_vad_timestamp(-5, self.VAD) == 5000
        assert remap_vad_timestamp(500, self.VAD) == 5500
        assert remap_vad_timestamp(1500, self.VAD) == 9500
        assert remap_vad_timestamp(2500, self.VAD) == 10000

    def test_padding_between_pieces_interpolates_the_original_gap(self) -> None:
        vad = [(0, 1000, 5000, 6000), (1200, 2200, 9000, 10000)]
        assert remap_vad_timestamp(1100, vad) == 7500

    def test_restore_keeps_splice_padding_close_to_speech(self) -> None:
        vad = [(0, 1000, 5000, 6000), (1200, 2200, 21000, 22000)]
        tokens = [("月", 1020, 1100), ("星", 1101, 1180)]
        assert restore_whisper_times(tokens, 6000, 21000, vad) == [
            ("月", 6020, 6100), ("星", 20901, 20980),
        ]
        assert restore_whisper_times(tokens[:1], 6000, 6100, vad) == [("月", 6020, 6100)]

    def test_restore_uses_vad_map_when_it_fits_the_segment_better(self) -> None:
        tokens = [("今日は", 0, 800), ("晴れ", 800, 1500)]
        restored = restore_whisper_times(tokens, 10000, 11500, [(0, 1500, 10000, 11500)])
        assert restored == [("今日は", 10000, 10800), ("晴れ", 10800, 11500)]

    def test_restore_keeps_tokens_already_inside_the_segment(self) -> None:
        tokens = [("今日は", 10000, 10800), ("晴れ", 10800, 11500)]
        assert restore_whisper_times(tokens, 10000, 11500, [(0, 1500, 10000, 11500)]) == tokens

    def test_restore_without_vad_log_rescales_collapsed_tokens(self) -> None:
        tokens = [("あ", 0, 500), ("い", 500, 1000)]
        assert restore_whisper_times(tokens, 4000, 6000, None) == [("あ", 4000, 5000), ("い", 5000, 6000)]
        # a known-empty VAD map must not trigger the rescale fallback
        assert restore_whisper_times(tokens, 4000, 6000, []) == tokens

    def test_restore_ignores_open_ended_segments(self) -> None:
        tokens = [("あ", 0, 500)]
        assert restore_whisper_times(tokens, 4000, None, [(0, 500, 9000, 9500)]) == tokens


class TestWhisperUnits:
    def test_filters_special_tokens_and_control_characters(self) -> None:
        seg = segment(
            [("[_BEG_]", 0, 0), ("今日は\x07", 0, 500), ("[BLANK_AUDIO]", 500, 600), ("晴れ", 600, 1000)]
        )
        seg["tokens"].append(token("<|endoftext|>", 1000, 1000, 50257))
        assert whisper_units(seg, True, 0, 1000) == [("今日は", 0, 500), ("晴れ", 600, 1000)]

    def test_japanese_closing_punctuation_attaches_to_previous_unit(self) -> None:
        seg = segment([("今日は", 0, 500), ("晴れ。", 500, 1000), ("」", 1000, 1100), ("明日も", 1100, 1500)])
        assert whisper_units(seg, True, 0, 1500) == [
            ("今日は", 0, 500),
            ("晴れ。」", 500, 1100),
            ("明日も", 1100, 1500),
        ]

    def test_japanese_sentence_punctuation_inside_a_token_is_split_off(self) -> None:
        seg = segment([("終わった。次へ", 0, 900)])
        texts = [u[0] for u in whisper_units(seg, True, 0, 900)]
        assert texts == ["終わった。", "次へ"]

    def test_english_words_keep_leading_spaces_and_attach_punctuation(self) -> None:
        seg = segment([(" Hello", 0, 300), (" world", 300, 600), (".", 600, 650), (" Next", 650, 900)])
        assert whisper_units(seg, False, 0, 900) == [
            (" Hello", 0, 300),
            (" world.", 300, 650),
            (" Next", 650, 900),
        ]

    def test_segment_without_tokens_falls_back_to_the_segment_itself(self) -> None:
        seg = {"offsets": {"from": 100, "to": 900}, "text": "字幕だけの行"}
        assert whisper_units(seg, True, 100, 900) == [("字幕だけの行", 100, 900)]

    def test_token_times_are_clamped_to_the_segment(self) -> None:
        seg = segment([("あいう", 50, 400), ("えお", 400, 1200)], seg_from=100, seg_to=1000)
        assert whisper_units(seg, True, 100, 1000) == [("あいう", 100, 400), ("えお", 400, 1000)]

    def test_broken_utf8_is_merged_and_recovered_from_segment_text(self) -> None:
        seg = segment(
            [("猫", 0, 300), ("\ufffd", 300, 400), ("\ufffd", 400, 500), ("好き", 500, 900)],
            text="猫が好き",
        )
        assert whisper_units(seg, True, 0, 900) == [("猫", 0, 300), ("が", 300, 500), ("好き", 500, 900)]

    def test_unrecoverable_broken_utf8_is_dropped(self) -> None:
        seg = segment([("猫", 0, 300), ("\ufffd", 300, 400)], text="猫\ufffd")
        assert whisper_units(seg, True, 0, 400) == [("猫", 0, 300)]

    def test_leading_stretch_is_clamped_and_packed_against_the_next_unit(self) -> None:
        seg = segment([("えっ", 0, 4000), ("本当ですか", 4000, 5000)])
        units, clamped = whisper_units_with_stats(seg, True, 0, 5000)
        assert units == [("えっ", 3400, 4000), ("本当ですか", 4000, 5000)]
        assert clamped == 1

    def test_consecutive_stretched_units_are_all_clamped(self) -> None:
        seg = segment([("あ", 0, 3000), ("い", 3000, 6000), ("本当に面白いですね", 6000, 9000)])
        units, clamped = whisper_units_with_stats(seg, True, 0, 9000)
        assert units == [("あ", 5200, 5600), ("い", 5600, 6000), ("本当に面白いですね", 6000, 9000)]
        assert clamped == 2

    def test_normal_durations_are_left_alone(self) -> None:
        seg = segment([("ゆっくり", 0, 2400), ("話します", 2400, 4000)])
        units, clamped = whisper_units_with_stats(seg, True, 0, 4000)
        assert units == [("ゆっくり", 0, 2400), ("話します", 2400, 4000)]
        assert clamped == 0

    def test_malformed_token_raises(self) -> None:
        with pytest.raises(TimelineError):
            whisper_units({"tokens": [{"offsets": {"from": 0, "to": 1}}]}, True, 0, 1)
        with pytest.raises(TimelineError):
            whisper_units({"tokens": [{"text": "あ", "offsets": {"from": "0", "to": 1}}]}, True, 0, 1)


class TestTextHelpers:
    def test_whisper_length(self) -> None:
        assert whisper_length("今日は 晴れ", True) == 5
        assert whisper_length("  two words ", False) == 9

    def test_sentence_end(self) -> None:
        assert sentence_end("終わりです。」", True)
        assert not sentence_end("途中で、", True)
        assert sentence_end("It works.", False)
        assert sentence_end('He said "stop!"', False)
        assert not sentence_end("Ask Dr.", False)
        assert not sentence_end("no end", False)


class TestBuildAsrDocument:
    def test_builds_segments_spans_and_timing_quality(self) -> None:
        doc = document(
            segment([("今日は", 100, 600), ("晴れです。", 600, 1500)]),
            segment([("[_BEG_]", 1500, 1500)]),
            segment([("散歩に行く", 2000, 3000)]),
        )
        assert [s.index for s in doc.segments] == [0, 1]  # the empty segment is dropped
        assert [(s.start_ms, s.end_ms) for s in doc.segments] == [(100, 1500), (2000, 3000)]
        assert [(s.text, s.start_ms, s.end_ms, s.segment_index) for s in doc.spans] == [
            ("今日は", 100, 600, 0),
            ("晴れです。", 600, 1500, 0),
            ("散歩に行く", 2000, 3000, 1),
        ]
        assert {s.source_kind for s in doc.spans} == {"token_unit"}
        assert doc.segments[0].tokens[0].text == "今日は"
        assert doc.duration_ms == 3000
        quality = doc.timing_quality
        assert (quality.mode, quality.has_tokens, quality.vad_applied) == ("token_raw", True, False)
        assert quality.vad_segments_count == 0 and quality.stretched_clamped_count == 0

    def test_vad_restoration_is_recorded(self) -> None:
        vad = [(0, 1500, 10000, 11500)]
        doc = document(segment([("今日は", 0, 800), ("晴れ", 800, 1500)], seg_from=10000, seg_to=11500), vad_map=vad)
        assert [(s.start_ms, s.end_ms) for s in doc.spans] == [(10000, 10800), (10800, 11500)]
        assert doc.timing_quality.mode == "token_vad_restored"
        assert doc.timing_quality.vad_applied is True
        assert doc.timing_quality.vad_segments_count == 1
        assert len(doc.vad_map) == 1

    def test_segment_only_payload_uses_fallback_spans(self) -> None:
        raw = {"transcription": [{"offsets": {"from": 0, "to": 1500}, "text": "トークンなし"}]}
        doc = build_asr_document(raw, "ja")
        assert doc.timing_quality.mode == "segment_only"
        assert doc.timing_quality.has_tokens is False
        assert [s.source_kind for s in doc.spans] == ["segment_fallback"]
        assert doc.segments[0].tokens == ()

    def test_stretch_clamps_are_counted(self) -> None:
        doc = document(segment([("えっ", 0, 4000), ("本当ですか", 4000, 5000)]))
        assert doc.timing_quality.stretched_clamped_count == 1
        assert doc.spans[0].start_ms == 3400

    def test_zero_length_units_are_made_schema_valid(self) -> None:
        doc = document(segment([("あ", 500, 500), ("い", 500, 900)]))
        spans = [(s.start_ms, s.end_ms) for s in doc.spans]
        assert spans == [(500, 700), (700, 900)]

    @pytest.mark.parametrize("prefix", [
        [("灯台", 800, 1810)],
        [("灯", 800, 1300), ("台", 1300, 1810)],
        [("赤い", 800, 1100), ("灯", 1100, 1400), ("台", 1400, 1810)],
    ])
    def test_leading_prefix_snaps_across_a_long_vad_gap(self, prefix) -> None:
        vad = [(0, 1000, 0, 1000), (1200, 2400, 1800, 3000)]
        doc = document(segment([*prefix, ("が見える", 1810, 2800)]), vad_map=vad)
        assert doc.segments[0].start_ms == doc.spans[0].start_ms == 1800
        assert doc.timing_quality.stretched_clamped_count == len(prefix)
        assert [s.text for s in doc.spans] == [*(u[0] for u in prefix), "が見える"]
        assert all(a.start_ms < a.end_ms == b.start_ms for a, b in zip(doc.spans, doc.spans[1:]))

    def test_leading_prefix_snaps_after_previous_segment_vad_tail_bleed(self) -> None:
        vad = [(0, 900, 100, 1000), (1100, 2150, 1250, 2300)]
        drifting = segment([("月が", 850, 1271), ("昇る", 1280, 2000)])
        assert document(drifting, vad_map=vad).spans[0].start_ms == 850
        doc = document(segment([("星を見た", 200, 1000)]), drifting, vad_map=vad)
        assert [(s.start_ms, s.end_ms) for s in doc.segments] == [(200, 1000), (1250, 2000)]
        assert [(s.start_ms, s.end_ms) for s in doc.spans[1:]] == [(1250, 1271), (1280, 2000)]

    def test_leading_snap_extends_a_single_unit_past_a_blip(self) -> None:
        vad = [(0, 800, 1200, 2000)]
        doc = document(segment([("月だ", 800, 1210)], seg_to=1700), vad_map=vad)
        assert (doc.spans[0].start_ms, doc.spans[0].end_ms) == (1200, 1450)
        assert doc.segments[0].start_ms == 1200

    @pytest.mark.parametrize("tokens, expected", [
        ([("光", 500, 1100), ("る", 1100, 1300)], [(500, 960), (960, 1000)]),
        ([("レ", 500, 1060), ("ーザ", 1060, 1160), ("ー光", 1160, 1300)], [(500, 1000)]),
        ([("カ", 500, 1060), ("タ", 1060, 1160), ("カナ", 1160, 1300)],
         [(500, 920), (920, 947), (947, 1000)]),
    ])
    def test_trailing_spill_packs_tightly_at_the_vad_end(self, tokens, expected) -> None:
        vad = [(0, 1000, 0, 1000), (1200, 2200, 2000, 3000)]
        doc = document(segment(tokens), vad_map=vad)
        assert doc.segments[0].end_ms == 1000
        assert [(s.start_ms, s.end_ms) for s in doc.spans] == expected
        assert "".join(s.text for s in doc.spans) == "".join(t[0] for t in tokens)

    def test_collapsed_trailing_sentence_borrows_time_from_the_head(self) -> None:
        doc = document(segment([("鳥が飛ぶ。", 100, 900), ("月へ", 900, 900), ("行く。", 900, 900)]))
        head, *tail = doc.spans
        assert head.start_ms == 100 and tail[-1].end_ms == 900
        assert head.end_ms == tail[0].start_ms and tail[0].end_ms == tail[1].start_ms
        assert all(s.end_ms - s.start_ms >= 50 for s in tail)

    @pytest.mark.parametrize("vad_end, next_start, duration, expected_end", [
        (700, 800, 1500, 700),
        (1000, 680, 1500, 680),
        (1000, None, 660, 660),
        (1000, None, None, 750),
    ])
    def test_degenerate_segment_expands_within_available_headroom(
        self, vad_end, next_start, duration, expected_end
    ) -> None:
        raw = [segment([("星", 500, 501)])]
        if next_start is not None:
            raw.append(segment([("月が出る", next_start, 1300)]))
        doc = build_asr_document(
            payload(*raw), "ja", vad_map=[(0, vad_end - 100, 100, vad_end)], duration_ms=duration
        )
        assert doc.segments[0].end_ms == doc.spans[0].end_ms == expected_end
        if next_start is not None:
            assert expected_end <= doc.segments[1].start_ms == doc.spans[1].start_ms

    def test_all_timestamps_are_plain_ints_and_document_roundtrips(self, tmp_path) -> None:
        raw = payload(segment([("今日は", 100, 600), ("晴れ", 600, 1500)]))
        raw["transcription"][0]["offsets"] = {"from": 100.0, "to": 1500.0}
        doc = build_asr_document(raw, "ja", provenance={"threads": 4})
        assert all(type(v) is int for s in doc.spans for v in (s.start_ms, s.end_ms))
        out = tmp_path / "asr_doc.json"
        write_json_file(out, doc.to_dict())
        assert AsrDocument.from_dict(read_json_file(out)) == doc
        assert doc.provenance == {"threads": 4}

    def test_has_whisper_tokens(self) -> None:
        assert has_whisper_tokens(payload(segment([("あ", 0, 100)])))
        assert not has_whisper_tokens({"transcription": [{"text": "あ", "tokens": []}]})

    def test_rejects_bad_input(self) -> None:
        with pytest.raises(TimelineError):
            build_asr_document({"transcription": []}, "fr")
        with pytest.raises(TimelineError):
            build_asr_document({"transcription": "oops"}, "ja")
        with pytest.raises(TimelineError):
            build_asr_document({"transcription": [1]}, "ja")

    def test_empty_transcription_gives_empty_document(self) -> None:
        doc = build_asr_document({"transcription": []}, "en")
        assert doc.segments == () and doc.spans == () and doc.duration_ms == 0
        assert doc.timing_quality.mode == "segment_only"
