"""CLI argument, dispatch, and output checks with local mocks."""

import json
from unittest.mock import Mock

import httpx
import pytest

from subja import cli, pipeline
from subja.cache import WorkDir
from tests.test_pipeline import setup  # noqa: F401 - shared mocked pipeline fixture


def test_help_lists_public_commands(capsys):
    assert cli.main(["--help"]) == 0
    help_text = capsys.readouterr().out
    assert all(name in help_text for name in ("run", "render", "burn", "doctor", "clean"))


def test_run_and_render_through_cli(setup, tmp_path, capsys):
    _, srt, state, _ = setup
    assert cli.main(["-v", "run", "--from-srt", str(srt), "--model", "fictional-model",
                     "--srt-format", "zh"]) == 0
    captured = capsys.readouterr()
    assert "checked.zh.srt" in captured.out
    assert all(f"L{i}" in captured.err for i in range(1, 5))
    calls = list(state["calls"])
    out_dir = tmp_path / "rerender"
    assert cli.main(["render", str(srt), "--style", "cc_box", "--srt-format", "bilingual",
                     "--resolution", "3840x2160", "--out-dir", str(out_dir)]) == 0
    assert sorted(path.name for path in out_dir.iterdir()) == ["checked.ass", "checked.bilingual.srt"]
    assert "PlayResY: 2160" in (out_dir / "checked.ass").read_text()
    assert state["calls"] == calls


def test_burn_passes_encoder_options(tmp_path, monkeypatch, capsys):
    video = tmp_path / "raw.mp4"
    ass = tmp_path / "style.ass"
    out = tmp_path / "final.mp4"
    video.touch()
    ass.touch()
    burn = Mock(return_value=out)
    monkeypatch.setattr(pipeline.media, "burn_subtitles", burn)
    assert cli.main(["burn", str(video), "--ass", str(ass), "--out", str(out),
                     "--crf", "21", "--preset", "fast", "--threads", "2",
                     "--audio-codec", "copy"]) == 0
    burn.assert_called_once_with(video, ass, out, crf=21, preset="fast", threads=2, audio_codec="copy")
    assert out.name in capsys.readouterr().out


def test_burn_rejects_bottom_bar_packet_mismatch(tmp_path, monkeypatch, capsys):
    video = tmp_path / "raw.mp4"
    video.touch()
    ass = video.with_suffix(".ass")
    ass.write_text("Dialogue: 0,0:00:01.00,0:00:02.00,Bar,,0,0,0,,opaque\n", encoding="utf-8")
    count = Mock(return_value=0)
    encode = Mock()
    monkeypatch.setattr(pipeline.media, "count_ass_packets", count)
    monkeypatch.setattr(pipeline.media, "burn_subtitles", encode)
    assert cli.main(["burn", str(video)]) == 1
    assert "Bottom-bar ASS packet count differs" in capsys.readouterr().err
    count.assert_called_once_with(ass)
    encode.assert_not_called()


@pytest.fixture
def doctor(tmp_path, monkeypatch):
    monkeypatch.setenv("SUBJA_OPENAI_API_KEY", "fictional-doctor-secret")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("LLAMA_ARG_CACHE_RAM", raising=False)
    monkeypatch.setattr(pipeline, "resolve_executable", lambda name: tmp_path / name)
    monkeypatch.setattr(pipeline, "resolve_whisper_bin", lambda override: override or tmp_path / "whisper-cli")
    monkeypatch.setattr(pipeline, "resolve_whisper_model", lambda: tmp_path / "mock.ggml")
    monkeypatch.setattr(pipeline, "resolve_vad_model", Mock(side_effect=ValueError("VAD weights missing")))
    monkeypatch.setattr(pipeline.media, "check_subtitles_filter", Mock(return_value=True))
    monkeypatch.setattr(pipeline, "available_cjk_fonts", lambda: ["SimHei"])
    monkeypatch.setattr(pipeline, "detect_cjk_font", lambda **kwargs: ("SimHei", 0.82))
    monkeypatch.setenv("SUBJA_OLLAMA_URL", "http://mock.local")
    monkeypatch.setenv("SUBJA_OPENAI_BASE_URL", "http://mock.local/v1")

    def get(url, *, headers, timeout):
        assert timeout == 5
        if url.endswith("/api/tags"):
            assert headers is None
            return httpx.Response(200)
        assert url.endswith("/v1/models")
        assert headers == {"Authorization": "Bearer fictional-doctor-secret"}
        return httpx.Response(401)

    monkeypatch.setattr(pipeline.httpx, "get", get)


def test_doctor_rich_panel(doctor, capsys):
    assert cli.main(["doctor", "-v"]) == 0
    captured = capsys.readouterr()
    assert "subja doctor" in captured.out
    assert "SimHei" in captured.out
    assert "LLAMA_ARG_CACHE_RAM=0" in captured.out
    assert "fictional-doctor-secret" not in captured.out
    assert not captured.err


