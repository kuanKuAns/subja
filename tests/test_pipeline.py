"""Exercise real cache boundaries and renderers with mocked media and HTTP."""

import json
import warnings
from contextlib import contextmanager
from unittest.mock import Mock

import httpx
import pytest

from subja import pipeline
from subja.cache import LAYER_ORDER, WorkDir, WorkDirLockError, atomic_write_json, sha256_file
from subja.core.render import parse_srt
from subja.schema import read_json_file
from tests.helpers import payload, segment

CUES = (
    ("古い剣を手に入れた。", 1000, 2700),
    ("森の門を開けよう。", 4000, 5900),
    ("灯りが遠くに見える。", 15000, 16900),
)
TRANSLATIONS = ("撿到了舊剣。", "打开森林的门。", "远处亮起了灯。")


@pytest.fixture
def setup(tmp_path, monkeypatch):
    video = tmp_path / "episode.mp4"
    video.write_bytes(b"fictional video input")
    srt = tmp_path / "checked.srt"
    srt.write_text(
        "\n\n".join(
            f"{i}\n00:00:{start / 1000:06.3f} --> 00:00:{end / 1000:06.3f}\n{text}"
            for i, (text, start, end) in enumerate(CUES, 1)
        ).replace(".", ","),
        encoding="utf-8",
    )
    state = {"calls": [], "failure": None, "texts": TRANSLATIONS, "contexts": []}
    for label in ("whisper_bin", "whisper_model", "vad_model"):
        file = tmp_path / label
        file.write_bytes(label.encode())
        monkeypatch.setattr(pipeline, f"resolve_{label}", lambda value, file=file: file)
        monkeypatch.setattr(pipeline.whisper, f"resolve_{label}", lambda value, file=file: file)
    monkeypatch.setattr(pipeline, "detect_cjk_font", lambda font=None: (font or "SimHei", 0.82))
    monkeypatch.setattr(pipeline, "resolve_executable", lambda name: tmp_path / name)
    monkeypatch.setattr(pipeline.media, "count_ass_packets", lambda path: sum(
        line.startswith("Dialogue:") for line in path.read_text(encoding="utf-8").splitlines()
    ))
    monkeypatch.setenv("SUBJA_OLLAMA_URL", "http://mock.local")
    monkeypatch.setenv("SUBJA_OPENAI_BASE_URL", "http://mock.local/v1")
    monkeypatch.setenv("SUBJA_OPENAI_API_KEY", "fictional-secret-for-tests")
    probe = Mock(return_value=pipeline.media.MediaInfo(18000, 1280, 720, ()))
    monkeypatch.setattr(pipeline.media, "probe_media", probe)
    monkeypatch.setattr(pipeline.media, "extract_audio_wav", lambda source, output: output.write_bytes(b"wav"))
    native = payload(*(segment([(text, start, end)]) for text, start, end in CUES))

    def fake_whisper(args, **kwargs):
        from pathlib import Path
        from subprocess import CompletedProcess

        state["calls"].append("whisper")
        atomic_write_json(Path(args[args.index("-of") + 1]).with_suffix(".json"), native)
        return CompletedProcess(args, 0, "synthetic whisper log")

    monkeypatch.setattr(pipeline.whisper.subprocess, "run", fake_whisper)

    def request(req):
        body = json.loads(req.content)
        if req.url.path == "/api/generate":
            state["calls"].append("unload")
            assert body["keep_alive"] == 0
            return httpx.Response(200)
        message = json.loads(body["messages"][-1]["content"])
        indices = tuple(item["index"] for item in message["items"])
        state["calls"].append(indices)
        state["contexts"].append(message.get("context_previous", []))
        if state["failure"] in indices:
            raise KeyboardInterrupt
        content = json.dumps({"translations": [
            {"index": index, "text": state["texts"][index]} for index in indices
        ]})
        if req.url.path.endswith("/chat/completions"):
            assert req.headers["Authorization"] == "Bearer fictional-secret-for-tests"
            return httpx.Response(200, json={"choices": [{"message": {"content": content}}],
                                             "usage": {"total_tokens": 12}})
        assert req.url.path == "/api/chat"
        return httpx.Response(200, json={"message": {"content": content},
                                         "prompt_eval_count": 7, "eval_count": 5})

    for adapter in (pipeline.ollama, pipeline.openai_compat):
        translate = adapter.translate
        monkeypatch.setattr(adapter, "translate", lambda *a, translate=translate, **kw:
                            translate(*a, transport=httpx.MockTransport(request), **kw))
    return video, srt, state, probe


