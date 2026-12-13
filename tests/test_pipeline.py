"""Exercise real cache boundaries and renderers with mocked media and HTTP."""

import json
from contextlib import contextmanager
from threading import Event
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
    monkeypatch.setenv("SUBJA_OLLAMA_URL", "http://mock.local")
    monkeypatch.setenv("SUBJA_OPENAI_BASE_URL", "http://mock.local/v1")
    monkeypatch.setenv("SUBJA_OPENAI_API_KEY", "fictional-secret-for-tests")
    probe = Mock(return_value=pipeline.media.MediaInfo(18000, 1280, 720, ()))
    monkeypatch.setattr(pipeline.media, "probe_media", probe)
    monkeypatch.setattr(pipeline.media, "extract_audio_wav",
                        lambda source, output, **kw: output.write_bytes(b"wav"))
    native = payload(*(segment([(text, start, end)]) for text, start, end in CUES))

    def fake_whisper(args, **kwargs):
        from pathlib import Path
        from subprocess import CompletedProcess

        state["calls"].append("whisper")
        atomic_write_json(Path(args[args.index("-of") + 1]).with_suffix(".json"), native)
        return CompletedProcess(args, 0, "synthetic whisper log")

    monkeypatch.setattr(pipeline.whisper.subprocess, "run", fake_whisper)
    monkeypatch.setattr(pipeline.whisper, "_run_cancellable", lambda args, *a, **kw: fake_whisper(args))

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


def test_progress_reports_stages_batches_and_full_cache_hits(setup, monkeypatch):
    video, _, _, _ = setup
    events, legacy = [], []
    monkeypatch.setenv("OPENAI_API_KEY", "Source cues ready")
    monkeypatch.setattr(pipeline.media, "burn_subtitles", lambda video, ass, out, **kw: out)
    run(video, burn=True, progress=legacy.append, on_progress=events.append)
    assert all(isinstance(event, pipeline.ProgressEvent) for event in events)
    assert [event.stage for event in events] == [
        "l1_asr", "l1_asr", "l1_asr", "l2_segment", "l3_translate", "l3_translate",
        "l3_translate", "l4_render", "burn", "burn",
    ]
    assert [(event.current, event.total) for event in events[4:7]] == [(1, 3), (2, 3), (3, 3)]
    assert not any(event.cache_hit for event in events)
    assert events[3].message == "[REDACTED]."
    assert [message.split()[0] for message in legacy] == ["L1", "L2", "L3", "L4", "Burn"]

    events.clear()
    assert run(video, on_progress=events.append).reused_layers == LAYER_ORDER
    assert [event.stage for event in events] == list(LAYER_ORDER)
    assert all(event.cache_hit for event in events)
    assert (events[2].current, events[2].total) == (3, 3)


@pytest.mark.parametrize("stop_stage", ["l2_segment", "l3_translate"])
def test_pipeline_cancellation_marks_manifest_incomplete_and_resumes(setup, stop_stage):
    video, _, state, _ = setup
    cancel = Event()

    def stop(event):
        if event.stage == stop_stage:
            cancel.set()

    with pytest.raises(pipeline.PipelineCancelledError):
        run(video, on_progress=stop, cancel_event=cancel)
    work = WorkDir(video.with_name(video.name + ".work"))
    assert work.read_manifest()["status"] == "incomplete"
    assert not work.translated_path.exists()
    has_checkpoint = stop_stage == "l3_translate"
    assert work.batch_path(0).is_file() == has_checkpoint
    saved = work.batch_path(0).read_bytes() if has_checkpoint else None
    assert state["calls"] == (["whisper", (0,)] if has_checkpoint else ["whisper"])

    cancel.clear()
    events = []
    run(video, cancel_event=cancel, on_progress=events.append)
    assert state["calls"] == ["whisper", (0,), (1,), (2,)]
    assert events[2].cache_hit == has_checkpoint
    if saved is not None:
        assert work.batch_path(0).read_bytes() == saved
    assert work.read_manifest()["status"] == "complete"


@pytest.mark.parametrize("during_whisper", [False, True])
def test_l1_cancellation_during_subprocess(setup, monkeypatch, during_whisper):
    video, _, state, _ = setup
    events = []
    cancel = Event()
    if during_whisper:
        adapter, name = pipeline.whisper, "run_whisper_asr"
        error = pipeline.whisper.WhisperCancelledError
        message = "Running Whisper speech recognition"
    else:
        adapter, name = pipeline.media, "extract_audio_wav"
        error = pipeline.media.MediaCancelledError
        message = "Extracting audio track"

    def interrupt(*args, cancel_event, **kwargs):
        assert cancel_event is cancel
        assert events[-1] == pipeline.ProgressEvent("l1_asr", 0, 0, message=message)
        cancel_event.set()
        raise error("Cancelled")

    monkeypatch.setattr(adapter, name, interrupt)
    with pytest.raises(pipeline.PipelineCancelledError):
        run(video, on_progress=events.append, cancel_event=cancel)
    assert [event.message for event in events] == (
        ["Extracting audio track", message] if during_whisper else [message]
    )
    work = WorkDir(video.with_name(video.name + ".work"))
    assert work.read_manifest()["status"] == "incomplete"
    assert not work.asr_doc_path.exists()
    assert state["calls"] == []


