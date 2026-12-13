"""High-signal unit tests for subja.core.render (pure Python SRT/ASS, zero pysubs2)."""

from __future__ import annotations

import pytest

from subja.core.render import (
    DEFAULT_SYSTEM_GOTHIC_SCALE,
    RenderError,
    escape_ass_text,
    font_size_factor,
    format_ass_timestamp,
    format_srt_timestamp,
    parse_resolution,
    parse_srt,
    parse_srt_timestamp,
    render_ass,
    render_srt,
    render_srt_bundle,
    resolve_ass_style,
    select_font,
    validate_srt_line_counts,
)
from subja.core.typeset import DisplayCue


def cue(cid: str, start_ms: int, end_ms: int, text: str, source_text: str = "") -> DisplayCue:
    return DisplayCue(id=cid, start_ms=start_ms, end_ms=end_ms, text=text, source_text=source_text)


class TestSrtRenderingAndParsing:
    def test_srt_timestamp_format_and_parse_roundtrip(self) -> None:
        ms = (1 * 3600 + 2 * 60 + 3) * 1000 + 456
        stamp = format_srt_timestamp(ms)
        assert stamp == "01:02:03,456"
        assert parse_srt_timestamp(stamp) == ms
        assert parse_srt_timestamp("01:02:03.456") == ms

    @pytest.mark.parametrize("bad_ms", [-1, True, False, 1.5])
    def test_srt_timestamp_rejects_invalid_values(self, bad_ms: object) -> None:
        with pytest.raises(RenderError):
            format_srt_timestamp(bad_ms)  # type: ignore[arg-type]

    def test_render_srt_replaces_arrow_and_supports_zh_bilingual_both(self) -> None:
        cues = [
            cue("u-1", 500, 2500, "第一行 --> 第二步", source_text="最初 --> 次へ"),
            cue("u-2", 3000, 5000, "第二条字幕\n共两行", source_text="二番目の字幕"),
        ]
        bundle = render_srt_bundle(cues, srt_format="both")
        assert set(bundle.keys()) == {"zh", "bilingual"}
        assert "第一行 → 第二步" in bundle["zh"]
        assert "最初 → 次へ" not in bundle["zh"]

        # Bilingual puts Chinese above source text
        bilingual_cues = parse_srt(bundle["bilingual"])
        assert len(bilingual_cues) == 2
        assert bilingual_cues[0].text == "第一行 → 第二步\n最初 → 次へ"
        assert bilingual_cues[1].text == "第二条字幕\n共两行\n二番目の字幕"

        assert list(render_srt_bundle(cues, srt_format="zh").keys()) == ["zh"]
        assert list(render_srt_bundle(cues, srt_format="bilingual").keys()) == ["bilingual"]

    def test_render_srt_empty_cues_returns_empty_string(self) -> None:
        assert render_srt([], fmt="zh") == ""
        assert parse_srt("") == []

    def test_parse_srt_handles_bom_and_crlf(self) -> None:
        raw = "\ufeff1\r\n00:00:01,000 --> 00:00:02,500\r\n第一行\r\n第二行\r\n\r\n"
        parsed = parse_srt(raw)
        assert len(parsed) == 1
        assert parsed[0].index == 1
        assert parsed[0].start_ms == 1000
        assert parsed[0].end_ms == 2500
        assert parsed[0].text == "第一行\n第二行"

    @pytest.mark.parametrize(
        "bad_srt",
        [
            "not-an-index\n00:00:01,000 --> 00:00:02,000\nhello\n",
            "1\n00:00:02,000 --> 00:00:01,000\ninverted\n",
            "1\n00:00:01,000 --> 00:00:01,000\nzero\n",
            "1\nbad timing line\nhello\n",
            "1\n00:00:01,000 --> 00:00:02,000\n",
        ],
    )
    def test_parse_srt_rejects_malformed_blocks(self, bad_srt: str) -> None:
        with pytest.raises(RenderError):
            parse_srt(bad_srt)

    def test_validate_srt_line_counts_passes_two_lines_and_flags_three(self) -> None:
        ok_srt = render_srt([cue("u-1", 0, 2000, "第一行\n第二行")], fmt="zh")
        assert validate_srt_line_counts(ok_srt, max_lines=2) == []

        bad_srt = render_srt([cue("u-1", 0, 2000, "第一行\n第二行\n第三行")], fmt="zh")
        violations = validate_srt_line_counts(bad_srt, max_lines=2)
        assert violations == [{"index": 1, "line_count": 3, "code": "SRT_MORE_THAN_TWO_LINES"}]