def run(path=None, **kwargs):
    return pipeline.run_pipeline(path, model="synthetic-translator", batch_size=1, **kwargs)


def test_video_four_layers(setup):
    video, _, state, probe = setup
    result = run(video, unload_after=True)
    assert state["calls"] == ["whisper", (0,), (1,), (2,), "unload"]
    probe.assert_called_once_with(video)
    work = WorkDir(result.work_dir)
    for path in (work.media_json_path, work.audio_wav_path, work.whisper_native_json_path,
                 work.whisper_log_path, work.asr_doc_path, work.source_units_path,
                 work.translated_path, work.qc_path, work.usage_path, work.render_manifest_path):
        assert path.is_file()
    manifest = work.read_manifest()
    assert manifest["status"] == "complete"
    assert manifest["input"]["video_sha256"] == sha256_file(video)
    for entry in manifest["layers"].values():
        assert entry["artifact_sha256"] == sha256_file(work.root / entry["artifact_path"])
    assert set(result.outputs) == {"zh", "bilingual", "ass"}
    assert all(path.read_bytes() == (work.l4_dir / path.name).read_bytes() for path in result.outputs.values())
    assert "PlayResX: 1280" in result.outputs["ass"].read_text()
    assert "剑" in result.outputs["zh"].read_text()
    assert "剣" in work.translated_path.read_text()
    usage = read_json_file(work.usage_path)
    assert (usage["requests_total"], usage["total_tokens"]) == (3, 36)
    qc = read_json_file(work.qc_path)
    assert qc["status"] == "PASS_WITH_WARNINGS"
    assert [item["code"] for item in qc["issues"]] == ["ASR_LONG_GAP_OR_STRETCH"]


def test_cache_restores_deleted_export_and_switches_mode(setup):
    video, _, state, probe = setup
    initial = run(video)
    initial.outputs["zh"].unlink()
    assert run(video).reused_layers == LAYER_ORDER
    assert initial.outputs["zh"].is_file()
    result = run(video, mode="sentence")
    assert result.reused_layers == ("l1_asr",)
    assert state["calls"].count("whisper") == 1
    assert len(state["calls"]) == 7
    assert probe.call_count == 1
    assert read_json_file(WorkDir(initial.work_dir).render_manifest_path)["max_cue_chars"] == 26


@pytest.mark.parametrize("force,expected", [
    ("force_translate", ("l1_asr", "l2_segment")), ("force_asr", ()),
])
def test_force_cascades(setup, force, expected):
    video, _, state, _ = setup
    initial = run(video)
    work = WorkDir(initial.work_dir)
    (work.l4_dir / "obsolete.ass").touch()
    assert run(video, **{force: True}).reused_layers == expected
    assert state["calls"].count("whisper") == (1 if force == "force_translate" else 2)
    assert state["calls"].count((0,)) == 2
    assert not (work.l4_dir / "obsolete.ass").exists()


