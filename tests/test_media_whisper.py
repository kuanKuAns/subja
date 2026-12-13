import json
import os
import subprocess
import sys
from pathlib import Path
from threading import Event, Timer
from time import monotonic
from unittest.mock import Mock, call

import pytest

from subja.adapters import media, whisper
from subja.cache import WorkDir
from subja.schema import SchemaError, read_json_file
from tests.helpers import payload, segment


def _probe_data(duration="1.250", *, video=True):
    streams = [{"index": 1, "codec_type": "audio", "codec_name": "aac",
                "sample_rate": "48000", "channels": 2, "tags": {"language": "jpn"}}]
    if video:
        streams.insert(0, {"index": 0, "codec_type": "video", "width": 1920, "height": 1080})
    return json.dumps({"format": {"duration": duration}, "streams": streams})


def _process(args, *, stdout="", stderr="", status=0):
    return subprocess.CompletedProcess(args, status, stdout, stderr)


def test_probe_media(tmp_path, monkeypatch):
    source = tmp_path / "動画 : フィクション.mkv"

    def run(args, **kwargs):
        assert args[-1] == str(source)
        assert args[:3] == ["custom-probe", "-v", "error"]
        return _process(args, stdout=_probe_data())

    monkeypatch.setattr(media.subprocess, "run", run)
    info = media.probe_media(source, ffprobe="custom-probe")
    assert (info.duration_ms, info.width, info.height) == (1250, 1920, 1080)
    assert info.audio_tracks == (media.AudioTrack(1, "aac", 2, 48000, "jpn"),)


def test_audio_only_probe(tmp_path, monkeypatch):
    data = json.loads(_probe_data(video=False))
    data["streams"].append({"codec_type": "video", "disposition": {"attached_pic": 1}})
    monkeypatch.setattr(media.subprocess, "run", lambda args, **kw: _process(args, stdout=json.dumps(data)))
    info = media.probe_media(tmp_path / "song.m4a")
    assert (info.width, info.height) == (0, 0) and info.audio_tracks


@pytest.mark.parametrize("duration", ["NaN", "Infinity", "0", "-1"])
def test_bad_probe_duration(tmp_path, monkeypatch, duration):
    monkeypatch.setattr(media.subprocess, "run", lambda a, **kw: _process(a, stdout=_probe_data(duration)))
    with pytest.raises(media.MediaError, match="invalid duration"):
        media.probe_media(tmp_path / "bad.mp4")


@pytest.mark.parametrize("text,expected", [(" ... subtitles V->V", True), (" ... asubtitles V->V", False)])
def test_filter_detection(monkeypatch, text, expected):
    monkeypatch.setattr(media.subprocess, "run", lambda a, **kw: _process(a, stdout=text))
    assert media.check_subtitles_filter() is expected


