"""High-signal sanitized unit tests for subja.core.typeset (fictional text only)."""

from __future__ import annotations

import pytest

from subja.core.typeset import (
    CJK_VARIANT_TO_SIMPLIFIED,
    DEFAULT_SENTENCE_MAX_CUE_CHARS,
    DisplayCue,
    _balanced_chinese_delimiters,
    _paired_protected_indices,
    _wrap_balanced_two_lines,
    chinese_dependent_tail,
    chinese_split_points,
    normalize_cjk_variant_chars,
    rebalance_chinese_bad_breaks,
    split_long_subtitle_rows,
    split_sentence_translation_rows,
    typeset_translated_units,
    wrap_chinese_cue,
)
from subja.schema import PauseAnchor, TranslatedUnit


def cue(cid: str, start_ms: int, end_ms: int, text: str, source_text: str = "") -> DisplayCue:
    return DisplayCue(id=cid, start_ms=start_ms, end_ms=end_ms, text=text, source_text=source_text)


class TestCjkVariantNormalization:
    def test_table_has_258_entries_and_normalizes_variants(self) -> None:
        assert len(CJK_VARIANT_TO_SIMPLIFIED) == 258
        sample = "装備した鉄剣と銀槍で竜の戦闘記録を確認する"
        assert normalize_cjk_variant_chars(sample) == "装备した铁剑と银枪で龙の战斗记录を确认する"

    def test_typeset_export_view_does_not_mutate_translated_unit(self) -> None:
        unit = TranslatedUnit(
            id="u-000001",
            index=0,
            start_ms=0,
            end_ms=2500,
            source_text="鉄の剣で竜を撃つ",
            text="用鉄剣撃败巨竜。",
        )
        views = typeset_translated_units([unit], mode="tight")
        assert views[0].text == "用铁剑击败巨龙。"
        assert unit.text == "用鉄剣撃败巨竜。"


class TestPairedDelimitersAndBalancedWrap:
    def test_balanced_delimiters_and_protected_indices(self) -> None:
        text = "请查看《星海纪元》与「新章」的说明"
        assert _balanced_chinese_delimiters(text)
        assert not _balanced_chinese_delimiters("请查看《星海纪元的说明")
        assert not _balanced_chinese_delimiters("请查看星海纪元》的说明")

        protected = _paired_protected_indices(text)
        start = text.index("《")
        end = text.index("》")
        for idx in range(start + 1, end + 1):
            assert idx in protected
        assert start not in protected

    def test_wrap_keeps_short_text_single_line_and_returns_none_over_40(self) -> None:
        assert _wrap_balanced_two_lines("这是一条不到二十字的短字幕。") == ["这是一条不到二十字的短字幕。"]
        assert _wrap_balanced_two_lines("一" * 41) is None

    def test_wrap_tier_priority_sentence_end_beats_comma_and_colon(self) -> None:
        two_line = "先找线索：拿到标记，终于到了终点。接下来马上进入新阶段"
        lines = _wrap_balanced_two_lines(two_line, max_chars=20)
        assert lines == ["先找线索：拿到标记，终于到了终点。", "接下来马上进入新阶段"]

    def test_wrap_prefers_oral_space_outside_pairs_and_strips_both_lines(self) -> None:
        # 26 chars with spoken space outside paired delimiters, both sides >= 4 visible chars
        text = "今晚的森林探险活动   大家都准备得非常充分"
        lines = _wrap_balanced_two_lines(text, max_chars=20)
        assert lines == ["今晚的森林探险活动", "大家都准备得非常充分"]
        assert all(line == line.strip() for line in lines)

    def test_wrap_does_not_split_inside_paired_title_or_hyphen_token(self) -> None:
        text = "这款新推出的《苍穹边境幻想曲》支持HDR-10标准画质"
        lines = _wrap_balanced_two_lines(text, max_chars=20)
        assert lines is not None
        assert "《苍穹边境幻想曲》" in lines[0] or "《苍穹边境幻想曲》" in lines[1]
        assert "HDR-10" in lines[0] or "HDR-10" in lines[1]

    def test_wrap_protects_special_words_and_rejects_dangling_end(self) -> None:
        text = "关于最新公布的年度冒险游戏排行榜其实大家都非常期待"
        lines = _wrap_balanced_two_lines(text, max_chars=20)
        assert lines is not None
        assert "排行榜" in lines[0] or "排行榜" in lines[1]
        assert all(len(line) <= 20 for line in lines)

    def test_chinese_split_points_never_yield_dependent_tail_or_dangling_word(self) -> None:
        text = "把地图放在《幽谷遗迹》的入口处"
        for _, left, right in chinese_split_points(text):
            assert not left.endswith("把")
            assert not right.startswith("的")
            assert _balanced_chinese_delimiters(left) and _balanced_chinese_delimiters(right)

    def test_chinese_dependent_tail_threshold(self) -> None:
        assert chinese_dependent_tail("的时候。")
        assert chinese_dependent_tail("存在")
        assert not chinese_dependent_tail("的时候这里已经超过六个字了")


