"""Offline API coverage using real synthetic cache and subtitle artifacts."""

import errno
import os
import socket
from contextlib import ExitStack
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import httpx
import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from subja import __version__, cli, pipeline
from subja.cache import LAYER_ORDER, WorkDir, atomic_write_json, sha256_file
from subja.core.render import parse_srt
from subja.schema import TranslatedUnit, TranslatedUnitsDocument, read_json_file
from subja.web import create_app, run_web_server
from subja.web.jobs import JobManager
from subja.web.schemas import UpdateTranslationsRequest
from subja.web.server import resolve_bind_port


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"fictional media")
    work = WorkDir(tmp_path / "clip.mp4.work")
    units = (TranslatedUnit("u-000001", 0, 1000, 2700, "古い剣。", "这是旧剣。"),
             TranslatedUnit("u-000002", 1, 4000, 5900, "門を開けよう。", "开门。"))
    document = TranslatedUnitsDocument(units, "synthetic-source", "synthetic-binding")
    with work.lock():
        work.ensure_layout()
        manifest = work.read_manifest()
        manifest.update(input={"path": str(video), "srt_path": str(tmp_path / "checked.srt")}, status="complete")
        work.write_manifest(manifest)
        atomic_write_json(work.media_json_path, {"width": 1280, "height": 720, "duration_ms": 6000})
        atomic_write_json(work.translated_path, document.to_dict())
        atomic_write_json(work.qc_path, {"status": "PASS", "issues": []})
        atomic_write_json(work.usage_path, {"input_tokens": 11})
        work.record_layer_state("l3_translate", binding_hash=document.binding_hash, artifact_path=work.translated_path)
    monkeypatch.setattr(pipeline, "detect_cjk_font", lambda font: (font or "SimHei", 0.82))
    for module, function in ((pipeline.ollama, "translate"), (pipeline.openai_compat, "translate"),
                             (pipeline.whisper, "run_whisper_asr"), (pipeline.media, "probe_media")):
        monkeypatch.setattr(module, function, Mock(side_effect=AssertionError("Unexpected external call")))
    return video, work


def test_index_health_and_server_entry(tmp_path, monkeypatch):
    app = create_app(root=tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        assert "<h1>subja</h1>" in client.get("/").text
        assert client.get("/api/health").json() == {
            "status": "ok", "version": __version__, "root_name": tmp_path.name,
        }
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<h1>Synthetic index</h1>")
    app = create_app(root=tmp_path, static_dir=static)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        response = client.get("/")
        assert response.text == "<h1>Synthetic index</h1>"
        assert response.headers["content-type"].startswith("text/html")

    run = Mock()
    timer = Mock()
    resolve = Mock(side_effect=lambda host, port, **kw: port)
    monkeypatch.setattr("uvicorn.run", run)
    monkeypatch.setattr("subja.web.server.threading.Timer", timer)
    monkeypatch.setattr("subja.web.server.resolve_bind_port", resolve)
    run_web_server(root=tmp_path, host="::1", port=9123, open_browser=False, static_dir=static)
    resolve.assert_called_once_with("::1", 9123, auto_fallback=False)
    timer.assert_not_called()
    assert run.call_args.kwargs["host"] == "::1" and run.call_args.kwargs["port"] == 9123
    run_web_server(root=tmp_path, host="::1", port=9123)
    assert timer.call_args.kwargs["args"] == ("http://[::1]:9123/",)
    timer.return_value.start.assert_called_once()
    timer.return_value.cancel.assert_called_once()


@pytest.fixture
def occupied_web_port(monkeypatch):
    host, port = "127.0.0.1", 8765
    with ExitStack() as stack:
        try:
            listener = stack.enter_context(socket.socket())
            listener.bind((host, port))
            listener.listen()
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.EACCES, errno.EADDRINUSE):
                raise
            # Some sandboxes forbid TCP sockets, and a developer may already use the default.
            probe = MagicMock()
            probe.__enter__.return_value = probe

            def bind(address):
                if address == (host, port):
                    raise OSError(errno.EADDRINUSE, "Synthetic port in use")

            probe.bind.side_effect = bind
            monkeypatch.setattr("subja.web.server.socket", SimpleNamespace(
                getaddrinfo=socket.getaddrinfo, socket=Mock(return_value=probe),
                SOCK_STREAM=socket.SOCK_STREAM, SOL_SOCKET=socket.SOL_SOCKET, SO_REUSEADDR=socket.SO_REUSEADDR,
                AF_INET6=socket.AF_INET6,
            ))
        yield host, port