@pytest.mark.parametrize("layer,input_kind", [
    ("l1_asr", "srt"), ("l4_render", "srt"), ("l4_render", "glossary"),
])
def test_invalidation_preserves_inputs_in_cache_layers(setup, layer, input_kind):
    video, srt, state, _ = setup
    force_asr = layer == "l1_asr"
    initial = run(video, from_srt=srt) if force_asr else run(video)
    work = WorkDir(initial.work_dir)
    protected = work.root / layer / ("imported.srt" if input_kind == "srt" else "glossary.json")
    if input_kind == "glossary":
        atomic_write_json(protected, [{"src": "古い剣", "dst": "古剑"}])
    elif not force_asr:
        protected.write_bytes(srt.read_bytes())

    candidates = [protected]
    if input_kind == "srt":
        link = work.l1_dir / "linked.srt" if force_asr else video.with_name("linked.srt")
        try:
            link.symlink_to(srt if force_asr else protected)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:
                raise
        else:
            candidates.append(link)
    calls = list(state["calls"])
    layers_before = work.read_manifest()["layers"]
    original = protected.read_bytes()
    for candidate in candidates:
        kwargs = {"from_srt" if input_kind == "srt" else "glossary": candidate}
        with pytest.raises(pipeline.PipelineError, match="remove a protected input") as error:
            run(video, force_asr=force_asr, **kwargs)
        assert str(candidate) in str(error.value)
        assert candidate.is_file()
        assert protected.read_bytes() == original
        assert work.read_manifest()["layers"] == layers_before
    assert state["calls"] == calls
    assert all((work.root / name).is_dir() for name in LAYER_ORDER)


def test_resume_only_missing_batches(setup):
    video, _, state, _ = setup
    state["failure"] = 1
    with pytest.raises(KeyboardInterrupt):
        run(video)
    work = WorkDir(video.with_name(video.name + ".work"))
    assert work.read_manifest()["status"] == "incomplete"
    assert work.batch_path(0).is_file()
    assert not work.batch_path(1).exists()
    assert not work.translated_path.exists()
    saved = work.batch_path(0).read_bytes()
    work.batch_path(1).write_text("{broken", encoding="utf-8")
    atomic_write_json(work.batch_path(2), {"binding_hash": "old", "batch_index": 99})
    work.batch_path(5).write_text("{broken", encoding="utf-8")
    state["failure"] = None
    assert run(video).reused_layers == ("l1_asr", "l2_segment")
    assert state["calls"] == ["whisper", (0,), (1,), (1,), (2,)]
    assert work.batch_path(0).read_bytes() == saved
    assert not work.batch_path(5).exists()
    assert state["contexts"][-2] == [{"source_text": CUES[0][0], "translated_text": TRANSLATIONS[0]}]


@pytest.mark.parametrize("style,event_multiplier", [("cc_box", 1), ("bottom_bar", 2)])
def test_render_from_workdir_preserves_translation(setup, tmp_path, style, event_multiplier):
    video, _, state, _ = setup
    first = run(video, work_dir=tmp_path / "cache")
    work = WorkDir(first.work_dir)
    before = work.translated_path.read_bytes()
    calls = list(state["calls"])
    video.unlink()
    result = pipeline.render_pipeline(work.root, style=style, resolution="3840x2160", srt_format="zh")
    assert state["calls"] == calls
    assert work.translated_path.read_bytes() == before
    assert set(result.outputs) == {"ass", "zh"}
    assert result.outputs["ass"] == first.outputs["ass"]
    assert "PlayResX: 3840" in result.outputs["ass"].read_text()
    report = read_json_file(work.render_manifest_path)
    assert report["style"]["font_scale"] == 0.82
    assert report["style"]["preset"] == style
    assert report["ass_event_count"] == event_multiplier * report["cue_count"]


@pytest.mark.parametrize("kind", ["positional", "option", "missing-video"])
def test_srt_without_video(setup, tmp_path, kind):
    _, srt, state, probe = setup
    if kind == "positional":
        result = run(srt)
    elif kind == "option":
        result = run(from_srt=srt)
    else:
        result = run(tmp_path / "missing.mp4", from_srt=srt)
    probe.assert_not_called()
    assert state["calls"] == [(0,), (1,), (2,)]
    assert "PlayResX: 1920" in result.outputs["ass"].read_text()
    work = WorkDir(result.work_dir)
    assert (work.l1_dir / "imported.srt").is_file()
    assert read_json_file(work.media_json_path)["srt_sha256"] == sha256_file(srt)