@pytest.mark.parametrize("standalone", [False, True])
def test_burn_cancellation_during_subprocess(setup, monkeypatch, standalone):
    video, _, _, _ = setup
    events = []
    cancel = Event()

    def encode(*args, cancel_event, **kwargs):
        assert cancel_event is cancel
        assert events[-1] == pipeline.ProgressEvent("burn", 0, 0, message="Burning hard subtitles")
        cancel_event.set()
        raise pipeline.media.MediaCancelledError("Cancelled")

    monkeypatch.setattr(pipeline.media, "burn_subtitles", encode)
    if standalone:
        run(video)
        operation = pipeline.burn_pipeline
    else:
        operation = lambda *args, **kwargs: run(*args, burn=True, **kwargs)
    with pytest.raises(pipeline.PipelineCancelledError):
        operation(video, on_progress=events.append, cancel_event=cancel)
    assert [event.message for event in events if event.stage == "burn"] == ["Burning hard subtitles"]
    work = WorkDir(video.with_name(video.name + ".work"))
    assert work.read_manifest()["status"] == ("complete" if standalone else "incomplete")


def test_standalone_render_and_burn_progress_and_cancellation(setup, monkeypatch):
    video, _, _, _ = setup
    run(video)
    events = []
    cancel = Event()
    encode = Mock(side_effect=lambda video, ass, out, **kw: out)
    monkeypatch.setattr(pipeline.media, "burn_subtitles", encode)
    pipeline.render_pipeline(video, on_progress=events.append, cancel_event=cancel)
    pipeline.burn_pipeline(video, on_progress=events.append, cancel_event=cancel)
    assert [(event.stage, event.current, event.total) for event in events] == [
        ("l4_render", 1, 1), ("burn", 0, 0), ("burn", 1, 1),
    ]
    cancel.set()
    for operation in (pipeline.render_pipeline, pipeline.burn_pipeline):
        with pytest.raises(pipeline.PipelineCancelledError):
            operation(video, on_progress=events.append, cancel_event=cancel)
    assert len(events) == 3
    assert encode.call_count == 1


@pytest.mark.parametrize("style", ["default", "cc_box"])
def test_render_from_workdir_preserves_translation(setup, tmp_path, style):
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
    assert report["ass_event_count"] == report["cue_count"]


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


def test_preview_is_in_memory_and_matches_export_layout(setup, tmp_path, monkeypatch):
    video, _, state, probe = setup
    state["texts"] = (
        "撿到了舊剣。沿着石阶一路走到山顶，远处的灯光照亮整条道路。最后在城门旁休息。",
        *TRANSLATIONS[1:],
    )
    result = run(video, mode="sentence", style="cc_box", resolution="1920x1080")
    work = WorkDir(result.work_dir)
    qc = read_json_file(work.qc_path)
    qc["sensitive_fixture"] = "fictional-secret-for-tests"
    atomic_write_json(work.qc_path, qc)
    file_hashes = {path: sha256_file(path) for path in tmp_path.rglob("*") if path.is_file()}
    calls = list(state["calls"])
    writer = Mock(side_effect=AssertionError("preview wrote a cache artifact"))
    monkeypatch.setattr(pipeline, "atomic_write_json", writer)
    monkeypatch.setattr(pipeline, "atomic_write_text", writer)
    monkeypatch.setattr(pipeline, "atomic_write_bytes", writer)

    preview = pipeline.preview_render_pipeline(work.root, style="cc_box", resolution="1920x1080")
    assert json.loads(json.dumps(preview)) == preview
    assert preview["units"][0]["text"] == state["texts"][0]
    rows = preview["rows"]
    assert "剑" in rows[0]["zh_text"] and "剣" not in rows[0]["zh_text"]
    assert len(rows) > len(CUES)
    assert [row["zh_text"] for row in rows] == [cue.text for cue in parse_srt(result.outputs["zh"].read_text())]
    assert [row["source_indices"] for row in rows] == [[0]] * (len(rows) - 2) + [[1], [2]]
    assert preview["stats"] == {
        "cue_count": len(rows),
        "max_line_chars": max(len(line) for row in rows for line in row["lines"]),
        "two_line_ratio": sum(len(row["lines"]) == 2 for row in rows) / len(rows),
        "three_line_count": 0,
    }
    assert preview["resolution"] == {"width": 1920, "height": 1080}
    assert (preview["mode"], preview["max_cue_chars"], preview["srt_format"]) == ("sentence", 26, "both")
    assert preview["font"]["name"] == "SimHei" and preview["font"]["scale"] == 0.82
    assert preview["font"]["ass_style"]["preset"] == "cc_box"
    assert preview["qc"]["sensitive_fixture"] == "[REDACTED]"
    assert state["calls"] == calls and probe.call_count == 1
    writer.assert_not_called()
    assert {path: sha256_file(path) for path in tmp_path.rglob("*") if path.is_file()} == file_hashes