class TestRebalanceChineseBadBreaks:
    def test_forward_shift_moves_sentence_residual_and_guards_ascii_spacing(self) -> None:
        rows = [
            cue("c1", 0, 2000, "这一关终于顺利通关了。DLC"),
            cue("c2", 2100, 4000, "2的内容马上解锁"),
        ]
        rebalanced = rebalance_chinese_bad_breaks(rows)
        assert [r.text for r in rebalanced] == ["这一关终于顺利通关了。", "DLC 2的内容马上解锁"]
        assert rebalanced[0].end_ms == rebalanced[1].start_ms
        assert 450 <= rebalanced[0].end_ms <= 4000 - 450

    def test_forward_shift_moves_comma_forward_tail_only_when_matching(self) -> None:
        rows = [
            cue("c1", 0, 2000, "大家先去营地休息一下，然后"),
            cue("c2", 2100, 4000, "明天清晨继续出发"),
        ]
        rebalanced = rebalance_chinese_bad_breaks(rows)
        assert [r.text for r in rebalanced] == ["大家先去营地休息一下，", "然后明天清晨继续出发"]

    def test_forward_shift_rejects_false_head_and_short_duration_guard(self) -> None:
        # Left head < 4 visible chars after stripping punctuation -> reject forward shift
        rows_short_head = [
            cue("c1", 0, 2000, "好的。接下来去看一下"),
            cue("c2", 2100, 4000, "新的装备清单"),
        ]
        assert [r.text for r in rebalance_chinese_bad_breaks(rows_short_head)] == [
            "好的。接下来去看一下",
            "新的装备清单",
        ]
        # Total duration < 900ms -> reject shift
        rows_short_dur = [
            cue("c1", 0, 400, "这一关顺利通关了。然后"),
            cue("c2", 450, 850, "继续下一章"),
        ]
        assert [r.text for r in rebalance_chinese_bad_breaks(rows_short_dur)] == [
            "这一关顺利通关了。然后",
            "继续下一章",
        ]

    def test_phrase_cut_1_punctuated_lead_in_and_linking_verb(self) -> None:
        rows = [
            cue("c1", 0, 2000, "这次探索收获很大，前作"),
            cue("c2", 2200, 4000, "其实没有这个机制"),
        ]
        rebalanced = rebalance_chinese_bad_breaks(rows)
        assert [r.text for r in rebalanced] == ["这次探索收获很大，", "前作其实没有这个机制"]

        rows_link = [
            cue("c1", 0, 2000, "这里的总比重很高，大约占"),
            cue("c2", 2200, 4000, "80%的探索路线"),
        ]
        rebalanced_link = rebalance_chinese_bad_breaks(rows_link)
        assert [r.text for r in rebalanced_link] == ["这里的总比重很高，", "大约占80%的探索路线"]

    def test_phrase_cut_2_spoken_space_lead_in(self) -> None:
        rows = [
            cue("c1", 0, 2000, "今天的天气非常不错 真的是"),
            cue("c2", 2100, 4000, "很适合去海边散步"),
        ]
        rebalanced = rebalance_chinese_bad_breaks(rows)
        assert [r.text for r in rebalanced] == ["今天的天气非常不错", "真的是很适合去海边散步"]

    def test_phrase_cut_3_pronoun_subject_predicate_boundary(self) -> None:
        rows = [
            cue("c1", 0, 2000, "说到这个隐藏关卡我"),
            cue("c2", 2100, 4000, "觉得设计得相当巧妙"),
        ]
        rebalanced = rebalance_chinese_bad_breaks(rows)
        assert [r.text for r in rebalanced] == ["说到这个隐藏关卡", "我觉得设计得相当巧妙"]

        # Pronoun preceded by "告诉" must NOT be shifted
        rows_guarded = [
            cue("c1", 0, 2000, "向导提前告诉我"),
            cue("c2", 2100, 4000, "要小心前面的陷阱"),
        ]
        assert [r.text for r in rebalance_chinese_bad_breaks(rows_guarded)] == [
            "向导提前告诉我",
            "要小心前面的陷阱",
        ]

    def test_phrase_cut_4_number_unit_and_decimal_time_guard(self) -> None:
        rows = [
            cue("c1", 0, 2000, "这段剧情总共花了12"),
            cue("c2", 2100, 4000, "小时，终于解开谜题"),
        ]
        rebalanced = rebalance_chinese_bad_breaks(rows)
        assert [r.text for r in rebalanced] == ["这段剧情总共花了12小时，", "终于解开谜题"]

        # Decimal / time colon after unit must not split inside 3.5 or 12:30
        rows_decimal = [
            cue("c1", 0, 2000, "这次更新体积约3"),
            cue("c2", 2100, 4000, "倍3.5左右提升"),
        ]
        rebalanced_dec = rebalance_chinese_bad_breaks(rows_decimal)
        assert all("3." not in r.text or "3.5" in r.text for r in rebalanced_dec)

    def test_phrase_cut_5_degree_adverb_pull(self) -> None:
        rows = [
            cue("c1", 0, 2000, "这段配乐听起来非常"),
            cue("c2", 2100, 4000, "动听，让人印象深刻"),
        ]
        rebalanced = rebalance_chinese_bad_breaks(rows)
        assert [r.text for r in rebalanced] == ["这段配乐听起来非常动听，", "让人印象深刻"]

    def test_backward_pull_short_ending_and_delimiter_closure(self) -> None:
        rows = [
            cue("c1", 0, 2000, "最后我们终于到达了山顶"),
            cue("c2", 2200, 4200, "城堡。接下来进入决战"),
        ]
        rebalanced = rebalance_chinese_bad_breaks(rows)
        assert [r.text for r in rebalanced] == ["最后我们终于到达了山顶城堡。", "接下来进入决战"]

        # Unclosed opening delimiter in pulled head must be rejected
        rows_unclosed = [
            cue("c1", 0, 2000, "大家最喜欢的章节是"),
            cue("c2", 2200, 4200, "《星海！纪元》开启"),
        ]
        assert [r.text for r in rebalance_chinese_bad_breaks(rows_unclosed)] == [
            "大家最喜欢的章节是",
            "《星海！纪元》开启",
        ]

    def test_dependent_tail_fallback_snaps_within_600ms_or_merges_short(self) -> None:
        # Dependent tail with re-split and ±600ms anchor snap
        rows = [
            cue("c1", 0, 2200, "清晨出发去北边峡谷，沿着石阶一路往上走"),
            cue("c2", 2300, 4500, "的时候"),
        ]
        # Original boundary = 2250; split at comma (10/22 * 4500 ≈ 2045); anchor at 2000 is within ±600ms of both
        rebalanced = rebalance_chinese_bad_breaks(rows, pause_anchors=[1200, 2000, 3800])
        assert [r.text for r in rebalanced] == ["清晨出发去北边峡谷，", "沿着石阶一路往上走的时候"]
        assert rebalanced[0].end_ms == 2000
        assert rebalanced[1].start_ms == 2000

        # Short combined (<= 9 chars) merges into single cue
        short_rows = [
            cue("s1", 0, 1000, "出发去海边", source_text="海辺へ"),
            cue("s2", 1100, 2000, "的时候", source_text="行く時"),
        ]
        merged = rebalance_chinese_bad_breaks(short_rows)
        assert len(merged) == 1
        assert merged[0].text == "出发去海边的时候"
        assert merged[0].start_ms == 0 and merged[0].end_ms == 2000
        assert merged[0].source_text == "海辺へ行く時"

    def test_gap_ge_800ms_skips_rebalance(self) -> None:
        rows = [
            cue("c1", 0, 2000, "这里先停一下。然后"),
            cue("c2", 2800, 4500, "继续往下说"),
        ]
        assert rebalance_chinese_bad_breaks(rows) == rows

    @pytest.mark.parametrize("gap", [250, 300, 636])
    @pytest.mark.parametrize("left, right", [
        ("我们终于到了。然后", "朝灯塔走去"),
        ("今晚的星光很好 真的是", "很适合在海边散步"),
        ("我们终于抵达那座", "木桥。雾正在变浓"),
        ("出发去海边", "的时候"),
    ])
    def test_pause_blocks_all_rebalancing_stages(self, gap, left, right) -> None:
        rows = [cue("a", 0, 2000, left), cue("b", 2000 + gap, 4000 + gap, right)]
        nearby = [rows[0], cue("b", 2100, 4100, right)]
        assert rebalance_chinese_bad_breaks(nearby) != nearby
        assert rebalance_chinese_bad_breaks(rows) == rows

    @pytest.mark.parametrize("tail", ["风停，潮涨", "今晚去山谷找萤火虫", "一起回家吧"])
    def test_forward_shift_rejects_clause_tails(self, tail) -> None:
        rows = [cue("a", 0, 2000, "我们已经到了。" + tail), cue("b", 2100, 4000, "远处传来一阵铃声")]
        assert rebalance_chinese_bad_breaks(rows) == rows

    @pytest.mark.parametrize("left, right, left_duration, right_duration", [
        ("月光照到了塔尖。然后", "叫醒守夜人", 7000, 2000),
        ("月光照到了塔尖，前作", "其实没有这座灯塔", 7000, 2000),
        ("我们终于抵达那座", "木桥。雾正在变浓", 2000, 8000),
        ("清晨出发去北边峡谷，沿着石阶一路往上走", "的时候", 9000, 2000),
    ])
    def test_boundary_moves_over_one_second_are_rejected(
        self, left, right, left_duration, right_duration
    ) -> None:
        rows = [
            cue("a", 0, left_duration, left),
            cue("b", left_duration + 100, left_duration + 100 + right_duration, right),
        ]
        nearby = [cue("a", 0, 2000, left), cue("b", 2100, 4100, right)]
        assert rebalance_chinese_bad_breaks(nearby) != nearby
        assert rebalance_chinese_bad_breaks(rows) == rows

    @pytest.mark.parametrize("ending", ["?", "!"])
    @pytest.mark.parametrize("right", ["木桥。雾正在变浓", "的时候"])
    def test_ascii_sentence_end_blocks_pulling(self, ending, right) -> None:
        rows = [cue("a", 0, 2000, f"「你看到月亮了吗{ending}」"), cue("b", 2100, 4100, right)]
        assert rebalance_chinese_bad_breaks(rows) == rows

    def test_ascii_sentence_end_supports_a_short_forward_shift(self) -> None:
        rows = [cue("a", 0, 2000, "「你看到月亮了吗?」然后"), cue("b", 2100, 4100, "指向那座灯塔")]
        assert [row.text for row in rebalance_chinese_bad_breaks(rows)] == [
            "「你看到月亮了吗?」", "然后指向那座灯塔",
        ]