def test_doctor_json_is_machine_readable(doctor, capsys, monkeypatch):
    monkeypatch.setenv("LLAMA_ARG_CACHE_RAM", "0")
    assert cli.main(["--verbose", "doctor", "--json"]) == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert not captured.err
    assert "\x1b" not in captured.out
    assert "fictional-doctor-secret" not in captured.out
    assert report["ffmpeg"]["subtitles_filter"] is True
    assert report["vad_model"]["available"] is False
    assert report["ollama"]["reachable"] is True
    assert report["ollama"]["cache_ram_disabled"] is True
    assert report["openai"]["reachable"] is False
    assert report["openai"]["SUBJA_OPENAI_API_KEY"] is True
    assert report["openai"]["OPENAI_API_KEY"] is False
    assert report["cjk_font"] == {"name": "SimHei", "scale": 0.82, "available": ["SimHei"]}


def test_clean_preview_and_confirm(tmp_path, capsys):
    video = tmp_path / "clip.mp4"
    work = WorkDir(tmp_path / "clip.mp4.work")
    work.ensure_layout()
    assert cli.main(["clean", str(video), "--layer", "l3", "--dry-run"]) == 0
    assert work.l3_dir.is_dir()
    output = capsys.readouterr().out
    assert "Would remove" in output and "l3_translate" in output and "l4_render" in output
    assert cli.main(["clean", str(video)]) == 1
    assert "--yes" in capsys.readouterr().err
    assert cli.main(["clean", str(video), "--all", "--yes"]) == 0
    assert not work.root.exists()


@pytest.mark.parametrize("kind", ["ordinary", "empty", "corrupt"])
def test_clean_rejects_invalid_work_dir_without_creating_locks(tmp_path, capsys, kind):
    work = WorkDir(tmp_path / "project")
    work.root.mkdir()
    if kind == "ordinary":
        work.l4_dir.mkdir()
        (work.l4_dir / "notes.txt").touch()
    elif kind == "corrupt":
        work.manifest_path.write_text("{broken", encoding="utf-8")
    before = set(work.root.rglob("*"))
    assert cli.main(["clean", str(work.root), "--yes"]) == 1
    assert "valid subja work directory" in capsys.readouterr().err
    assert work.root.is_dir()
    assert set(work.root.rglob("*")) == before
    assert not work.lock_path.exists()
    assert not list(work.root.parent.glob("*.subja.lock"))


@pytest.mark.parametrize("flag", [["--api-key", "unprefixed-fictional-value"],
                                  ["--api-key=unprefixed-fictional-value"]])
def test_api_key_argument_rejected_without_echo(flag, capsys):
    assert cli.main(["run", "clip.mp4", *flag]) == 2
    error = capsys.readouterr().err
    assert "--api-key is unsupported" in error
    assert "unprefixed-fictional-value" not in error


def test_missing_model_prompts_for_ollama_list(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("SUBJA_MODEL", raising=False)
    srt = tmp_path / "clip.srt"
    srt.touch()
    assert cli.main(["run", str(srt)]) == 1
    error = capsys.readouterr().err
    assert "ollama list" in error and "--model" in error and "SUBJA_MODEL" in error


@pytest.mark.parametrize("command,option", [
    (["run", "video.mp4"], ["--batch-size", "51"]),
    (["run", "video.mp4"], ["--threads", "0"]),
    (["run", "video.mp4"], ["--mode", "invalid"]),
    (["render", "video.mp4"], ["--margin-v", "-1"]),
    (["render", "video.mp4"], ["--max-cue-chars", "0"]),
    (["render", "video.mp4"], ["--resolution", "100x1"]),
    (["burn", "video.mp4"], ["--crf", "52"]),
    (["clean", "video.mp4"], ["--layer", "l5"]),
    (["run"], []),
])
def test_invalid_arguments_fail_in_argparse(command, option, capsys):
    assert cli.main(command + option) == 2
    assert "usage:" in capsys.readouterr().err


def test_secret_patterns_are_redacted_in_business_errors(monkeypatch, capsys):
    monkeypatch.setenv("SUBJA_OPENAI_API_KEY", "mock-explicit-value")
    monkeypatch.setenv("OPENAI_API_KEY", "mock-fallback-value")
    error = RuntimeError("mock-explicit-value and mock-fallback-value; Bearer token-123; sk-fake-value")
    monkeypatch.setattr(pipeline, "render_pipeline", Mock(side_effect=error))
    assert cli.main(["render", "clip.mp4"]) == 1
    captured = capsys.readouterr()
    assert captured.err.count("[REDACTED]") == 4
    for secret in ("mock-explicit-value", "mock-fallback-value", "token-123", "sk-fake-value"):
        assert secret not in captured.err
    assert "Traceback" not in captured.err
    assert not captured.out


def test_argparse_errors_redact_values(capsys):
    assert cli.main(["run", "clip.mp4", "--mode", "sk-fixture"]) == 2
    error = capsys.readouterr().err
    assert "[REDACTED]" in error and "sk-fixture" not in error


def test_keyboard_interrupt_exit_code(monkeypatch, capsys):
    monkeypatch.setattr(pipeline, "render_pipeline", Mock(side_effect=KeyboardInterrupt))
    assert cli.main(["render", "clip.mp4"]) == 130
    assert "Interrupted" in capsys.readouterr().err