def test_preview_tracks_merged_cues_and_uses_missing_cache_defaults(setup):
    _, srt, state, _ = setup
    srt.write_text(srt.read_text().replace("00:00:04,000", "00:00:02,800"), encoding="utf-8")
    state["texts"] = ("出发去海边", "的时候", TRANSLATIONS[2])
    work = WorkDir(run(srt).work_dir)
    for path in (work.source_units_path, work.media_json_path, work.qc_path):
        path.unlink()
    preview = pipeline.preview_render_pipeline(srt)
    assert preview["rows"][0]["zh_text"] == "出发去海边的时候"
    assert preview["rows"][0]["source_indices"] == [0, 1]
    assert preview["rows"][1]["source_indices"] == [2]
    assert preview["resolution"] == {"width": 1920, "height": 1080}
    assert (preview["mode"], preview["max_cue_chars"], preview["qc"]) == ("tight", 40, None)


@pytest.mark.parametrize("options", [
    {"srt_format": "unknown"}, {"style": "unknown"}, {"max_cue_chars": True},
    {"max_cue_chars": 0}, {"margin_v": -1}, {"resolution": "100x1"},
])
def test_preview_rejects_invalid_render_settings(setup, options):
    video, _, _, _ = setup
    run(video)
    with pytest.raises(pipeline.PipelineError):
        pipeline.preview_render_pipeline(video, **options)


def test_preview_and_edits_require_a_committed_l3(setup, tmp_path):
    video, _, _, _ = setup
    missing = tmp_path / "absent" / "missing.mp4"
    for operation in (pipeline.preview_render_pipeline, lambda path: pipeline.update_translations_pipeline(path, {})):
        with pytest.raises(pipeline.PipelineError, match="Missing L3 translations"):
            operation(missing)
        assert not missing.parent.exists()

    work = WorkDir(run(video).work_dir)
    manifest = work.read_manifest()
    original = manifest["layers"]["l3_translate"]
    other_artifact = work.qc_path.relative_to(work.root).as_posix()
    for entry in (
        None, {**original, "binding_hash": ""}, {**original, "artifact_sha256": "tampered"},
        {**original, "artifact_path": other_artifact, "artifact_sha256": sha256_file(work.qc_path)},
    ):
        manifest["layers"]["l3_translate"] = entry
        work.write_manifest(manifest)
        with pytest.raises(pipeline.PipelineError, match="Missing or invalid L3"):
            pipeline.preview_render_pipeline(video)
        with pytest.raises(pipeline.PipelineError, match="Missing or invalid L3"):
            pipeline.update_translations_pipeline(video, {0: "修改"})


def test_update_translations_preserves_timeline_binding_and_non_translation_qc(setup):
    video, _, state, _ = setup
    work = WorkDir(run(video, mode="sentence").work_dir)
    before = work.load_translated_units()
    layer = work.read_manifest()["layers"]["l3_translate"]
    checkpoint = work.batch_path(0).read_bytes()
    old_qc = read_json_file(work.qc_path)
    extra = {"code": "ASR_LONG_GAP_OR_STRETCH", "id": None, "range": "00:00-00:01"}
    old_qc["issues"].extend([extra, extra, {"code": "TRANSLATION_WRAPPER", "id": before.units[0].id}])
    atomic_write_json(work.qc_path, old_qc)
    summary = pipeline.update_translations_pipeline(
        work.root, {0: "這把舊剣属于 fictional-secret-for-tests。", 1: CUES[1][0]},
    )
    new_layer = work.read_manifest()["layers"]["l3_translate"]
    after = work.load_translated_units(expected_binding_hash=layer["binding_hash"])
    assert after.source_digest == before.source_digest
    assert new_layer["binding_hash"] == layer["binding_hash"] == after.binding_hash
    assert new_layer["artifact_sha256"] != layer["artifact_sha256"]
    assert new_layer["artifact_sha256"] == sha256_file(work.translated_path)
    assert [unit.to_dict() | {"text": ""} for unit in after.units] == [
        unit.to_dict() | {"text": ""} for unit in before.units
    ]
    assert after.units[0].text == "這把舊剣属于 [REDACTED]。"
    assert after.units[1].text == CUES[1][0]
    assert after.units[2] == before.units[2]
    qc = read_json_file(work.qc_path)
    assert summary == {"unit_count": 3, "updated_count": 2, "qc": qc}
    assert qc["status"] == "NEEDS_ATTENTION"
    assert qc["issues"].count(extra) == 1
    assert old_qc["issues"][0] in qc["issues"]
    assert {issue["code"] for issue in qc["issues"]} == {
        "ASR_LONG_GAP_OR_STRETCH", "JAPANESE_SOURCE_REMAINS",
    }
    assert work.batch_path(0).read_bytes() == checkpoint

    calls = list(state["calls"])
    result = run(video, mode="sentence")
    assert result.reused_layers == LAYER_ORDER[:3]
    assert state["calls"] == calls
    assert work.load_translated_units() == after
    assert "剑" in result.outputs["zh"].read_text()


