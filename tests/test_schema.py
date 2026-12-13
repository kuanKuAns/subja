"""Unit tests for subja.schema."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from subja.schema import (
    ASR_SCHEMA_VERSION,
    MAX_JSON_BYTES,
    SOURCE_UNITS_SCHEMA_VERSION,
    TRANSLATED_UNITS_SCHEMA_VERSION,
    TRANSLATION_BATCH_SCHEMA_VERSION,
    AsrDocument,
    AsrSegment,
    AsrSpan,
    AsrToken,
    PauseAnchor,
    SchemaError,
    SourceUnit,
    SourceUnitsDocument,
    TimingQuality,
    TranslatedUnit,
    TranslatedUnitsDocument,
    TranslationBatchDocument,
    VadSpan,
    dumps_strict_json,
    loads_strict_json,
    read_json_file,
    unicode_codepoint_len,
    validate_translated_alignment,
    write_json_file,
)


def _sample_asr_doc() -> AsrDocument:
    return AsrDocument(
        schema_version=ASR_SCHEMA_VERSION,
        language="ja",
        source_kind="whisper",
        duration_ms=5200,
        timing_quality=TimingQuality(
            mode="token_vad_restored",
            has_tokens=True,
            vad_applied=True,
            vad_segments_count=1,
            stretched_clamped_count=0,
        ),
        segments=(
            AsrSegment(
                index=0,
                start_ms=100,
                end_ms=1800,
                text="次のステージに進みます。",
                tokens=(
                    AsrToken(text="次の", start_ms=100, end_ms=500, token_id=101),
                    AsrToken(text="ステージに", start_ms=500, end_ms=1100, token_id=102),
                    AsrToken(text="進みます", start_ms=1100, end_ms=1750, token_id=103),
                    AsrToken(text="。", start_ms=1750, end_ms=1750, token_id=104),
                ),
            ),
            AsrSegment(
                index=1,
                start_ms=2000,
                end_ms=4200,
                text="準備はいいですか？",
                tokens=(
                    AsrToken(text="準備は", start_ms=2000, end_ms=2800, token_id=201),
                    AsrToken(text="いいですか？", start_ms=2800, end_ms=4200, token_id=202),
                ),
            ),
        ),
        spans=(
            AsrSpan(
                index=0,
                start_ms=100,
                end_ms=1800,
                text="次のステージに進みます。",
                segment_index=0,
                source_kind="token_unit",
            ),
            AsrSpan(
                index=1,
                start_ms=2000,
                end_ms=4200,
                text="準備はいいですか？",
                segment_index=1,
                source_kind="token_unit",
            ),
        ),
        vad_map=(
            VadSpan(
                vad_start_ms=0,
                vad_end_ms=4100,
                orig_start_ms=100,
                orig_end_ms=4200,
            ),
        ),
        provenance={"whisper_model": "ggml-test.bin", "threads": 4},
    )


def _sample_source_units() -> SourceUnitsDocument:
    u0 = SourceUnit(
        id="u-000001",
        index=0,
        start_ms=100,
        end_ms=1800,
        text="次のステージに進みます。",
        language="ja",
        mode="sentence",
        anchors=(PauseAnchor(t_ms=900, char_ratio=0.45, gap_ms=120),),
        source_segment_indices=(0,),
    )
    u1 = SourceUnit(
        id="u-000002",
        index=1,
        start_ms=2000,
        end_ms=4200,
        text="準備はいいですか？",
        language="ja",
        mode="sentence",
        anchors=(),
        source_segment_indices=(1,),
    )
    return SourceUnitsDocument(
        schema_version=SOURCE_UNITS_SCHEMA_VERSION,
        language="ja",
        mode="sentence",
        units=(u0, u1),
        pause_anchors_ms=(900, 1900),
        source_digest="abc123",
        binding_hash="bind-l2",
    )


def _sample_translated_units() -> tuple[TranslatedUnit, TranslatedUnit]:
    t0 = TranslatedUnit(
        id="u-000001",
        index=0,
        start_ms=100,
        end_ms=1800,
        source_text="次のステージに進みます。",
        text="接下来进入下一关。",
        anchors=(PauseAnchor(t_ms=900, char_ratio=0.45, gap_ms=120),),
        retried_stray_en=False,
        qc_warnings=(),
    )
    t1 = TranslatedUnit(
        id="u-000002",
        index=1,
        start_ms=2000,
        end_ms=4200,
        source_text="準備はいいですか？",
        text="准备好了吗？",
        anchors=(),
        retried_stray_en=True,
        qc_warnings=("short_question",),
    )
    return t0, t1


class TestRoundTripAndUnicode:
    def test_asr_document_roundtrip(self, tmp_path: Path) -> None:
        doc = _sample_asr_doc()
        out = tmp_path / "asr_doc.json"
        write_json_file(out, doc.to_dict())
        loaded = AsrDocument.from_dict(read_json_file(out))
        assert loaded == doc

    def test_asr_document_provenance_defensive_copy(self) -> None:
        prov = {"nested": {"flag": True}}
        doc = AsrDocument(
            schema_version=ASR_SCHEMA_VERSION,
            language="ja",
            source_kind="srt_import",
            duration_ms=1000,
            timing_quality=TimingQuality(
                mode="imported_srt",
                has_tokens=False,
                vad_applied=False,
                vad_segments_count=0,
                stretched_clamped_count=0,
            ),
            segments=(),
            spans=(
                AsrSpan(
                    index=0,
                    start_ms=0,
                    end_ms=1000,
                    text="テスト字幕",
                    segment_index=0,
                    source_kind="srt_cue",
                ),
            ),
            provenance=prov,
        )
        prov["nested"]["flag"] = False
        assert doc.provenance["nested"]["flag"] is True

    def test_source_and_translated_roundtrip(self, tmp_path: Path) -> None:
        src_doc = _sample_source_units()
        src_file = tmp_path / "source_units.json"
        write_json_file(src_file, src_doc.to_dict())
        loaded_src = SourceUnitsDocument.from_dict(read_json_file(src_file))
        assert loaded_src == src_doc

        t0, t1 = _sample_translated_units()
        batch = TranslationBatchDocument(
            schema_version=TRANSLATION_BATCH_SCHEMA_VERSION,
            batch_index=0,
            start_unit_index=0,
            end_unit_index=2,
            binding_hash="bind-l3",
            units=(t0, t1),
        )
        batch_file = tmp_path / "batch_0000.json"
        write_json_file(batch_file, batch.to_dict())
        loaded_batch = TranslationBatchDocument.from_dict(read_json_file(batch_file))
        assert loaded_batch == batch

        trans_doc = TranslatedUnitsDocument(
            schema_version=TRANSLATED_UNITS_SCHEMA_VERSION,
            units=(t0, t1),
            source_digest="abc123",
            binding_hash="bind-l3",
        )
        trans_file = tmp_path / "translated.json"
        write_json_file(trans_file, trans_doc.to_dict())
        loaded_trans = TranslatedUnitsDocument.from_dict(read_json_file(trans_file))
        assert loaded_trans == trans_doc

        validate_translated_alignment(loaded_src.units, loaded_trans.units)

    def test_unicode_codepoint_len_vs_utf8_bytes(self) -> None:
        sample = "次の🎮ステージ"  # 7 code points, > 7 UTF-8 bytes
        assert unicode_codepoint_len(sample) == 7
        assert len(sample.encode("utf-8")) > 7


class TestTimestampAndSequenceValidation:
    @pytest.mark.parametrize(
        ("start_ms", "end_ms"),
        [
            (-1, 100),
            (100, 100),
            (200, 100),
            (True, 100),
            (0, False),
            (0.0, 100),
            (0, 100.5),
        ],
    )
    def test_rejects_invalid_unit_timestamps(self, start_ms: object, end_ms: object) -> None:
        with pytest.raises(SchemaError):
            SourceUnit(
                id="u-000001",
                index=0,
                start_ms=start_ms,  # type: ignore[arg-type]
                end_ms=end_ms,  # type: ignore[arg-type]
                text="テスト",
                language="ja",
                mode="tight",
            )

    def test_asr_token_allows_equal_ms_but_rejects_inverted_or_negative(self) -> None:
        tok = AsrToken(text="。", start_ms=500, end_ms=500, token_id=None)
        assert tok.start_ms == tok.end_ms == 500
        with pytest.raises(SchemaError):
            AsrToken(text="x", start_ms=-1, end_ms=10)
        with pytest.raises(SchemaError):
            AsrToken(text="x", start_ms=20, end_ms=10)

    def test_vad_span_rejects_inverted_or_zero_length(self) -> None:
        with pytest.raises(SchemaError):
            VadSpan(vad_start_ms=100, vad_end_ms=100, orig_start_ms=100, orig_end_ms=200)
        with pytest.raises(SchemaError):
            VadSpan(vad_start_ms=100, vad_end_ms=200, orig_start_ms=300, orig_end_ms=200)

    def test_rejects_overlapping_segments_and_spans(self) -> None:
        tq = TimingQuality(
            mode="token_raw",
            has_tokens=False,
            vad_applied=False,
            vad_segments_count=0,
            stretched_clamped_count=0,
        )
        seg0 = AsrSegment(index=0, start_ms=100, end_ms=500, text="一")
        seg1_overlap = AsrSegment(index=1, start_ms=499, end_ms=900, text="二")
        span0 = AsrSpan(
            index=0, start_ms=100, end_ms=500, text="一", segment_index=0, source_kind="segment_fallback"
        )
        span1 = AsrSpan(
            index=1, start_ms=500, end_ms=900, text="二", segment_index=1, source_kind="segment_fallback"
        )
        with pytest.raises(SchemaError, match="overlapping"):
            AsrDocument(
                schema_version=ASR_SCHEMA_VERSION,
                language="ja",
                source_kind="whisper",
                duration_ms=1000,
                timing_quality=tq,
                segments=(seg0, seg1_overlap),
                spans=(span0, span1),
            )

        seg1_ok = AsrSegment(index=1, start_ms=500, end_ms=900, text="二")
        span1_overlap = AsrSpan(
            index=1, start_ms=450, end_ms=900, text="二", segment_index=1, source_kind="segment_fallback"
        )
        with pytest.raises(SchemaError, match="overlapping"):
            AsrDocument(
                schema_version=ASR_SCHEMA_VERSION,
                language="ja",
                source_kind="whisper",
                duration_ms=1000,
                timing_quality=tq,
                segments=(seg0, seg1_ok),
                spans=(span0, span1_overlap),
            )

    def test_rejects_non_contiguous_indices_and_dangling_segment_index(self) -> None:
        tq = TimingQuality(
            mode="segment_only",
            has_tokens=False,
            vad_applied=False,
            vad_segments_count=0,
            stretched_clamped_count=0,
        )
        seg0 = AsrSegment(index=0, start_ms=0, end_ms=500, text="A")
        span_bad_seg = AsrSpan(
            index=0, start_ms=0, end_ms=500, text="A", segment_index=5, source_kind="segment_fallback"
        )
        with pytest.raises(SchemaError, match="segment_index"):
            AsrDocument(
                schema_version=ASR_SCHEMA_VERSION,
                language="en",
                source_kind="whisper",
                duration_ms=500,
                timing_quality=tq,
                segments=(seg0,),
                spans=(span_bad_seg,),
            )

        u0 = SourceUnit(
            id="u-0", index=0, start_ms=0, end_ms=500, text="A", language="en", mode="tight"
        )
        u2 = SourceUnit(
            id="u-2", index=2, start_ms=600, end_ms=900, text="B", language="en", mode="tight"
        )
        with pytest.raises(SchemaError, match="index must be 1"):
            SourceUnitsDocument(language="en", mode="tight", units=(u0, u2))

    def test_rejects_duplicate_ids_and_invalid_pause_anchors(self) -> None:
        u0 = SourceUnit(
            id="dup", index=0, start_ms=0, end_ms=500, text="A", language="ja", mode="tight"
        )
        u1 = SourceUnit(
            id="dup", index=1, start_ms=500, end_ms=900, text="B", language="ja", mode="tight"
        )
        with pytest.raises(SchemaError, match="Duplicate"):
            SourceUnitsDocument(language="ja", mode="tight", units=(u0, u1))

        with pytest.raises(SchemaError):
            PauseAnchor(t_ms=100, char_ratio=0.0, gap_ms=50)
        with pytest.raises(SchemaError):
            PauseAnchor(t_ms=100, char_ratio=1.0, gap_ms=50)
        with pytest.raises(SchemaError, match="outside"):
            SourceUnit(
                id="u-1",
                index=0,
                start_ms=100,
                end_ms=500,
                text="テスト",
                language="ja",
                mode="sentence",
                anchors=(PauseAnchor(t_ms=501, char_ratio=0.5, gap_ms=100),),
            )

    def test_rejects_unknown_keys_and_bad_schema_version(self) -> None:
        doc_dict = _sample_asr_doc().to_dict()
        doc_dict["extra_field"] = 1
        with pytest.raises(SchemaError, match="unknown fields"):
            AsrDocument.from_dict(doc_dict)

        doc_dict2 = _sample_asr_doc().to_dict()
        doc_dict2["schema_version"] = "subja.asr.v999"
        with pytest.raises(SchemaError, match="schema_version"):
            AsrDocument.from_dict(doc_dict2)

    def test_alignment_mismatch_rejected(self) -> None:
        src = _sample_source_units().units
        t0, t1 = _sample_translated_units()
        t1_bad = TranslatedUnit(
            id=t1.id,
            index=t1.index,
            start_ms=t1.start_ms + 1,
            end_ms=t1.end_ms,
            source_text=t1.source_text,
            text=t1.text,
        )
        with pytest.raises(SchemaError, match="Timestamp mismatch"):
            validate_translated_alignment(src, (t0, t1_bad))


class TestStrictJsonEnforcement:
    def test_rejects_duplicate_json_keys_top_level_and_nested(self) -> None:
        with pytest.raises(SchemaError, match="Duplicate JSON key"):
            loads_strict_json('{"a": 1, "a": 2}')
        with pytest.raises(SchemaError, match="Duplicate JSON key"):
            loads_strict_json('{"outer": {"k": 1, "k": 2}}')

    @pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
    def test_rejects_non_finite_constants_on_read(self, token: str) -> None:
        with pytest.raises(SchemaError, match="Non-finite"):
            loads_strict_json(f'{{"value": {token}}}')

    @pytest.mark.parametrize("val", [math.nan, math.inf, -math.inf])
    def test_rejects_non_finite_floats_on_write_and_in_provenance(self, val: float) -> None:
        with pytest.raises(SchemaError):
            dumps_strict_json({"value": val})
        with pytest.raises(SchemaError, match="non-finite"):
            AsrDocument(
                schema_version=ASR_SCHEMA_VERSION,
                language="ja",
                source_kind="whisper",
                duration_ms=100,
                timing_quality=TimingQuality(
                    mode="segment_only",
                    has_tokens=False,
                    vad_applied=False,
                    vad_segments_count=0,
                    stretched_clamped_count=0,
                ),
                segments=(),
                spans=(),
                provenance={"bad": val},
            )

    def test_rejects_file_exceeding_32_mib(self, tmp_path: Path) -> None:
        oversized = tmp_path / "oversized.json"
        with open(oversized, "wb") as handle:
            handle.truncate(MAX_JSON_BYTES + 1)
        with pytest.raises(SchemaError, match="exceeds max size"):
            read_json_file(oversized)

    def test_rejects_payload_exceeding_custom_or_max_bytes(self) -> None:
        payload = '{"k": "1234567890"}'
        with pytest.raises(SchemaError, match="exceeds max size"):
            loads_strict_json(payload, max_bytes=8)