def test_srt_burn_requires_video_before_models(setup, monkeypatch):
    _, srt, state, _ = setup
    monkeypatch.delenv("SUBJA_MODEL", raising=False)
    with pytest.raises(pipeline.PipelineError, match="existing video"):
        pipeline.run_pipeline(from_srt=srt, burn=True)
    assert state["calls"] == []


@pytest.mark.parametrize("kind", ["audio", "from-srt", "cached-audio"])
def test_audio_burn_stops_after_media_probe(setup, monkeypatch, kind):
    video, srt, state, probe = setup
    audio = video.with_suffix(".m4a")
    video.rename(audio)
    probe.return_value = pipeline.media.MediaInfo(18000, 0, 0, ())
    if kind == "cached-audio":
        work = WorkDir(run(audio).work_dir)
        cached_asr = work.asr_doc_path.read_bytes()
        probe.reset_mock()
    calls = list(state["calls"])
    extract = Mock()
    import_srt = Mock()
    monkeypatch.setattr(pipeline.media, "extract_audio_wav", extract)
    monkeypatch.setattr(pipeline.whisper, "import_from_srt", import_srt)
    with pytest.raises(pipeline.PipelineError, match="valid video stream"):
        run(audio, burn=True, from_srt=srt if kind == "from-srt" else None)
    extract.assert_not_called()
    import_srt.assert_not_called()
    assert state["calls"] == calls
    if kind == "cached-audio":
        probe.assert_not_called()
        assert work.asr_doc_path.read_bytes() == cached_asr
    else:
        probe.assert_called_once_with(audio)


def test_render_missing_cache(tmp_path):
    source = tmp_path / "absent" / "missing.mp4"
    with pytest.raises(pipeline.PipelineError, match="Missing L3"):
        pipeline.render_pipeline(source)
    assert not source.parent.exists()


def test_render_requires_committed_l3_even_when_translated_file_exists(setup, monkeypatch):
    video, _, _, _ = setup
    work = WorkDir(run(video).work_dir)
    load = Mock(wraps=work.load_translated_units)
    monkeypatch.setattr(WorkDir, "load_translated_units", load)
    manifest = work.read_manifest()
    committed = manifest["layers"]["l3_translate"]
    for entry in (None, {"binding_hash": ""}):
        manifest["layers"]["l3_translate"] = entry
        work.write_manifest(manifest)
        with pytest.raises(pipeline.PipelineError, match="Missing or invalid L3 translations"):
            pipeline.render_pipeline(video)
    work.manifest_path.unlink()
    with pytest.raises(pipeline.PipelineError, match="Missing or invalid L3 translations"):
        pipeline.render_pipeline(video)
    load.assert_not_called()
    assert work.translated_path.is_file()

    manifest["layers"]["l3_translate"] = committed
    work.write_manifest(manifest)
    work.translated_path.write_bytes(work.translated_path.read_bytes() + b"\n")
    with pytest.raises(pipeline.PipelineError, match="Missing or invalid L3 translations"):
        pipeline.render_pipeline(video)
    load.assert_called_once_with(expected_binding_hash=committed["binding_hash"])


def test_tight_max_cue_override(setup):
    video, _, state, _ = setup
    state["texts"] = ("古剑安放在长廊尽头的高台上。", *TRANSLATIONS[1:])
    result = run(video, max_cue_chars=8)
    zh_cues = parse_srt(result.outputs["zh"].read_text())
    assert len(zh_cues) > len(CUES)
    assert all(len(cue.text.replace("\n", "")) <= 8 for cue in zh_cues)


def test_openai_usage_and_no_credentials(setup):
    video, _, _, _ = setup
    result = run(video, backend="openai", reasoning_effort="low")
    work = WorkDir(result.work_dir)
    assert read_json_file(work.usage_path)["total_tokens"] == 36
    for path in work.root.rglob("*.json"):
        assert "fictional-secret-for-tests" not in path.read_text()