def test_bind_port_uses_next_free_port_and_reports_exhaustion(occupied_web_port):
    host, port = occupied_web_port
    assert resolve_bind_port(host, port, auto_fallback=True) == port + 1
    with pytest.raises(RuntimeError, match=r"8765.*already in use.*--port"):
        resolve_bind_port(host, port)
    with pytest.raises(RuntimeError, match=r"8765.*already in use"):
        resolve_bind_port(host, port, auto_fallback=True, max_attempts=1)


def test_bind_port_stops_after_twenty_ipv6_ports(monkeypatch):
    listener = MagicMock()
    listener.__enter__.return_value = listener
    listener.bind.side_effect = OSError(errno.EADDRINUSE, "Synthetic port in use")
    sockets = Mock(return_value=listener)
    monkeypatch.setattr("subja.web.server.socket.socket", sockets)

    with pytest.raises(RuntimeError, match=r"8765–8784.*already in use"):
        resolve_bind_port("::1", 8765, auto_fallback=True)
    assert sockets.call_args.args[0] == socket.AF_INET6
    assert [args[0] for args, _ in listener.bind.call_args_list] == [
        ("::1", port, 0, 0) for port in range(8765, 8785)
    ]


def test_web_uses_resolved_port_and_rejects_explicit_conflict(
    occupied_web_port, tmp_path, monkeypatch, capsys,
):
    host, port = occupied_web_port
    run = Mock()
    timer = Mock()
    monkeypatch.setattr("uvicorn.run", run)
    monkeypatch.setattr("subja.web.server.threading.Timer", timer)

    assert cli.main(["web", "--root", str(tmp_path), "--port", str(port)]) == 1
    assert f"Port {port} is already in use" in capsys.readouterr().err
    run.assert_not_called()
    timer.assert_not_called()

    assert cli.main(["web", "--root", str(tmp_path)]) == 0
    assert run.call_args.kwargs == {"host": host, "port": port + 1, "access_log": False}
    url = f"http://{host}:{port + 1}/"
    assert timer.call_args.kwargs["args"] == (url,)
    assert f"Port {port} is already in use. Using {url}" in capsys.readouterr().out


