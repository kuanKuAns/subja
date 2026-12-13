"""Unit tests for subja.cache."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

import subja.cache as cache_mod
from subja.cache import (
    LAYER_ORDER,
    MANIFEST_SCHEMA_VERSION,
    CacheCorruptionError,
    CacheError,
    WorkDir,
    WorkDirLockError,
    WorkDirNotFoundError,
    atomic_write_json,
    atomic_write_text,
    compute_l1_binding_hash,
    compute_l2_binding_hash,
    compute_l3_binding_hash,
    compute_l4_binding_hash,
    compute_source_digest,
    resolve_work_dir,
    sha256_canonical_json,
    sha256_file,
)
from subja.schema import (
    ASR_SCHEMA_VERSION,
    AsrDocument,
    AsrSegment,
    AsrSpan,
    SchemaError,
    SourceUnit,
    SourceUnitsDocument,
    TimingQuality,
    TranslatedUnit,
    TranslationBatchDocument,
    read_json_file,
)


def _make_asr_doc() -> AsrDocument:
    return AsrDocument(
        schema_version=ASR_SCHEMA_VERSION,
        language="ja",
        source_kind="whisper",
        duration_ms=3000,
        timing_quality=TimingQuality(
            mode="token_vad_restored",
            has_tokens=False,
            vad_applied=True,
            vad_segments_count=1,
            stretched_clamped_count=0,
        ),
        segments=(
            AsrSegment(index=0, start_ms=0, end_ms=1000, text="最初の案内です。"),
            AsrSegment(index=1, start_ms=1000, end_ms=2000, text="次に進みましょう。"),
            AsrSegment(index=2, start_ms=2000, end_ms=3000, text="ここで完了です。"),
        ),
        spans=(
            AsrSpan(
                index=0,
                start_ms=0,
                end_ms=1000,
                text="最初の案内です。",
                segment_index=0,
                source_kind="segment_fallback",
            ),
            AsrSpan(
                index=1,
                start_ms=1000,
                end_ms=2000,
                text="次に進みましょう。",
                segment_index=1,
                source_kind="segment_fallback",
            ),
            AsrSpan(
                index=2,
                start_ms=2000,
                end_ms=3000,
                text="ここで完了です。",
                segment_index=2,
                source_kind="segment_fallback",
            ),
        ),
    )


def _make_source_units(binding_hash: str = "l2-bind") -> SourceUnitsDocument:
    units = (
        SourceUnit(
            id="u-000001",
            index=0,
            start_ms=0,
            end_ms=1000,
            text="最初の案内です。",
            language="ja",
            mode="tight",
            source_segment_indices=(0,),
        ),
        SourceUnit(
            id="u-000002",
            index=1,
            start_ms=1000,
            end_ms=2000,
            text="次に進みましょう。",
            language="ja",
            mode="tight",
            source_segment_indices=(1,),
        ),
        SourceUnit(
            id="u-000003",
            index=2,
            start_ms=2000,
            end_ms=3000,
            text="ここで完了です。",
            language="ja",
            mode="tight",
            source_segment_indices=(2,),
        ),
    )
    return SourceUnitsDocument(
        language="ja",
        mode="tight",
        units=units,
        source_digest=compute_source_digest(units),
        binding_hash=binding_hash,
    )


def _translated_for(unit: SourceUnit, text: str) -> TranslatedUnit:
    return TranslatedUnit(
        id=unit.id,
        index=unit.index,
        start_ms=unit.start_ms,
        end_ms=unit.end_ms,
        source_text=unit.text,
        text=text,
    )


class TestWorkDirLayoutAndLock:
    def test_resolve_work_dir(self, tmp_path: Path) -> None:
        video = tmp_path / "demo.mp4"
        assert resolve_work_dir(video) == tmp_path / "demo.mp4.work"
        custom = tmp_path / "custom_work"
        assert resolve_work_dir(video, custom) == custom

    def test_ensure_layout_is_idempotent(self, tmp_path: Path) -> None:
        wd = WorkDir(tmp_path / "demo.mp4.work")
        wd.ensure_layout()
        assert wd.l1_dir.is_dir()
        assert wd.l2_dir.is_dir()
        assert wd.l3_dir.is_dir()
        assert wd.batches_dir.is_dir()
        assert wd.l4_dir.is_dir()
        assert wd.manifest_path.is_file()

        manifest = read_json_file(wd.manifest_path)
        assert manifest["schema_version"] == MANIFEST_SCHEMA_VERSION
        assert set(manifest["layers"].keys()) == set(LAYER_ORDER)

        # Idempotent second call preserves existing manifest timestamps/entries
        wd.ensure_layout()
        assert read_json_file(wd.manifest_path)["schema_version"] == MANIFEST_SCHEMA_VERSION

    def test_no_fcntl_in_cache_module(self) -> None:
        source_text = Path(cache_mod.__file__).read_text(encoding="utf-8")
        assert "fcntl" not in source_text

    def test_same_process_concurrent_lock_conflict(self, tmp_path: Path) -> None:
        wd = WorkDir(tmp_path / "demo.mp4.work")
        with wd.lock():
            with pytest.raises(WorkDirLockError, match="already locked"):
                with wd.lock():
                    pass
        # Released after exiting context
        with wd.lock():
            assert wd.lock_path.exists()

    def test_lock_released_on_exception(self, tmp_path: Path) -> None:
        wd = WorkDir(tmp_path / "demo.mp4.work")
        with pytest.raises(RuntimeError, match="boom"):
            with wd.lock():
                raise RuntimeError("boom")
        with wd.lock():
            pass

    def test_lock_without_create_rejects_missing_work_dir(self, tmp_path: Path) -> None:
        wd = WorkDir(tmp_path / "missing.work")
        with pytest.raises(WorkDirNotFoundError, match="does not exist"), wd.lock(create=False):
            pytest.fail("lock was acquired for a missing work directory")
        assert not wd.root.exists()

    def test_cross_process_lock_conflict_via_subprocess(self, tmp_path: Path) -> None:
        work_root = tmp_path / "demo.mp4.work"
        wd = WorkDir(work_root)
        cmd = [
            sys.executable,
            "-c",
            (
                "import sys\n"
                "from subja.cache import WorkDir, WorkDirLockError\n"
                f"wd = WorkDir({str(work_root)!r})\n"
                "try:\n"
                "    with wd.lock(): pass\n"
                "except WorkDirLockError:\n"
                "    sys.exit(42)\n"
                "sys.exit(0)"
            ),
        ]
        with wd.lock():
            res = subprocess.run(cmd, check=False, capture_output=True, text=True)
            assert res.returncode == 42, f"stderr={res.stderr}"

        # Once parent releases lock, subprocess can acquire cleanly
        res_after = subprocess.run(cmd, check=False, capture_output=True, text=True)
        assert res_after.returncode == 0, f"stderr={res_after.stderr}"


class TestAtomicWrites:
    def test_atomic_write_leaves_no_tmp_and_calls_fsync_replace(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = tmp_path / "sub" / "data.json"
        fsync_calls: list[int] = []
        replace_calls: list[tuple[Path, Path]] = []

        orig_fsync = os.fsync
        orig_replace = os.replace

        def spy_fsync(fd: int) -> None:
            fsync_calls.append(fd)
            orig_fsync(fd)

        def spy_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            replace_calls.append((Path(src), Path(dst)))
            orig_replace(src, dst)

        monkeypatch.setattr(os, "fsync", spy_fsync)
        monkeypatch.setattr(os, "replace", spy_replace)

        atomic_write_json(target, {"hello": "世界"})

        assert read_json_file(target) == {"hello": "世界"}
        assert len(fsync_calls) >= 1
        assert len(replace_calls) == 1
        assert list(target.parent.glob("*.tmp.*")) == []

    def test_atomic_write_cleans_tmp_and_preserves_existing_on_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = tmp_path / "state.txt"
        atomic_write_text(target, "original")

        def fail_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            raise OSError("simulated replace failure")

        monkeypatch.setattr(os, "replace", fail_replace)

        with pytest.raises(OSError, match="simulated replace failure"):
            atomic_write_text(target, "corrupted-new")

        assert target.read_text(encoding="utf-8") == "original"
        assert list(tmp_path.glob("*.tmp.*")) == []


class TestHashingAndBindingCache:
    def test_canonical_json_hash_order_independent_and_rejects_nan(self) -> None:
        h1 = sha256_canonical_json({"b": 2, "a": [1, 3]})
        h2 = sha256_canonical_json({"a": [1, 3], "b": 2})
        assert h1 == h2
        assert len(h1) == 64

        with pytest.raises(SchemaError):
            sha256_canonical_json({"x": float("nan")})

    def test_binding_hashes_change_on_any_relevant_param(self) -> None:
        l1_a = compute_l1_binding_hash(
            input_sha256="vid1",
            input_kind="video",
            language="ja",
            whisper_model="large-v3",
            whisper_params={"threads": 4, "ml": 0},
            vad_model="silero",
            asr_prompt_sha256="p0",
        )
        l1_b = compute_l1_binding_hash(
            input_sha256="vid1",
            input_kind="video",
            language="ja",
            whisper_model="large-v3",
            whisper_params={"ml": 0, "threads": 4},
            vad_model="silero",
            asr_prompt_sha256="p0",
        )
        l1_c = compute_l1_binding_hash(
            input_sha256="vid1",
            input_kind="video",
            language="en",
            whisper_model="large-v3",
            whisper_params={"ml": 0, "threads": 4},
            vad_model="silero",
            asr_prompt_sha256="p0",
        )
        assert l1_a == l1_b
        assert l1_a != l1_c

        l2_a = compute_l2_binding_hash(asr_doc_sha256="a1", language="ja", mode="tight")
        l2_b = compute_l2_binding_hash(asr_doc_sha256="a1", language="ja", mode="sentence")
        assert l2_a != l2_b

        l3_a = compute_l3_binding_hash(
            source_digest="s1",
            backend="ollama",
            model="model-a",
            batch_size=15,
            reasoning_effort="",
            glossary_sha256="g0",
            prompt_version="v1",
        )
        l3_b = compute_l3_binding_hash(
            source_digest="s1",
            backend="ollama",
            model="model-b",
            batch_size=15,
            reasoning_effort="",
            glossary_sha256="g0",
            prompt_version="v1",
        )
        assert l3_a != l3_b

        l4_a = compute_l4_binding_hash(
            translated_sha256="t1",
            srt_format="both",
            style="default",
            margin_v=50,
            font=None,
            max_cue_chars=40,
            resolution="1920x1080",
        )
        l4_b = compute_l4_binding_hash(
            translated_sha256="t1",
            srt_format="both",
            style="cc_box",
            margin_v=50,
            font=None,
            max_cue_chars=40,
            resolution="1920x1080",
        )
        assert l4_a != l4_b

    def test_l1_l2_save_load_tamper_detection_and_cascade_invalidation(
        self, tmp_path: Path
    ) -> None:
        wd = WorkDir(tmp_path / "demo.mp4.work")
        asr_doc = _make_asr_doc()
        l1_hash = compute_l1_binding_hash(
            input_sha256="vid",
            input_kind="video",
            language="ja",
            whisper_model="w",
            whisper_params={"threads": 4},
            vad_model="vad",
            asr_prompt_sha256="",
        )
        wd.save_asr_document(asr_doc, binding_hash=l1_hash)
        assert wd.is_layer_valid("l1_asr", l1_hash)
        assert wd.load_asr_document(expected_binding_hash=l1_hash) == asr_doc
        assert wd.load_asr_document(expected_binding_hash="wrong-hash") is None

        asr_sha = sha256_file(wd.asr_doc_path)
        l2_hash = compute_l2_binding_hash(asr_doc_sha256=asr_sha, language="ja", mode="tight")
        src_doc = _make_source_units(binding_hash=l2_hash)
        wd.save_source_units(src_doc)
        assert wd.load_source_units(expected_binding_hash=l2_hash) == src_doc

        # Tampering with asr_doc.json invalidates L1 via SHA-256 mismatch
        asr_tampered = wd.asr_doc_path.read_text(encoding="utf-8").replace(
            "最初の案内です。", "改ざんされました。"
        )
        wd.asr_doc_path.write_text(asr_tampered, encoding="utf-8")
        assert not wd.is_layer_valid("l1_asr", l1_hash)
        assert wd.load_asr_document(expected_binding_hash=l1_hash) is None

        # Cascading invalidation clears L2 onwards
        wd.invalidate_layer("l2_segment", cascade=True)
        assert not wd.is_layer_valid("l2_segment", l2_hash)
        assert wd.load_source_units(expected_binding_hash=l2_hash) is None


class TestL3BatchCheckpointingAndResume:
    def test_l3_partial_batch_resume_ignores_tmp_and_stale_batches(
        self, tmp_path: Path
    ) -> None:
        wd = WorkDir(tmp_path / "demo.mp4.work")
        wd.ensure_layout()
        src_doc = _make_source_units()
        u0, u1, u2 = src_doc.units

        l3_hash = compute_l3_binding_hash(
            source_digest=src_doc.source_digest,
            backend="ollama",
            model="local-ja-zh",
            batch_size=1,
            reasoning_effort="",
            glossary_sha256="",
            prompt_version="v1",
        )

        # Save batch 0 and batch 1 under current binding hash
        b0 = TranslationBatchDocument(
            batch_index=0,
            start_unit_index=0,
            end_unit_index=1,
            binding_hash=l3_hash,
            units=(_translated_for(u0, "这是第一句引导。"),),
        )
        b1 = TranslationBatchDocument(
            batch_index=1,
            start_unit_index=1,
            end_unit_index=2,
            binding_hash=l3_hash,
            units=(_translated_for(u1, "让我们继续下一步。"),),
        )
        wd.save_translation_batch(b0)
        wd.save_translation_batch(b1)

        # Simulate crashed tmp file and a stale batch_0002 from an older binding hash
        (wd.batches_dir / "batch_0002.json.tmp.99999").write_text("{broken", encoding="utf-8")
        stale_b2 = TranslationBatchDocument(
            batch_index=2,
            start_unit_index=2,
            end_unit_index=3,
            binding_hash="old-stale-binding",
            units=(_translated_for(u2, "旧版译文"),),
        )
        wd.save_translation_batch(stale_b2)

        # Resume finds only matching completed batches 0 and 1
        completed = wd.load_completed_translation_batches(expected_binding_hash=l3_hash)
        assert [b.batch_index for b in completed] == [0, 1]
        assert completed[0].units[0].text == "这是第一句引导。"
        assert completed[1].units[0].text == "让我们继续下一步。"

        # Attempting commit before batch 2 is redone fails cleanly without writing translated.json
        with pytest.raises(CacheError, match="Incomplete L3 batches"):
            wd.commit_translated_units(
                sources=src_doc.units,
                expected_binding_hash=l3_hash,
                source_digest=src_doc.source_digest,
            )
        assert not wd.translated_path.exists()

        # Resume translates remaining batch 2 and commits
        b2 = TranslationBatchDocument(
            batch_index=2,
            start_unit_index=2,
            end_unit_index=3,
            binding_hash=l3_hash,
            units=(_translated_for(u2, "到这里就完成了。"),),
        )
        wd.save_translation_batch(b2)

        committed = wd.commit_translated_units(
            sources=src_doc.units,
            expected_binding_hash=l3_hash,
            source_digest=src_doc.source_digest,
        )
        assert len(committed.units) == 3
        assert [u.text for u in committed.units] == [
            "这是第一句引导。",
            "让我们继续下一步。",
            "到这里就完成了。",
        ]
        assert wd.is_layer_valid("l3_translate", l3_hash)
        assert wd.load_translated_units(expected_binding_hash=l3_hash) == committed
        assert wd.load_translated_units(expected_binding_hash="other-hash") is None

    def test_corrupted_batch_index_mismatch_raises_cache_corruption(
        self, tmp_path: Path
    ) -> None:
        wd = WorkDir(tmp_path / "demo.mp4.work")
        wd.ensure_layout()
        src_doc = _make_source_units()
        u0 = src_doc.units[0]
        bad_batch = TranslationBatchDocument(
            batch_index=5,
            start_unit_index=0,
            end_unit_index=1,
            binding_hash="bind",
            units=(_translated_for(u0, "测试"),),
        )
        atomic_write_json(wd.batch_path(0), bad_batch.to_dict())

        assert wd.prune_stale_translation_batches(expected_binding_hash="bind", max_batches=1) == 0
        with pytest.raises(CacheCorruptionError, match="mismatched batch_index"):
            wd.load_completed_translation_batches(expected_binding_hash="bind")
        with pytest.raises(CacheCorruptionError, match="mismatched batch_index"):
            wd.commit_translated_units(sources=src_doc.units, expected_binding_hash="bind")

    def test_l3_commit_prunes_old_batches_only_after_full_coverage(self, tmp_path: Path) -> None:
        wd = WorkDir(tmp_path / "demo.mp4.work")
        wd.ensure_layout()
        sources = _make_source_units().units
        first = TranslationBatchDocument(0, 0, 1, "current", (_translated_for(sources[0], "新译文"),))
        wd.save_translation_batch(first)
        old_index, old_schema, unreadable = (wd.batch_path(index) for index in (2, 3, 5))
        atomic_write_json(old_index, {**first.to_dict(), "binding_hash": "old"})
        atomic_write_json(old_schema, {"binding_hash": "old", "schema_version": "obsolete"})
        assert wd.load_completed_translation_batches(expected_binding_hash="current") == [first]

        unreadable.write_text("{broken", encoding="utf-8")
        with pytest.raises(CacheCorruptionError, match=unreadable.name):
            wd.commit_translated_units(sources=sources, expected_binding_hash="current")
        assert not wd.translated_path.exists()
        assert all(path.is_file() for path in (old_index, old_schema, unreadable))

        last = TranslationBatchDocument(1, 1, 3, "current", tuple(
            _translated_for(source, "新译文") for source in sources[1:]
        ))
        wd.save_translation_batch(last)
        committed = wd.commit_translated_units(sources=sources, expected_binding_hash="current")
        assert committed.units == first.units + last.units
        assert wd.load_translated_units(expected_binding_hash="current") == committed
        assert set(wd.batches_dir.iterdir()) == {wd.batch_path(0), wd.batch_path(1)}