@pytest.mark.parametrize("status", [0, 1])
def test_extract_atomic_wav(tmp_path, monkeypatch, status):
    target = tmp_path / "audio.wav"
    target.write_bytes(b"previous")

    def run(args, **kwargs):
        assert args[args.index("-map") + 1] == "0:a:0"
        assert args[args.index("-ac"):] == [
            "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", "-f", "wav", args[-1],
        ]
        assert kwargs["timeout"] == 300
        path = Path(args[-1])
        assert path.suffix == ".tmp"
        path.write_bytes(b"wave")
        assert target.read_bytes() == b"previous"
        return _process(args, status=status)

    monkeypatch.setattr(media.subprocess, "run", run)
    if status:
        with pytest.raises(media.MediaError):
            media.extract_audio_wav(tmp_path / "input.mp4", target)
    else:
        assert media.extract_audio_wav(tmp_path / "input.mp4", target) == target
    assert target.read_bytes() == (b"previous" if status else b"wave")
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize("case", ["success", "nonempty", "duration", "decode", "filter"])
def test_burn_validates_before_replace(tmp_path, monkeypatch, case):
    source = tmp_path / "input.mp4"
    subtitles = tmp_path / ("a'[]:b, 素材.ass" if os.name != "nt" else "a'[]b, 素材.ass")
    subtitles.write_text("[Script Info]", encoding="utf-8")
    target = tmp_path / "final.mp4"
    target.write_bytes(b"previous")
    calls = []

    def run(args, **kwargs):
        assert target.read_bytes() == b"previous"
        if "-filters" in args:
            calls.append("filter")
            return _process(args, stdout=" ... subtitles V->V" if case != "filter" else "")
        if args[0] == "ffprobe":
            calls.append("probe")
            duration = "1.550" if args[-1].endswith(".part.mp4") and case == "duration" else "1.250"
            return _process(args, stdout=_probe_data(duration))
        if "-xerror" in args:
            calls.append("decode")
            assert args[-3:] == ["-f", "null", "-"]
            return _process(args, stderr="decode failed", status=int(case == "decode"))
        calls.append("encode")
        assert args[args.index("-c:v"):-1] == [
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-threads", "0",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart",
        ]
        assert args[args.index("-vf") + 1] == "subtitles=subtitles"
        assert kwargs["cwd"].name.startswith(".subja-burn-")
        assert (kwargs["cwd"] / "subtitles").read_bytes() == subtitles.read_bytes()
        assert args[-1].endswith(".part.mp4")
        Path(args[-1]).write_bytes(b"" if case == "nonempty" else b"new video")
        return _process(args)

    monkeypatch.setattr(media.subprocess, "run", run)
    if case == "success":
        assert media.burn_subtitles(source, subtitles, target) == target
        assert calls == ["filter", "probe", "encode", "probe", "decode"]
    else:
        messages = {"nonempty": "empty", "duration": "0.3 seconds", "decode": "decode failed", "filter": "libass"}
        with pytest.raises(media.MediaError, match=messages[case]):
            media.burn_subtitles(source, subtitles, target)
        assert ("decode" in calls) == (case == "decode")
    assert target.read_bytes() == (b"new video" if case == "success" else b"previous")
    assert set(tmp_path.iterdir()) == {subtitles, target}


@pytest.fixture
def whisper_options(tmp_path, monkeypatch):
    for resolver, filename in (
        ("resolve_whisper_bin", "whisper-cli"), ("resolve_whisper_model", "weights.bin"),
        ("resolve_vad_model", "vad.bin"),
    ):
        monkeypatch.setattr(whisper, resolver, lambda override, name=filename: tmp_path / name)
    return WorkDir(tmp_path / "video.work")


@pytest.mark.parametrize("operation", ["extract", "whisper", "burn"])
@pytest.mark.parametrize("pre_cancelled", [False, True])
def test_media_and_whisper_cancel_and_remove_staging(tmp_path, monkeypatch, whisper_options,
                                                     operation, pre_cancelled):
    cancel = Event()
    if pre_cancelled:
        cancel.set()
    source = tmp_path / "clip.mp4"
    subtitles = tmp_path / "clip.ass"
    subtitles.write_text("[Script Info]")
    output = tmp_path / "existing-output"
    output.write_bytes(b"previous")
    real_popen = subprocess.Popen
    children = []
    timers = []

    def popen(args, **kwargs):
        assert not pre_cancelled
        if "-filters" in args:
            command = "print(' ... subtitles V->V')"
        elif args[0] == "ffprobe":
            command = f"print({_probe_data()!r})"
        else:
            artifact = Path(args[-1])
            if operation == "whisper":
                artifact = Path(args[args.index("-of") + 1]).with_suffix(".json")
            artifact.write_bytes(b"partial output")
            command = "import time; time.sleep(30)"
        child = real_popen([sys.executable, "-c", command], **kwargs)
        children.append(child)
        if command.endswith("time.sleep(30)"):
            timer = Timer(0.15, cancel.set)
            timer.start()
            timers.append(timer)
        return child

    monkeypatch.setattr(subprocess, "Popen", popen)
    started = monotonic()
    try:
        if operation == "extract":
            with pytest.raises(media.MediaCancelledError):
                media.extract_audio_wav(source, output, cancel_event=cancel)
        elif operation == "whisper":
            with pytest.raises(whisper.WhisperCancelledError):
                whisper.run_whisper_asr(source, whisper_options, cancel_event=cancel)
        else:
            with pytest.raises(media.MediaCancelledError):
                media.burn_subtitles(source, subtitles, output, cancel_event=cancel)
        assert monotonic() - started < 3
        assert bool(children) == (not pre_cancelled)
        assert all(child.returncode is not None for child in children)
        assert pre_cancelled or children[-1].returncode != 0
        assert output.read_bytes() == b"previous"
        assert set(tmp_path.iterdir()) <= {subtitles, output, whisper_options.root}
        assert not whisper_options.whisper_log_path.exists()
        assert not whisper_options.whisper_native_json_path.exists()
        if whisper_options.l1_dir.exists():
            assert not list(whisper_options.l1_dir.iterdir())
    finally:
        for timer in timers:
            timer.cancel()
            timer.join()
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()