def test_update_qc_uses_asr_when_source_cache_is_missing(setup):
    video, _, _, _ = setup
    work = WorkDir(run(video, language="en").work_dir)
    work.source_units_path.unlink()
    work.media_json_path.unlink()
    summary = pipeline.update_translations_pipeline(video, {0: CUES[0][0]})
    assert summary["qc"]["status"] == "PASS_WITH_WARNINGS"
    assert {issue["code"] for issue in summary["qc"]["issues"]} == {"ASR_LONG_GAP_OR_STRETCH"}


@pytest.mark.parametrize("edits", [
    [(0, "有效")], {True: "有效"}, {"1": "有效"}, {-1: "有效"}, {3: "有效"},
    {1: 123}, {0: "有效", 1: " \n\t"},
])
def test_update_rejects_invalid_edits_without_writing(setup, edits):
    video, _, _, _ = setup
    work = WorkDir(run(video).work_dir)
    paths = [work.manifest_path, work.translated_path, work.qc_path]
    saved = [path.read_bytes() for path in paths]
    with pytest.raises(pipeline.PipelineError, match="edit"):
        pipeline.update_translations_pipeline(video, edits)
    assert [path.read_bytes() for path in paths] == saved


@pytest.mark.parametrize("failed_write", ["manifest", "qc"])
def test_update_respects_work_lock_and_recovers_from_failed_write(setup, monkeypatch, failed_write):
    video, _, _, _ = setup
    work = WorkDir(run(video).work_dir)
    with work.lock(), pytest.raises(WorkDirLockError):
        pipeline.update_translations_pipeline(video, {0: "修改"})

    binding = work.read_manifest()["layers"]["l3_translate"]["binding_hash"]
    before = work.load_translated_units(expected_binding_hash=binding)
    qc = work.qc_path.read_bytes()
    if failed_write == "manifest":
        monkeypatch.setattr(WorkDir, "record_layer_state", Mock(side_effect=OSError("mock write failure")))
    else:
        def write(path, data):
            if path == work.qc_path:
                raise OSError("mock write failure")
            atomic_write_json(path, data)

        monkeypatch.setattr(pipeline, "atomic_write_json", write)
    with pytest.raises(OSError, match="mock write failure"):
        pipeline.update_translations_pipeline(video, {0: "修改"})
    assert work.load_translated_units(expected_binding_hash=binding) == before
    assert work.qc_path.read_bytes() == qc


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


def test_burn_reuses_cached_ass_and_forwards_options(setup, monkeypatch, tmp_path):
    video, _, _, _ = setup
    result = run(video, style="cc_box")
    work = WorkDir(result.work_dir)
    cached_ass = work.l4_dir / result.outputs["ass"].name
    encode = Mock(side_effect=lambda source, ass, output, **kw: output)
    monkeypatch.setattr(pipeline.media, "burn_subtitles", encode)
    output = tmp_path / "encoded.mp4"
    assert pipeline.burn_pipeline(video, out=output, crf=21, preset="fast", threads=2,
                                  audio_codec="copy") == output
    encode.assert_called_once_with(video, cached_ass, output, crf=21, preset="fast", threads=2,
                                    audio_codec="copy")


def test_run_burn_keeps_work_lock(setup, monkeypatch, tmp_path):
    video, _, _, _ = setup
    work = WorkDir(video.with_name(video.name + ".work"))

    def encode(source, ass, output, **kwargs):
        with pytest.raises(WorkDirLockError), work.lock():
            pytest.fail("work lock was released before burn")
        assert ass.is_file()
        return output

    monkeypatch.setattr(pipeline.media, "burn_subtitles", encode)
    result = run(video, out_dir=tmp_path / "export", burn=True)
    assert result.burned_video == tmp_path / "export/episode.subja.mp4"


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