def test_burn_reuses_cached_ass_and_checks_event_count(setup, monkeypatch, tmp_path):
    video, _, _, _ = setup
    result = run(video, style="bottom_bar")
    work = WorkDir(result.work_dir)
    cached_ass = work.l4_dir / result.outputs["ass"].name
    count = Mock(return_value=read_json_file(work.render_manifest_path)["ass_event_count"])
    monkeypatch.setattr(pipeline.media, "count_ass_packets", count)
    encode = Mock(side_effect=lambda source, ass, output, **kw: output)
    monkeypatch.setattr(pipeline.media, "burn_subtitles", encode)
    output = tmp_path / "encoded.mp4"
    assert pipeline.burn_pipeline(video, out=output, crf=21, preset="fast", threads=2,
                                  audio_codec="copy", verify_ass_packets=True) == output
    count.assert_called_once_with(cached_ass)
    encode.assert_called_once_with(video, cached_ass, output, crf=21, preset="fast", threads=2,
                                    audio_codec="copy")


def test_run_bottom_bar_burn_checks_packets_and_keeps_work_lock(setup, monkeypatch, tmp_path):
    video, _, _, _ = setup
    work = WorkDir(video.with_name(video.name + ".work"))

    def encode(source, ass, output, **kwargs):
        with pytest.raises(WorkDirLockError), work.lock():
            pytest.fail("work lock was released before burn")
        assert ass.is_file()
        return output

    monkeypatch.setattr(pipeline.media, "burn_subtitles", encode)
    count = Mock(wraps=pipeline.media.count_ass_packets)
    monkeypatch.setattr(pipeline.media, "count_ass_packets", count)
    result = run(video, out_dir=tmp_path / "export", style="bottom_bar", burn=True)
    assert result.burned_video == tmp_path / "export/episode.subja.mp4"
    assert [call.args for call in count.call_args_list] == [
        (work.l4_dir / "episode.ass",), (result.outputs["ass"],),
    ]


@pytest.mark.parametrize("check", ["PASS", "mismatch", "SKIPPED"])
def test_bottom_bar_render_checks_packets_before_publication(setup, monkeypatch, tmp_path, check):
    video, _, _, _ = setup
    work = WorkDir(video.with_name(video.name + ".work"))
    out = tmp_path / "subtitles"
    resolve = Mock(return_value=tmp_path / "ffprobe")
    count = Mock(wraps=pipeline.media.count_ass_packets)
    if check == "SKIPPED":
        resolve.side_effect = pipeline.ConfigError("ffprobe unavailable")
    elif check == "mismatch":
        count.return_value = 0
    monkeypatch.setattr(pipeline, "resolve_executable", resolve)
    monkeypatch.setattr(pipeline.media, "count_ass_packets", count)
    if check == "mismatch":
        with pytest.raises(pipeline.PipelineError, match="packet count differs"):
            run(video, style="bottom_bar", out_dir=out)
        assert not list(work.l4_dir.iterdir())
        assert not out.exists()
        assert work.read_manifest()["layers"]["l4_render"] is None
    else:
        with warnings.catch_warnings(record=True) as emitted:
            warnings.simplefilter("error", RuntimeWarning)
            result = run(video, style="bottom_bar", out_dir=out)
        assert all(path.is_file() for path in result.outputs.values())
        assert read_json_file(work.render_manifest_path)["ass_packet_check"] == check
        assert work.read_manifest()["layers"]["l4_render"] is not None
        if check == "SKIPPED":
            assert len(emitted) == 1 and emitted[0].category is RuntimeWarning
            assert "ffprobe not found; skipped bottom_bar" in str(emitted[0].message)
        else:
            assert emitted == []
    resolve.assert_called_once_with("ffprobe")
    if check == "SKIPPED":
        count.assert_not_called()
    else:
        count.assert_called_once_with(work.l4_dir / "episode.ass")