def test_cancellable_runner_kills_a_child_that_ignores_terminate(monkeypatch):
    cancel = Mock(spec=Event)
    cancel.is_set.return_value = False
    cancel.wait.return_value = True
    args = ["synthetic-child"]
    child = Mock()
    child.poll.return_value = None
    child.wait.side_effect = [subprocess.TimeoutExpired(args, 2), -9]
    monkeypatch.setattr(subprocess, "Popen", Mock(return_value=child))

    with pytest.raises(media.MediaCancelledError):
        media._run_cancellable(args, 300, cancel, media.MediaCancelledError("Cancelled"))
    child.terminate.assert_called_once_with()
    child.kill.assert_called_once_with()
    assert child.wait.call_args_list == [call(timeout=2), call()]


def test_cancellable_runner_collects_output_on_error_and_timeout():
    cancel = Event()
    command = [sys.executable, "-c",
               "import sys; print('a' * 200_000); print('synthetic error', file=sys.stderr); sys.exit(7)"]
    result = media._run_cancellable(command, 5, cancel, media.MediaCancelledError())
    assert (len(result.stdout), result.stderr, result.returncode) == (200_001, "synthetic error\n", 7)
    merged = media._run_cancellable(command, 5, cancel, media.MediaCancelledError(), merge_output=True)
    assert ("synthetic error\n" in merged.stdout, merged.stderr, merged.returncode) == (True, None, 7)
    command = [sys.executable, "-c", "import time; time.sleep(30)"]
    with pytest.raises(subprocess.TimeoutExpired) as exc:
        media._run_cancellable(command, 0, cancel, media.MediaCancelledError())
    assert exc.value.timeout == 0


@pytest.mark.parametrize(("argument", "label", "resolver"), [
    ("whisper_bin", "whisper-cli", "resolve_whisper_bin"),
    ("whisper_model", "Whisper model", "resolve_whisper_model"),
    ("vad_model", "VAD model", "resolve_vad_model"),
    ("audio", "audio", None),
    ("work_dir", "work directory", None),
])
@pytest.mark.parametrize(("secret", "variable"), [
    ("synthetic-path-credential", "SUBJA_OPENAI_API_KEY"),
    ("sk-synthetic-path", None),
])
def test_whisper_rejects_credential_paths(
    tmp_path, monkeypatch, whisper_options, argument, label, resolver, secret, variable,
):
    if variable is not None:
        monkeypatch.setenv(variable, secret)
    run = Mock()
    monkeypatch.setattr(whisper.subprocess, "run", run)
    kwargs = {"audio": tmp_path / "audio.wav", "work_dir": whisper_options}
    kwargs[argument] = tmp_path / secret
    if resolver is not None:
        monkeypatch.setattr(whisper, resolver, lambda override: override)

    with pytest.raises(whisper.WhisperError, match=f"{label} path contains a credential pattern") as error:
        whisper.run_whisper_asr(**kwargs)
    assert secret not in str(error.value)
    run.assert_not_called()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("label", ["absolute audio", "L1 directory", "output prefix"])