def test_doctor_passes_urls_and_confines_configured_credentials(tmp_path, monkeypatch):
    mock_doctor = Mock(return_value={"ffprobe": {"available": True, "path": str(tmp_path / "ffprobe")},
                                     "openai": {"error": "Bearer synthetic-token"}})
    monkeypatch.setattr(pipeline, "run_doctor", mock_doctor)
    monkeypatch.setenv("SUBJA_OPENAI_BASE_URL", "https://gateway.invalid/v1")
    monkeypatch.setenv("SUBJA_OPENAI_API_KEY", "synthetic-key")
    app = create_app(root=tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        urls = {"ollama_url": "http://model.invalid", "openai_base_url": "https://gateway.invalid/v1"}
        response = client.get("/api/doctor", params=urls)
        mock_doctor.assert_called_once_with(**urls)
        assert response.json() == {"ffprobe": {"available": True, "path": "[PATH]"},
                                   "openai": {"error": "[REDACTED]"}}
        assert client.get("/api/doctor", params={"openai_base_url": "https://other.invalid"}).status_code == 400
        mock_doctor.assert_called_once()


def test_ollama_models_offline(tmp_path, monkeypatch):
    def tags(request):
        assert request.method == "GET" and request.url.path == "/api/tags"
        if request.url.host == "unreachable.invalid":
            raise httpx.ConnectError("Synthetic connection failure", request=request)
        if request.url.host == "error.invalid":
            return httpx.Response(500)
        return httpx.Response(200, json={"models": [{"name": "synthetic:1"}, {"name": "qwen4:35b-a3b"}, "bad", {}]})

    monkeypatch.setenv("SUBJA_OLLAMA_URL", "http://models.invalid")
    monkeypatch.setenv("SUBJA_MODEL", "synthetic:1")
    app = create_app(root=tmp_path, ollama_transport=httpx.MockTransport(tags))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        assert client.get("/api/ollama/models").json() == {
            "models": ["synthetic:1", "qwen4:35b-a3b"], "configured_model": "synthetic:1",
            "recommended": "qwen4:35b-a3b", "error": None, "reachable": True,
        }
        monkeypatch.delenv("SUBJA_MODEL")
        assert client.get("/api/ollama/models").json()["configured_model"] is None
        for host in ("error.invalid", "unreachable.invalid"):
            response = client.get("/api/ollama/models", params={"ollama_url": f"http://{host}"})
            assert response.status_code == 200
            assert not response.json()["reachable"] and response.json()["models"] == [] and response.json()["error"]
        for url in ("ftp://models.invalid", "http://name:private@models.invalid", "http://models.invalid:abc"):
            assert client.get("/api/ollama/models", params={"ollama_url": url}).status_code == 400


def test_files_and_workspace_are_read_only(tmp_path, workspace):
    video, work = workspace
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "captions.srt").touch()
    (sub / "notes.json").touch()
    (sub / "notes.txt").touch()
    (sub / ".subja.lock").touch()
    (sub / ".clip.mp4.work.subja.lock").touch()
    (sub / "foreign.mp4").symlink_to(tmp_path.parent / "missing.mp4")
    for suffix in (".zh.srt", ".bilingual.srt", ".ass", ".subja.mp4"):
        (tmp_path / f"clip{suffix}").touch()
    uninitialized = sub / "other.mkv"
    uninitialized.touch()
    work.lock_path.unlink(missing_ok=True)
    work.root.with_name(f".{work.root.name}.subja.lock").unlink(missing_ok=True)
    before = set(tmp_path.rglob("*"))
    app = create_app(root=tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        response = client.get("/api/files")
        result = response.json()
        assert result["path"] == "." and str(tmp_path) not in response.text
        entries = {entry["name"]: entry for entry in result["entries"]}
        assert entries[video.name] == {"name": video.name, "path": video.name, "kind": "video",
                                       "work_dir": work.root.name, "has_work_dir": True, "disk_stage": "burned"}
        assert entries[work.root.name]["kind"] == "work_dir"
        assert entries["sub"]["kind"] == "directory"
        listing = client.get("/api/files", params={"path": "sub"}).json()
        assert {entry["path"] for entry in listing["entries"]} == {"sub/other.mkv", "sub/captions.srt", "sub/notes.json"}
        sub_entries = {entry["name"]: entry for entry in listing["entries"]}
        assert sub_entries["other.mkv"]["disk_stage"] == "none"
        assert sub_entries["captions.srt"]["disk_stage"] == "none"
        info = client.get("/api/workspace", params={"path": work.root.name})
        data = info.json()
        assert data["exists"] and data["manifest"]["input"] == {"path": video.name, "srt_path": "checked.srt"}
        assert list(data["layers"]) == list(LAYER_ORDER)
        assert data["layers"]["l3_translate"]["complete"]
        assert data["layers"]["l3_translate"]["metadata"]["artifact_path"] == f"{work.root.name}/l3_translate/translated.json"
        assert data["qc"]["status"] == "PASS" and data["usage"]["input_tokens"] == 11
        assert set(data["outputs"]) == {"clip.zh.srt", "clip.bilingual.srt", "clip.ass", "clip.subja.mp4"}
        assert str(tmp_path) not in info.text
        assert client.get(data["media_url"]).content == video.read_bytes()
        assert client.get("/api/workspace", params={"path": video.name}).json()["media_id"] == data["media_id"]
        uninitialized_info = client.get("/api/workspace", params={"path": "sub/other.mkv"}).json()
        assert not uninitialized_info["exists"] and uninitialized_info["manifest"] is None
        assert uninitialized_info["media_url"]
        assert client.get("/api/workspace", params={"path": "sub/captions.srt"}).json()["media_url"] is None
    assert set(tmp_path.rglob("*")) == before


def test_preview_and_edit_keep_timeline(tmp_path, workspace):
    _, work = workspace
    target = {"target_path": work.root.name}
    hashes = {path: sha256_file(path) for path in tmp_path.rglob("*") if path.is_file()}
    translation = work.load_translated_units()
    app = create_app(root=tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        response = client.post("/api/workspace/preview", json=target | {"resolution": " 1280 X 720 ", "style": "cc_box"})
        assert response.status_code == 200
        data = response.json()
        assert data["resolution"] == {"width": 1280, "height": 720} and data["font"]["scale"] == 0.82
        assert data["rows"][0]["zh_text"] == "这是旧剑。" and data["stats"]["cue_count"] == 2
        assert data["qc"]["status"] == "PASS"
        assert {path: sha256_file(path) for path in tmp_path.rglob("*") if path.is_file()} == hashes

        for edits in ({}, {"false": "错"}, {"-1": "错"}, {"0": " "}, {"0": "改", "00": "改"}):
            assert client.patch("/api/workspace/translations", json=target | {"edits": edits}).status_code == 422
        with pytest.raises(ValueError):
            UpdateTranslationsRequest(**target, edits={False: "错"})
        assert client.patch("/api/workspace/translations", json=target | {"edits": {99: "超界"}}).status_code == 400
        response = client.patch("/api/workspace/translations", json=target | {"edits": {0: "找到了旧剑。"}})
        assert response.status_code == 200
        assert response.json() == {"unit_count": 2, "updated_count": 1, "qc": read_json_file(work.qc_path)}
        assert sha256_file(work.qc_path) != hashes[work.qc_path]
        edited = work.load_translated_units()
        assert edited.units[0].text == "找到了旧剑。"
        assert [unit.to_dict() | {"text": ""} for unit in edited.units] == [
            unit.to_dict() | {"text": ""} for unit in translation.units
        ]
        assert edited.binding_hash == translation.binding_hash


def test_render_checks_destination_and_clean_confirms(tmp_path, workspace):
    video, work = workspace
    target = {"target_path": work.root.name}
    outside = tmp_path.parent / "outside.mp4"
    (tmp_path / "escape").symlink_to(tmp_path.parent, target_is_directory=True)
    app = create_app(root=tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        for out_dir in ("../outside", "escape/new"):
            assert client.post("/api/workspace/render", json=target | {"out_dir": out_dir}).status_code == 403
        manifest = work.read_manifest()
        manifest["input"]["path"] = str(outside)
        work.write_manifest(manifest)
        assert client.get("/api/workspace", params={"path": work.root.name}).json()["manifest"]["input"]["path"] == outside.name
        assert client.post("/api/workspace/render", json=target).status_code == 403
        manifest["input"]["path"] = str(video)
        work.write_manifest(manifest)

        out = tmp_path / "exports"
        out.mkdir()
        escaped_output = out / "clip.ass"
        escaped_output.symlink_to(tmp_path.parent / "missing.ass")
        assert client.post("/api/workspace/render", json=target | {"out_dir": out.name}).status_code == 403
        escaped_output.unlink()
        temp = out / f"clip.ass.tmp.{os.getpid()}"
        temp.symlink_to(tmp_path.parent / "missing.ass")
        assert client.post("/api/workspace/render", json=target | {"out_dir": out.name}).status_code == 403
        temp.unlink()
        response = client.post("/api/workspace/render", json=target | {"out_dir": out.name})
        assert response.status_code == 200
        assert response.json()["outputs"] == {"zh": "exports/clip.zh.srt", "bilingual": "exports/clip.bilingual.srt",
                                               "ass": "exports/clip.ass"}
        assert parse_srt((out / "clip.zh.srt").read_text())[0].text == "这是旧剑。"
        assert "PlayResX: 1280" in (out / "clip.ass").read_text()

        assert client.post("/api/workspace/clean", json=target).json() == {
            "dry_run": True, "paths": [f"{work.root.name}/l4_render"],
        }
        assert client.post("/api/workspace/clean", json=target | {"dry_run": False}).status_code == 400
        assert client.post("/api/workspace/clean", json=target | {"dry_run": False, "confirm": 1}).status_code == 422
        assert work.l4_dir.is_dir()
        response = client.post("/api/workspace/clean", json=target | {"dry_run": False, "confirm": True})
        assert response.json() == {"dry_run": False, "paths": [f"{work.root.name}/l4_render"]}
        assert not work.l4_dir.exists() and work.translated_path.is_file() and (out / "clip.ass").is_file()


def test_directory_cache_preview_and_cleanup_are_non_recursive(tmp_path):
    root = tmp_path / "workspace"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    original = b"synthetic original or export"
    for name in ("alpha.mp4", "alpha.zh.srt", "alpha.ass", "alpha.subja.mp4"):
        (root / name).write_bytes(original)

    alpha = WorkDir(root / "alpha.mp4.work")
    beta = WorkDir(root / "Beta.mp4.work")
    nested = WorkDir(root / "sub" / "nested.mp4.work")
    external = WorkDir(outside / "external.mp4.work")
    bad = WorkDir(root / "bad.mp4.work")
    unrelated = WorkDir(root / "unrelated.mp4.work")
    unsafe = WorkDir(root / "unsafe.mp4.work")
    for work in (alpha, beta, nested, external, bad, unrelated, unsafe):
        work.ensure_layout()
    alpha.audio_wav_path.write_bytes(b"audio")
    alpha.batch_path(0).write_bytes(b"batch data")
    alpha_temp = alpha.root / "manifest.json.tmp.123"
    alpha_temp.write_bytes(b"temp")
    (alpha.l4_dir / "file-link").symlink_to(root / "alpha.mp4")
    (alpha.l4_dir / "directory-link").symlink_to(outside, target_is_directory=True)
    (root / "nested-link.work").symlink_to(nested.root, target_is_directory=True)
    (root / "escaping-link.work").symlink_to(external.root, target_is_directory=True)
    (root / "missing-manifest.work").mkdir()
    linked_manifest = root / "linked-manifest.work"
    linked_manifest.mkdir()
    (linked_manifest / "manifest.json").symlink_to(beta.manifest_path)
    bad.manifest_path.write_text("invalid JSON")
    (unrelated.root / "keep.txt").write_bytes(original)
    unsafe.audio_wav_path.symlink_to(root / "escaping-link.work" / "l1_asr" / "audio.wav")
    data_files = (alpha.manifest_path, alpha.audio_wav_path, alpha.batch_path(0), alpha_temp)
    entries = [
        {"name": alpha.root.name, "path": alpha.root.name, "file_count": 4,
         "total_bytes": sum(path.stat().st_size for path in data_files)},
        {"name": beta.root.name, "path": beta.root.name, "file_count": 1,
         "total_bytes": beta.manifest_path.stat().st_size},
    ]

    route = "/api/files/clean-caches"
    with TestClient(create_app(root=root), base_url="http://127.0.0.1:8765") as client:
        preview = client.post(route, json={"dry_run": True})
        assert preview.status_code == 200
        assert preview.json() == {
            "path": ".", "dry_run": True, "work_dirs": entries, "total_count": 2, "total_files": 5,
            "total_bytes": sum(item["total_bytes"] for item in entries), "deleted": [], "skipped_locked": [],
        }
        sub_preview = client.post(route, json={"path": "sub", "dry_run": True}).json()
        assert sub_preview["path"] == "sub"
        assert [item["path"] for item in sub_preview["work_dirs"]] == ["sub/nested.mp4.work"]
        assert client.post(route, json={"dry_run": False, "confirm": False}).status_code == 400
        assert all(path.is_file() for path in (*data_files, beta.manifest_path))
        assert not list(root.rglob("*.subja.lock"))

        response = client.post(route, json={"dry_run": False, "confirm": True})
        assert response.status_code == 200
        assert response.json() == preview.json() | {"dry_run": False, "deleted": entries}
        assert not alpha.root.exists() and not beta.root.exists()
        assert all(work.root.is_dir() for work in (nested, external, bad, unrelated, unsafe))
        assert (root / "missing-manifest.work").is_dir()
        assert all((root / name).is_symlink() for name in ("nested-link.work", "escaping-link.work"))
        assert (linked_manifest / "manifest.json").is_symlink()
        for name in ("alpha.mp4", "alpha.zh.srt", "alpha.ass", "alpha.subja.mp4"):
            assert (root / name).read_bytes() == original
        files = client.get("/api/files").json()["entries"]
        assert next(item for item in files if item["name"] == "alpha.mp4")["has_work_dir"] is False
        assert client.post(route, json={"dry_run": True}).json()["total_count"] == 0


def test_directory_cleanup_skips_locked_cache_and_continues(tmp_path):
    locked = WorkDir(tmp_path / "first.mp4.work")
    unlocked = WorkDir(tmp_path / "second.mp4.work")
    for work in (locked, unlocked):
        work.ensure_layout()
    with locked.lock(), TestClient(create_app(root=tmp_path), base_url="http://127.0.0.1:8765") as client:
        response = client.post("/api/files/clean-caches", json={"confirm": True})
        assert response.status_code == 200
        assert str(tmp_path) not in response.text
        data = response.json()
        assert [item["name"] for item in data["work_dirs"]] == [locked.root.name, unlocked.root.name]
        assert data["deleted"] == data["work_dirs"][1:]
        assert (data["total_count"], data["total_files"], data["total_bytes"]) == (
            1, 1, data["deleted"][0]["total_bytes"],
        )
        assert len(data["skipped_locked"]) == 1
        skipped = data["skipped_locked"][0]
        assert skipped["name"] == skipped["path"] == locked.root.name
        assert "locked" in skipped["reason"] and str(tmp_path) not in skipped["reason"]
        assert locked.manifest_path.is_file() and not unlocked.root.exists()


def test_directory_clean_rejects_unsafe_paths_origins_and_fields(tmp_path):
    (tmp_path / "escape").symlink_to(tmp_path.parent, target_is_directory=True)
    (tmp_path / "clip.mp4").touch()
    route = "/api/files/clean-caches"
    with TestClient(create_app(root=tmp_path), base_url="http://127.0.0.1:8765") as client:
        for headers in ({"Origin": "http://evil.com"}, {"Sec-Fetch-Site": "cross-site"}):
            assert client.post(route, json={"confirm": True}, headers=headers).status_code == 403
        for path, status in (("../outside", 403), ("escape", 403), ("clip.mp4", 400)):
            response = client.post(route, json={"path": path, "dry_run": True})
            assert response.status_code == status
            assert str(tmp_path) not in response.text
        for field in ("api_key", "openai_api_key", "token"):
            response = client.post(route, json={"dry_run": True, field: "synthetic-private-value"})
            assert response.status_code == 422
            assert "synthetic-private-value" not in response.text
        assert client.post(route, json={"dry_run": "true"}).status_code == 422
        assert client.post(route, json={"confirm": 1}).status_code == 422


@pytest.mark.parametrize("route,body", [
    ("/api/jobs/run", {"input_path": "clip.mp4", "batch_size": True}),
    ("/api/jobs/run", {"input_path": " ", "threads": 2}),
    ("/api/jobs/run", {"input_path": "clip.mp4", "threads": "2"}),
    ("/api/jobs/run", {"input_path": "clip.mp4", "batch_size": 51}),
    ("/api/jobs/burn", {"video_path": "clip.mp4", "crf": True}),
    ("/api/jobs/burn", {"video_path": "clip.mp4", "audio_codec": " "}),
    ("/api/workspace/preview", {"target_path": "clip.mp4", "max_cue_chars": False}),
    ("/api/workspace/preview", {"target_path": "clip.mp4", "margin_v": 301}),
    ("/api/workspace/render", {"target_path": "clip.mp4", "resolution": "20x20"}),
    ("/api/workspace/clean", {"target_path": "clip.mp4", "layer": "l5"}),
])
def test_strict_requests(tmp_path, route, body):
    app = create_app(root=tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        assert client.post(route, json=body).status_code == 422


def _wait_for_job_status(client, job_id, statuses, *, attempts=80):
    import time

    for _ in range(attempts):
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] in statuses:
            return job
        time.sleep(0.02)
    raise AssertionError(f"Job {job_id} did not reach {statuses}")


def test_job_single_slot_conflict_and_terminal_overwrite(tmp_path, monkeypatch):
    for name in ("clip.mp4", "other.mp4", "clip.ass"):
        (tmp_path / name).touch()
    started = Event()
    release = Event()
    fail_next = {"flag": False}

    def run(input_path, *, from_srt, **kwargs):
        source = input_path or from_srt
        if source.name == "clip.mp4" and not fail_next["flag"]:
            started.set()
            assert release.wait(5)
        if fail_next["flag"]:
            raise RuntimeError("synthetic failure")
        return pipeline.PipelineResult(source.with_suffix(source.suffix + ".work"), {})

    def burn(video, **kwargs):
        return video.with_suffix(".subja.mp4")

    monkeypatch.setattr(pipeline, "run_pipeline", run)
    monkeypatch.setattr(pipeline, "burn_pipeline", burn)
    with TestClient(create_app(root=tmp_path), base_url="http://127.0.0.1:8765") as client:
        first_run = client.post("/api/jobs/run", json={"input_path": "clip.mp4"})
        assert first_run.status_code == 202
        first_id = first_run.json()["job_id"]
        assert started.wait(5)

        queued_other = client.post("/api/jobs/run", json={"input_path": "other.mp4"})
        assert queued_other.status_code == 202
        other_id = queued_other.json()["job_id"]

        try:
            for route, payload in (
                ("/api/jobs/run", {"input_path": "clip.mp4"}),
                ("/api/jobs/run", {"input_path": "./clip.mp4"}),
                ("/api/jobs/burn", {"video_path": "clip.mp4", "ass_path": "clip.ass"}),
                ("/api/jobs/run", {"input_path": "other.mp4"}),
                ("/api/jobs/burn", {"video_path": "other.mp4", "ass_path": "clip.ass"}),
            ):
                conflict = client.post(route, json=payload)
                assert conflict.status_code == 409
                assert conflict.json()["detail"]

            cancel_other = client.post(f"/api/jobs/{other_id}/cancel")
            assert cancel_other.status_code == 200
            assert cancel_other.json()["status"] == "cancelled"
        finally:
            release.set()

        assert _wait_for_job_status(client, first_id, {"completed"})["status"] == "completed"

        # Completed slot overwritten by burn
        burn_resp = client.post("/api/jobs/burn", json={"video_path": "clip.mp4", "ass_path": "clip.ass"})
        assert burn_resp.status_code == 202
        burn_id = burn_resp.json()["job_id"]
        assert burn_id != first_id
        assert _wait_for_job_status(client, burn_id, {"completed"})["kind"] == "burn"
        clip_jobs = [job for job in client.get("/api/jobs").json() if job["target"] == "clip.mp4"]
        assert [job["job_id"] for job in clip_jobs] == [burn_id]

        # Completed burn slot overwritten by failed run
        fail_next["flag"] = True
        failed_resp = client.post("/api/jobs/run", json={"input_path": "clip.mp4"})
        assert failed_resp.status_code == 202
        failed_id = failed_resp.json()["job_id"]
        assert _wait_for_job_status(client, failed_id, {"failed"})["status"] == "failed"
        clip_jobs = [job for job in client.get("/api/jobs").json() if job["target"] == "clip.mp4"]
        assert [job["job_id"] for job in clip_jobs] == [failed_id]

        # Failed slot overwritten by successful run
        fail_next["flag"] = False
        started.clear()
        rerun_resp = client.post("/api/jobs/run", json={"input_path": "clip.mp4"})
        assert rerun_resp.status_code == 202
        rerun_id = rerun_resp.json()["job_id"]
        assert _wait_for_job_status(client, rerun_id, {"completed"})["status"] == "completed"
        assert [job["job_id"] for job in client.get("/api/jobs").json() if job["target"] == "clip.mp4"] == [rerun_id]

        # Cancelled slot overwritten cleanly
        cancelled = client.post("/api/jobs/run", json={"input_path": "other.mp4"})
        assert cancelled.status_code == 202
        new_other_id = cancelled.json()["job_id"]
        assert _wait_for_job_status(client, new_other_id, {"completed"})["status"] == "completed"
        assert [job["job_id"] for job in client.get("/api/jobs").json() if job["target"] == "other.mp4"] == [new_other_id]


def test_delete_job_terminal_active_missing_and_cross_site(tmp_path, monkeypatch):
    for name in ("active.mp4", "queued.mp4", "done.mp4"):
        (tmp_path / name).touch()
    started = Event()
    release = Event()

    def run(input_path, **kwargs):
        if input_path.name == "active.mp4":
            started.set()
            assert release.wait(5)
        return pipeline.PipelineResult(input_path.with_suffix(".mp4.work"), {})

    monkeypatch.setattr(pipeline, "run_pipeline", run)
    with TestClient(create_app(root=tmp_path), base_url="http://127.0.0.1:8765") as client:
        assert client.delete("/api/jobs/missing").status_code == 404

        done_id = client.post("/api/jobs/run", json={"input_path": "done.mp4"}).json()["job_id"]
        assert _wait_for_job_status(client, done_id, {"completed"})["status"] == "completed"

        active_id = client.post("/api/jobs/run", json={"input_path": "active.mp4"}).json()["job_id"]
        assert started.wait(5)
        queued_id = client.post("/api/jobs/run", json={"input_path": "queued.mp4"}).json()["job_id"]

        try:
            assert client.delete(f"/api/jobs/{active_id}").status_code == 409
            assert client.delete(f"/api/jobs/{queued_id}").status_code == 409
            for headers in ({"Origin": "http://evil.com"}, {"Sec-Fetch-Site": "cross-site"}):
                assert client.delete(f"/api/jobs/{done_id}", headers=headers).status_code == 403

            assert client.post(f"/api/jobs/{queued_id}/cancel").status_code == 200
            deleted_q = client.delete(f"/api/jobs/{queued_id}")
            assert deleted_q.status_code == 200
            assert deleted_q.json() == {"deleted": True, "job_id": queued_id, "target": "queued.mp4"}
            assert client.get(f"/api/jobs/{queued_id}").status_code == 404

            deleted_d = client.delete(f"/api/jobs/{done_id}")
            assert deleted_d.status_code == 200
            assert deleted_d.json() == {"deleted": True, "job_id": done_id, "target": "done.mp4"}
        finally:
            release.set()

        _wait_for_job_status(client, active_id, {"completed"})
        assert [job["job_id"] for job in client.get("/api/jobs").json()] == [active_id]
        assert client.delete(f"/api/jobs/{active_id}").status_code == 200
        assert client.get("/api/jobs").json() == []


def test_files_reports_disk_stage_none_translated_and_burned(tmp_path):
    outside = tmp_path.parent / "outside_burned.subja.mp4"
    outside.write_bytes(b"outside")
    for name in ("plain.mp4", "plain.srt", "translated.mp4", "sub.srt", "burned.mp4", "burned.subja.mp4", "symlink.mp4"):
        (tmp_path / name).touch()
    (tmp_path / "symlink.subja.mp4").symlink_to(outside)

    for target_name in ("translated.mp4", "sub.srt"):
        work = WorkDir(tmp_path / f"{target_name}.work")
        with work.lock():
            work.ensure_layout()
            atomic_write_json(work.translated_path, {"units": []})
            work.record_layer_state("l3_translate", binding_hash="h", artifact_path=work.translated_path)
        work.lock_path.unlink(missing_ok=True)
        work.root.with_name(f".{work.root.name}.subja.lock").unlink(missing_ok=True)

    before = set(tmp_path.rglob("*"))
    with TestClient(create_app(root=tmp_path), base_url="http://127.0.0.1:8765") as client:
        entries = {entry["name"]: entry for entry in client.get("/api/files").json()["entries"]}
        assert entries["plain.mp4"]["disk_stage"] == "none"
        assert entries["plain.srt"]["disk_stage"] == "none"
        assert entries["translated.mp4"]["disk_stage"] == "translated"
        assert entries["translated.mp4"]["has_work_dir"] is True
        assert entries["sub.srt"]["disk_stage"] == "translated"
        assert entries["burned.mp4"]["disk_stage"] == "burned"
        assert entries["symlink.mp4"]["disk_stage"] == "none"
    assert set(tmp_path.rglob("*")) == before


def test_clean_cache_clears_terminal_jobs_without_touching_active_jobs(tmp_path, monkeypatch):
    for name in ("alpha.mp4", "beta.mp4", "running.mp4"):
        (tmp_path / name).touch()
        work = WorkDir(tmp_path / f"{name}.work")
        work.ensure_layout()
        manifest = work.read_manifest()
        manifest["input"] = {"path": str(tmp_path / name)}
        work.write_manifest(manifest)

    started = Event()
    release = Event()

    def run(input_path, **kwargs):
        if input_path.name == "running.mp4":
            started.set()
            assert release.wait(5)
        return pipeline.PipelineResult(input_path.with_suffix(".mp4.work"), {})

    monkeypatch.setattr(pipeline, "run_pipeline", run)
    manager = JobManager()
    with TestClient(create_app(root=tmp_path, job_manager=manager), base_url="http://127.0.0.1:8765") as client:
        alpha_id = client.post("/api/jobs/run", json={"input_path": "alpha.mp4"}).json()["job_id"]
        beta_id = client.post("/api/jobs/run", json={"input_path": "beta.mp4"}).json()["job_id"]
        _wait_for_job_status(client, alpha_id, {"completed"})
        _wait_for_job_status(client, beta_id, {"completed"})

        running_id = client.post("/api/jobs/run", json={"input_path": "running.mp4"}).json()["job_id"]
        assert started.wait(5)
        try:
            assert manager.clear_terminal_targets(["running.mp4"]) == []
            assert client.post("/api/workspace/clean", json={"target_path": "alpha.mp4", "all": True, "dry_run": True}).status_code == 200
            assert {job["job_id"] for job in client.get("/api/jobs").json()} == {alpha_id, beta_id, running_id}

            clean_one = client.post("/api/workspace/clean", json={"target_path": "alpha.mp4", "all": True, "dry_run": False, "confirm": True})
            assert clean_one.status_code == 200
            assert {job["job_id"] for job in client.get("/api/jobs").json()} == {beta_id, running_id}

            clean_dir = client.post("/api/files/clean-caches", json={"dry_run": False, "confirm": True})
            assert clean_dir.status_code == 200
            assert {job["job_id"] for job in client.get("/api/jobs").json()} == {running_id}
        finally:
            release.set()
        _wait_for_job_status(client, running_id, {"completed"})