def test_clean_cascade_dry_run_and_all(setup):
    video, _, _, _ = setup
    first = run(video)
    work = WorkDir(first.work_dir)
    assert pipeline.clean_work_dir(video, layer="l3", dry_run=True) == [work.l3_dir, work.l4_dir]
    assert work.translated_path.exists()
    with pytest.raises(pipeline.PipelineError, match="confirm"):
        pipeline.clean_work_dir(video, layer="l3")
    assert pipeline.clean_work_dir(video, layer="l3", yes=True) == [work.l3_dir, work.l4_dir]
    assert work.source_units_path.exists()
    assert not work.l3_dir.exists()
    assert work.read_manifest()["layers"]["l3_translate"] is None
    assert pipeline.clean_work_dir(video, all=True, yes=True) == [work.root]
    assert not work.root.exists()
    assert all(path.is_file() for path in first.outputs.values())


def test_clean_lock_conflict(setup):
    video, _, _, _ = setup
    work = WorkDir(run(video).work_dir)
    with work.lock():
        for flags in ({"dry_run": True}, {"all": True, "yes": True}):
            with pytest.raises(WorkDirLockError):
                pipeline.clean_work_dir(video, **flags)
    assert work.translated_path.is_file()


def test_clean_protects_unrelated_files(tmp_path):
    work = tmp_path / "custom"
    WorkDir(work).ensure_layout()
    unrelated = work / "notes.txt"
    unrelated.touch()
    with pytest.raises(pipeline.PipelineError, match="unrelated"):
        pipeline.clean_work_dir(work, all=True, yes=True)
    assert unrelated.is_file()


@pytest.mark.parametrize("kind", ["ordinary", "empty", "corrupt", "manifest_dir", "missing"])
def test_clean_rejects_invalid_work_dir_without_creating_locks(tmp_path, kind):
    work = WorkDir(tmp_path / "custom.work")
    if kind != "missing":
        work.root.mkdir()
    if kind in ("ordinary", "corrupt"):
        work.l4_dir.mkdir()
        (work.l4_dir / "notes.txt").write_text("keep this", encoding="utf-8")
    if kind == "corrupt":
        work.manifest_path.write_text("{broken", encoding="utf-8")
    if kind == "manifest_dir":
        work.manifest_path.mkdir()
    before = set(work.root.rglob("*"))
    for flags in ({"yes": True}, {"all": True, "yes": True}, {"dry_run": True}):
        with pytest.raises(pipeline.PipelineError, match="valid subja work directory"):
            pipeline.clean_work_dir(work.root, **flags)
        assert work.root.exists() == (kind != "missing")
        assert not work.lock_path.exists()
        assert not list(work.root.parent.glob("*.subja.lock"))
        assert set(work.root.rglob("*")) == before


def test_render_and_burn_do_not_recreate_work_dir_after_concurrent_clean(setup, monkeypatch):
    video, _, _, _ = setup
    first = run(video)
    work = WorkDir(first.work_dir)
    lock = WorkDir.lock

    @contextmanager
    def clean_before_lock(self, *, entry_locked=False, create=True):
        if not entry_locked:
            assert self.root.is_dir()
            pipeline.clean_work_dir(self.root, all=True, yes=True)
        with lock(self, entry_locked=entry_locked, create=create) as locked:
            yield locked

    monkeypatch.setattr(WorkDir, "lock", clean_before_lock)
    with pytest.raises(pipeline.PipelineError, match="Missing L3 translations"):
        pipeline.render_pipeline(video)
    assert not work.root.exists()

    work.ensure_layout()
    encode = Mock(side_effect=lambda source, ass, output, **kwargs: output)
    monkeypatch.setattr(pipeline.media, "burn_subtitles", encode)
    assert pipeline.burn_pipeline(video) == video.with_suffix(".subja.mp4")
    assert encode.call_args.args[1] == first.outputs["ass"]
    assert not work.root.exists()


def test_rerender_does_not_overwrite_imported_subtitles(setup):
    video, srt, _, _ = setup
    imported = video.with_suffix(".zh.srt")
    srt.rename(imported)
    original = imported.read_bytes()
    run(video, from_srt=imported, srt_format="bilingual")
    with pytest.raises(pipeline.PipelineError, match="overwrite an input"):
        pipeline.render_pipeline(video, srt_format="zh")
    assert imported.read_bytes() == original