def test_whisper_checks_derived_paths_before_creating_staging(tmp_path, monkeypatch, whisper_options, label):
    cwd = tmp_path / "synthetic-cwd-credential"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    secret = "native" if label == "output prefix" else cwd.name
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    run = Mock()
    monkeypatch.setattr(whisper.subprocess, "run", run)
    audio = "audio.wav" if label == "absolute audio" else tmp_path / "audio.wav"
    work = "video.work" if label == "L1 directory" else whisper_options

    with pytest.raises(whisper.WhisperError, match=f"{label} path contains a credential pattern") as error:
        whisper.run_whisper_asr(audio, work)
    assert secret not in str(error.value)
    run.assert_not_called()
    assert list(cwd.iterdir()) == []
    assert set(tmp_path.iterdir()) == {cwd}


@pytest.mark.parametrize(("language", "length", "sow"), [("ja", "0", False), ("en", "60", True)])
def test_whisper_arguments_log_and_vad(tmp_path, monkeypatch, whisper_options, language, length, sow):
    work = whisper_options
    monkeypatch.setenv("SUBJA_OPENAI_API_KEY", "synthetic-credential")
    log = "vad_segment_info: orig_start: 2.000, orig_end: 3.000, vad_start: 0.000, vad_end: 1.000"

    def run(args, **kwargs):
        for flag, value in (("-ml", length), ("-t", "8"), ("-l", language), ("--prompt", "星舟 名称")):
            assert args[args.index(flag) + 1] == value
        assert ("-sow" in args) == sow
        assert "-ojf" in args and "--vad" in args and "-dtw" not in args
        assert args[args.index("-vm") + 1] == str(tmp_path / "vad.bin")
        assert kwargs["timeout"] == 900
        path = Path(args[args.index("-of") + 1]).with_suffix(".json")
        data = payload(segment([("星舟", 10, 500)], seg_from=2000, seg_to=3000))
        data["diagnostic"] = "synthetic-credential"
        path.write_text(json.dumps(data), encoding="utf-8")
        return _process(args, stdout=log + "\nBearer synthetic-credential")

    monkeypatch.setattr(whisper.subprocess, "run", run)
    doc = whisper.run_whisper_asr(
        tmp_path / "audio.wav", work, language=language, threads=8,
        prompt=" 星舟\t名称 https://example.invalid ", duration_ms=3200,
    )
    assert doc.duration_ms == 3200
    assert doc.timing_quality.mode == "token_vad_restored"
    assert doc.segments[0].tokens[0].start_ms == 2010
    assert work.whisper_log_path.read_text().startswith(log)
    for path in (work.whisper_log_path, work.whisper_native_json_path):
        assert "synthetic-credential" not in path.read_text(encoding="utf-8")


def test_whisper_recovers_raw_utf8_split_across_tokens(tmp_path, monkeypatch, whisper_options):
    work = whisper_options

    def run(args, *, encoding, errors, **kwargs):
        path = Path(args[args.index("-of") + 1]).with_suffix(".json")
        data = payload(segment([("星LEFT", 10, 200), ("RIGHT出発", 200, 500)], text="星舟出発"))
        boat = "舟".encode("utf-8")
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        path.write_bytes(raw.replace(b"LEFT", boat[:1]).replace(b"RIGHT", boat[1:]))
        with pytest.raises(SchemaError, match="Invalid UTF-8 in JSON payload"):
            read_json_file(path)
        return _process(args, stdout=b"whisper diagnostic: \xff\n".decode(encoding, errors))

    monkeypatch.setattr(whisper.subprocess, "run", run)
    doc = whisper.run_whisper_asr(tmp_path / "audio.wav", work)

    assert [(span.text, span.start_ms, span.end_ms) for span in doc.spans] == [("星舟出発", 10, 500)]
    native = read_json_file(work.whisper_native_json_path)
    assert native["transcription"][0]["text"] == "星舟出発"
    assert [token["text"] for token in native["transcription"][0]["tokens"]] == ["星�", "��出発"]
    assert work.whisper_log_path.read_text(encoding="utf-8") == "whisper diagnostic: �\n"