class TestResolutionAndCrossPlatformFonts:
    def test_parse_resolution_valid_and_invalid(self) -> None:
        assert parse_resolution("1920x1080") == (1920, 1080)
        assert parse_resolution(" 3840X2160 ") == (3840, 2160)
        assert parse_resolution("1080x1920") == (1080, 1920)
        for bad in ("1920", "10x10", "9000x1080", "1920x5000", "abc"):
            with pytest.raises(RenderError):
                parse_resolution(bad)

    def test_select_font_prefers_noto_or_source_han_then_platform_fallback(self) -> None:
        assert select_font(available_fonts=["PingFang SC", "Noto Sans CJK SC"], platform="darwin") == "Noto Sans CJK SC"
        assert select_font(available_fonts=["Source Han Sans SC", "Microsoft YaHei"], platform="win32") == "Source Han Sans SC"
        assert select_font(available_fonts=["PingFang SC"], platform="darwin") == "PingFang SC"
        assert select_font(available_fonts=["Microsoft YaHei"], platform="win32") == "Microsoft YaHei"
        assert select_font(available_fonts=[], platform="linux") == "WenQuanYi Micro Hei"
        assert select_font(available_fonts=[], platform="darwin") == "PingFang SC"
        assert select_font(available_fonts=[], platform="win32") == "Microsoft YaHei"

    def test_select_font_rejects_injection_characters(self) -> None:
        with pytest.raises(RenderError, match="FONT_INVALID"):
            select_font(preferred="Arial,82,0")

    def test_font_size_factor_and_gothic_scale_bounds(self) -> None:
        assert font_size_factor("Noto Sans CJK SC") == 1.0
        assert font_size_factor("Source Han Sans SC") == 1.0
        assert font_size_factor("WenQuanYi Micro Hei") == 1.0
        for gothic in ("Microsoft YaHei", "PingFang SC", "Hiragino Sans GB", "SimHei"):
            assert font_size_factor(gothic) == DEFAULT_SYSTEM_GOTHIC_SCALE
            assert font_size_factor(gothic, system_gothic_scale=0.78) == 0.78
            assert font_size_factor(gothic, system_gothic_scale=0.85) == 0.85

        for bad_scale in (0.77, 0.86, float("nan"), True):
            with pytest.raises(RenderError):
                font_size_factor("PingFang SC", system_gothic_scale=bad_scale)  # type: ignore[arg-type]


class TestAssPresetsAndScaling:
    def test_default_1080p_style_matches_contract(self) -> None:
        style = resolve_ass_style("default")
        assert (style.width, style.height, style.size, style.bold) == (1920, 1080, 82, -1)
        assert (style.border_style, style.outline, style.shadow) == (1, 4.5, 2.5)
        assert (style.margin_l, style.margin_r, style.margin_v) == (60, 60, 50)

    def test_cc_box_preset_and_margin_override(self) -> None:
        style = resolve_ass_style("cc_box", margin_v=90)
        assert style.border_style == 3
        assert style.outline == 10.0
        assert style.shadow == 0.0
        assert style.outline_colour == "&H26000000"
        assert style.back_colour == "&H26000000"
        assert style.margin_v == 90

    def test_resolution_scaling_720p_4k_and_vertical(self) -> None:
        s720 = resolve_ass_style("default", width=1280, height=720)
        assert s720.size == round(82 * (720 / 1080))
        assert s720.outline == 3.0
        assert s720.margin_v == round(50 * (720 / 1080))

        # 4K allows size > 100 (up to 320)
        s4k = resolve_ass_style("default", width=3840, height=2160)
        assert s4k.size == 164
        assert s4k.outline == 9.0
        assert s4k.shadow == 5.0

        # Vertical 1080x1920 uses min(1080/1920, 1920/1080) = 0.5625
        svert = resolve_ass_style("default", width=1080, height=1920)
        assert svert.resolution_scale == pytest.approx(1080 / 1920)
        assert svert.size == round(82 * (1080 / 1920))

    def test_system_gothic_fallback_scales_rendered_font_size(self) -> None:
        style_noto = resolve_ass_style("default", font="Noto Sans CJK SC")
        style_mac = resolve_ass_style("default", available_fonts=["PingFang SC"], platform="darwin")
        assert style_noto.size == 82
        assert style_mac.font == "PingFang SC"
        assert style_mac.size == round(82 * 0.82)

    def test_render_ass_default_escapes_braces_backslash_and_newline(self) -> None:
        style = resolve_ass_style("default")
        cues = [cue("u-1", 100, 2345, r"测试{标签}\路径" + "\n第二行")]
        rendered = render_ass(cues, style)
        assert rendered.event_count == 1
        assert r"Dialogue: 0,0:00:00.10,0:00:02.34,Default,,0,0,0,,测试｛标签｝＼路径\N第二行" in rendered.content
        assert format_ass_timestamp(3_661_090) == "1:01:01.09"
        assert escape_ass_text("{a}\\b\nc") == r"｛a｝＼b\Nc"

    def test_render_ass_cc_box_emits_one_event_per_cue(self) -> None:
        style = resolve_ass_style("cc_box")
        cues = [
            cue("u-1", 0, 1500, "第一句"),
            cue("u-2", 1600, 3200, "第二句"),
            cue("u-3", 3300, 5000, "第三句"),
        ]
        rendered = render_ass(cues, style)
        lines = rendered.content.splitlines()
        style_format = next(line for line in lines if line.startswith("Format: Name,"))
        style_fields = style_format.removeprefix("Format: ").split(", ")
        style_lines = [line for line in lines if line.startswith("Style: ")]
        assert len(style_lines) == 1
        style_values = style_lines[0].removeprefix("Style: ").split(",")
        fields = dict(zip(style_fields, style_values, strict=True))
        assert fields["Name"] == "Default"
        assert (fields["BorderStyle"], fields["Outline"], fields["Shadow"]) == ("3", "10", "0")
        dialogue_lines = [line for line in lines if line.startswith("Dialogue: ")]
        assert len(dialogue_lines) == rendered.event_count == len(cues)
        assert all(line.startswith("Dialogue: 0,") and line.split(",")[3] == "Default"
                   for line in dialogue_lines)

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"preset": "unknown"},
            {"margin_v": -1},
            {"margin_v": 301},
            {"margin_v": True},
            {"width": 50, "height": 1080},
        ],
    )
    def test_resolve_ass_style_rejects_invalid_inputs(self, kwargs: dict[str, object]) -> None:
        with pytest.raises(RenderError):
            resolve_ass_style(**kwargs)  # type: ignore[arg-type]