class TestSplitSentenceAndLongRows:
    def test_sentence_default_max_cue_chars_is_26_and_supports_override(self) -> None:
        assert DEFAULT_SENTENCE_MAX_CUE_CHARS == 26
        # 30 chars: splits at default 26, stays 1 cue when overridden to 34
        text = "今天我们先探索北边的森林，然后再去河岸边的营地补给物资。"
        assert len(text) == 28
        row = cue("u-000001", 0, 4000, text)

        default_split = split_sentence_translation_rows([row])
        assert len(default_split) == 2
        assert all(len(c.text.replace("\n", "")) <= 26 for c in default_split)

        wide = split_sentence_translation_rows([row], max_cue_chars=34)
        assert len(wide) == 1
        assert wide[0].id == "u-000001"

    def test_sentence_split_snaps_within_800ms_and_enforces_700ms_minimum(self) -> None:
        text = "前面那条山路雾气很重，所以我们决定沿着南侧的小路慢慢前进。"
        row = cue("u-000001", 0, 4000, text)
        # Ideal split is around ~1600ms; anchor at 1900 is within ±800ms and >=700ms from ends
        anchors = {"u-000001": [PauseAnchor(t_ms=1900, char_ratio=0.4, gap_ms=250)]}
        split = split_sentence_translation_rows([row], anchors_by_id=anchors)
        assert len(split) == 2
        assert split[0].end_ms == 1900
        assert split[1].start_ms == 1900
        assert all(c.end_ms - c.start_ms >= 700 for c in split)

        # Anchor violating 700ms minimum is ignored
        bad_anchors = {"u-000001": [PauseAnchor(t_ms=500, char_ratio=0.2, gap_ms=300)]}
        split2 = split_sentence_translation_rows([row], anchors_by_id=bad_anchors)
        assert split2[0].end_ms >= 700

    def test_sentence_split_unique_ids_and_oversized_ascii_fallback(self) -> None:
        long_word = "SUPERLONGTOKENWITHOUTANYSPACES12345"
        rows = [
            cue("u-1", 0, 3000, f"这里出现了{long_word}需要继续检查"),
            cue("u-1-p1", 3100, 4000, "占位条目"),
        ]
        result = split_sentence_translation_rows(rows)
        ids = [r.id for r in result]
        assert len(ids) == len(set(ids))
        assert "".join(r.text.replace("\n", "") for r in result[:-1]) == f"这里出现了{long_word}需要继续检查"

    def test_split_long_subtitle_rows_wraps_at_20_and_splits_over_2_lines(self) -> None:
        text = (
            "今天我们先沿着海岸线一路向北探索，找到隐藏在悬崖下的旧灯塔，"
            "然后再把所有记录整理成完整的航行日志带回港口。"
        )
        rows = [cue("u-1", 1000, 7000, text)]
        result = split_long_subtitle_rows(rows, max_chars_per_line=20, max_lines=2)
        assert len(result) >= 2
        assert result[0].start_ms == 1000
        assert result[-1].end_ms == 7000
        for prev, curr in zip(result, result[1:]):
            assert prev.end_ms == curr.start_ms
            assert prev.start_ms < prev.end_ms
        for item in result:
            lines = item.text.splitlines()
            assert 1 <= len(lines) <= 2
            assert all(len(line) <= 20 for line in lines)

    def test_split_long_subtitle_rows_preserves_positive_intervals_for_tiny_duration(self) -> None:
        # 2ms duration with text needing 3 chunks -> merges tail so every cue has start < end
        rows = [cue("u-tiny", 100, 102, "甲" * 100)]
        result = split_long_subtitle_rows(rows, max_chars_per_line=20, max_lines=2)
        assert len(result) == 2
        assert all(r.start_ms < r.end_ms for r in result)
        assert result[0].start_ms == 100 and result[-1].end_ms == 102

    def test_split_long_subtitle_rows_protects_paired_delimiters_across_newlines(self) -> None:
        rows = [cue("u-pair", 0, 2000, "今晚一起看《星海\n纪元》特别篇")]
        result = split_long_subtitle_rows(rows, max_chars_per_line=20, max_lines=2)
        assert len(result) == 1
        assert "《星海纪元》" in result[0].text

    def test_wrap_chinese_cue_returns_none_when_exceeding_max_lines(self) -> None:
        assert wrap_chinese_cue("一" * 45, max_chars_per_line=20, max_lines=2) is None

    def test_typeset_translated_units_sentence_and_tight_end_to_end(self) -> None:
        units = [
            TranslatedUnit(
                id="u-000001",
                index=0,
                start_ms=0,
                end_ms=4200,
                source_text="今日は鉄の剣を持って北の森へ行きます。",
                text="今天我们带上鉄剣去北边森林，然后顺路去旧营地补给装备。",
                anchors=(PauseAnchor(t_ms=2100, char_ratio=0.5, gap_ms=200),),
            ),
            TranslatedUnit(
                id="u-000002",
                index=1,
                start_ms=4500,
                end_ms=7000,
                source_text="準備は万端です。",
                text="所有準備都已经完成了。",
            ),
        ]
        sentence_view = typeset_translated_units(units, mode="sentence", pause_anchors_ms=(2100, 4350))
        tight_view = typeset_translated_units(units, mode="tight")
        assert len(sentence_view) >= 3  # first 27-char sentence split under default max_cue_chars=26
        assert all(len(c.text.splitlines()) <= 2 for c in sentence_view)
        assert all(len(c.text.splitlines()) <= 2 for c in tight_view)
        # Variants normalized in export view, never mutated in L3 TranslatedUnit
        assert "铁剑" in sentence_view[0].text
        assert "准备" in sentence_view[-1].text
        assert "鉄剣" in units[0].text
        assert "準備" in units[1].text