@pytest.mark.parametrize(("fields", "message"), [
    (b'"text": "x"', "Duplicate JSON key"),
    (b'"value": NaN', "Non-finite JSON constant"),
    (b'"value": Infinity', "Non-finite JSON constant"),
    (b'"value": -Infinity', "Non-finite JSON constant"),
])
def test_json_replacement_preserves_strict_validation(tmp_path, fields, message):
    path = tmp_path / "native.json"
    path.write_bytes(b'{"text": "\xff", ' + fields + b"}")

    with pytest.raises(SchemaError, match=message):
        read_json_file(path, utf8_errors="replace")


def test_json_replacement_uses_raw_byte_limit(tmp_path):
    path = tmp_path / "native.json"
    raw = b'{"text": "\xff"}'
    path.write_bytes(raw)

    assert read_json_file(path, max_bytes=len(raw), utf8_errors="replace") == {"text": "�"}
    with pytest.raises(SchemaError, match="exceeds max size"):
        read_json_file(path, max_bytes=len(raw) - 1, utf8_errors="replace")


def test_whisper_timeout_redacts_and_keeps_log(tmp_path, monkeypatch, whisper_options):
    work = whisper_options
    monkeypatch.setenv("OPENAI_API_KEY", "timeout-private-value")

    def run(args, **kwargs):
        raise subprocess.TimeoutExpired(args, 900, output=b"Bearer timeout-private-value")

    monkeypatch.setattr(whisper.subprocess, "run", run)
    with pytest.raises(whisper.WhisperError, match="timed out") as error:
        whisper.run_whisper_asr(tmp_path / "audio.wav", work)
    assert "timeout-private-value" not in str(error.value)
    assert work.whisper_log_path.read_text() == "[REDACTED]"
    assert not work.whisper_native_json_path.exists()


def test_whisper_missing_transcription(tmp_path, monkeypatch, whisper_options):
    def run(args, **kwargs):
        Path(args[args.index("-of") + 1]).with_suffix(".json").write_text("{}")
        return _process(args)

    monkeypatch.setattr(whisper.subprocess, "run", run)
    with pytest.raises(whisper.WhisperError, match="transcription"):
        whisper.run_whisper_asr(tmp_path / "audio.wav", whisper_options)


def test_import_srt_time_and_multiline(tmp_path):
    path = tmp_path / "manual.srt"
    path.write_bytes("\ufeff4\r\n00:00:00,100 --> 00:00:01,250\r\n星舟\r\n出発\r\n".encode())
    doc = whisper.import_from_srt(path, language="ja")
    assert doc.source_kind == "srt_import" and doc.duration_ms == 1250
    assert doc.timing_quality.mode == "imported_srt" and not doc.timing_quality.has_tokens
    assert doc.segments[0].tokens == ()
    span = doc.spans[0]
    assert (span.index, span.start_ms, span.end_ms, span.source_kind, span.text) == (
        0, 100, 1250, "srt_cue", "星舟\n出発",
    )


@pytest.mark.parametrize("text,match", [
    ("1\ninvalid\n星舟", "Malformed"),
    ("1\n00:00:00,000 --> 00:00:02,000\n星舟\n\n2\n00:00:01,000 --> 00:00:03,000\n夜空", "overlapping"),
])
def test_import_invalid_srt(tmp_path, text, match):
    srt = tmp_path / "invalid.srt"
    srt.write_text(text, encoding="utf-8")
    with pytest.raises(whisper.WhisperError, match=match):
        whisper.import_from_srt(srt)
