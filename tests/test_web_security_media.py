"""Exercise local request security, workspace confinement, and byte ranges."""

from unittest.mock import Mock

import httpx
import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from subja import pipeline
from subja.web import create_app
from subja.web.security import MediaRegistry, PathJail, PathSecurityError, redact_data


@pytest.mark.parametrize("host", [
    "evil.com", "testserver", "127.0.0.1.evil.com", "127.0.0.1:", "localhost:bad",
    "localhost:65536", "127.0.0.1:0", "localhost@127.0.0.1", "[::1]bad", "",
])
def test_rejects_invalid_hosts(tmp_path, host):
    app = create_app(root=tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        assert client.get("/api/health", headers={"Host": host}).status_code == 403


def test_host_allowlist_and_wildcard(tmp_path):
    app = create_app(root=tmp_path, host="subja.local")
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        for host in ("127.0.0.1", "LOCALHOST:8000", "::1", "[::1]:8765", "subja.local:8765"):
            assert client.get("/api/health", headers={"Host": host}).status_code == 200
        assert client.get("/api/health", headers=[("Host", "localhost"), ("Host", "evil.com")]).status_code == 403

    async def without_host(scope, receive, send):
        if scope["type"] == "http":
            scope = dict(scope, headers=[(key, value) for key, value in scope["headers"] if key != b"host"])
        await app(scope, receive, send)

    with TestClient(without_host, base_url="http://127.0.0.1:8765") as client:
        assert client.get("/api/health").status_code == 403

    app = create_app(root=tmp_path, host="0.0.0.0")
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        assert client.get("/api/health", headers={"Host": "0.0.0.0:8765"}).status_code == 403


@pytest.mark.parametrize("headers", [
    {"Origin": "http://evil.com"}, {"Origin": "https://127.0.0.1:8765"},
    {"Origin": "http://127.0.0.1@localhost"}, {"Origin": "http://localhost/"},
    {"Origin": "http://localhost?"}, {"Origin": "http://localhost#"},
    {"Origin": "http://localhost:"}, {"Origin": "http://::1"}, {"Origin": "null"},
    {"Origin": "http://127.0.0.1:8765", "Sec-Fetch-Site": "CrOsS-SiTe"},
])
def test_rejects_cross_site_writes(tmp_path, headers):
    app = create_app(root=tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            assert client.request(method, "/api/workspace/translations", headers=headers).status_code == 403
        assert client.get("/api/health", headers=headers).status_code == 200


def test_allows_local_origins(tmp_path):
    app = create_app(root=tmp_path, host="subja.local")
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        for origin in ("http://localhost", "http://[::1]:8765", "http://subja.local:8765"):
            response = client.post("/api/jobs/run", headers={"Origin": origin}, json={})
            assert response.status_code == 422


def test_jail_blocks_traversal_and_dangling_or_indirect_links(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "inside").mkdir()
    (root / "alias").symlink_to("inside", target_is_directory=True)
    (root / "link").symlink_to(outside, target_is_directory=True)
    (root / "dangling").symlink_to(outside / "does-not-exist")
    (root / "missing-inside").symlink_to("inside/does-not-exist")
    (outside / "return").symlink_to(root / "inside", target_is_directory=True)
    (root / "indirect").symlink_to("link/return", target_is_directory=True)
    jail = PathJail(root)
    assert jail.to_rel(jail.resolve_path("alias")) == "inside"
    assert jail.to_rel(jail.resolve_path(".", allow_root=True)) == "."
    assert jail.resolve_path("alias/new/subtitle.srt", must_exist=False) == root / "inside/new/subtitle.srt"
    with pytest.raises(PathSecurityError):
        jail.to_rel(outside)
    with pytest.raises(FileNotFoundError):
        jail.resolve_path("missing-inside")
    app = create_app(root=root)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        for path in ("\x00", "../outside", "inside/../../outside", "/outside", "\\outside",
                     "C:\\outside", "C:outside", "link", "link/new", "dangling", "dangling/new", "indirect"):
            with pytest.raises(PathSecurityError):
                jail.resolve_path(path, must_exist=False)
            response = client.get("/api/files", params={"path": path})
            assert response.status_code == 403
            assert str(tmp_path) not in response.text
        assert client.get("/api/files", params={"path": "missing-inside"}).status_code == 404
        assert client.get("/api/workspace", params={"path": "."}).status_code == 403


def test_validation_errors_never_echo_input(tmp_path):
    app = create_app(root=tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        for unknown in ("api_key", "openai_api_key", "token"):
            secret = "sk-secret-value-123" if unknown == "api_key" else "arbitrary-synthetic-credential"
            response = client.post("/api/jobs/run", json={"input_path": "v.mp4", unknown: {"value": secret}})
            assert response.status_code == 422
            assert response.json()["detail"][0]["type"] == "extra_forbidden"
            assert secret not in response.text
            assert client.get("/api/health", params={unknown: secret}).status_code == 422
        response = client.post("/api/jobs/run", json={"input_path": "v.mp4", "resolution": "sk-secret-value-123"})
        assert response.status_code == 422 and "sk-secret-value-123" not in response.text


def test_errors_and_diagnostics_redact_credentials_and_paths(tmp_path, monkeypatch):
    key = "synthetic-configured-secret"
    monkeypatch.setenv("SUBJA_OPENAI_API_KEY", key)
    raw = f"Failed in '{tmp_path / 'private folder' / 'work'}' with {key} Bearer synthetic-auth sk-secret-456"
    video = tmp_path / "v.mp4"
    video.touch()
    monkeypatch.setattr(pipeline, "run_doctor", Mock(return_value={"tool": {"error": raw, "path": str(video)}}))
    monkeypatch.setattr(pipeline, "preview_render_pipeline", Mock(side_effect=pipeline.PipelineError(raw)))
    monkeypatch.setattr(pipeline, "update_translations_pipeline", Mock(side_effect=RuntimeError(raw)))

    def fail(request):
        raise httpx.ConnectError(raw, request=request)

    app = create_app(root=tmp_path, ollama_transport=httpx.MockTransport(fail))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        responses = [
            (200, client.get("/api/doctor")),
            (200, client.get("/api/ollama/models")),
            (400, client.post("/api/workspace/preview", json={"target_path": video.name})),
            (500, client.patch("/api/workspace/translations", json={"target_path": video.name, "edits": {0: "修改"}})),
        ]
        for status, response in responses:
            assert response.status_code == status and "[REDACTED]" in response.text
            assert all(value not in response.text for value in (key, "synthetic-auth", "sk-secret-456", str(tmp_path)))
    assert redact_data({"sk-secret-456": (key, ["Bearer synthetic-auth"])}) == {
        "[REDACTED]": ("[REDACTED]", ["[REDACTED]"])
    }


def test_media_is_opaque_and_supports_single_ranges(tmp_path):
    content = bytes(range(256)) * 300
    video = tmp_path / "clip.MP4"
    video.write_bytes(content)
    empty = tmp_path / "empty.webm"
    empty.touch()
    not_video = tmp_path / "private.json"
    not_video.write_text("[]")
    directory = tmp_path / "folder.mp4"
    directory.mkdir()
    alias = tmp_path / "alias.mp4"
    alias.symlink_to(video)
    registry = MediaRegistry(PathJail(tmp_path))
    assert registry.register(video) == registry.register(alias)
    for invalid in (not_video, directory):
        with pytest.raises(ValueError):
            registry.register(invalid)

    app = create_app(root=tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        info = client.get("/api/workspace", params={"path": video.name}).json()
        url = info["media_url"]
        assert url == f"/api/media/{info['media_id']}" and video.name not in url
        response = client.get(url)
        assert response.status_code == 200 and response.content == content
        assert response.headers["content-type"] == "video/mp4"
        assert response.headers["accept-ranges"] == "bytes"
        assert int(response.headers["content-length"]) == len(content)
        cases = [("0-3", 0, 3), ("4-9", 4, 9), ("10-", 10, len(content) - 1),
                 ("-8", len(content) - 8, len(content) - 1), ("-999999", 0, len(content) - 1),
                 ("70000-999999", 70000, len(content) - 1)]
        for requested, start, end in cases:
            partial = client.get(url, headers={"Range": f"bytes={requested}"})
            assert partial.status_code == 206 and partial.content == content[start:end + 1]
            assert partial.headers["content-range"] == f"bytes {start}-{end}/{len(content)}"
            assert int(partial.headers["content-length"]) == end - start + 1
        for invalid in ("bytes=", "bytes=-", "bytes=0-3,4-9", "bytes=9-4", f"bytes={len(content)}-",
                        "bytes=-0", "bytes=a-3", "items=0-1"):
            response = client.get(url, headers={"Range": invalid})
            assert response.status_code == 416
            assert response.headers["content-range"] == f"bytes */{len(content)}"
        assert client.get(url, headers=[("Range", "bytes=0-1"), ("Range", "bytes=4-5")]).status_code == 416
        empty_url = client.get("/api/workspace", params={"path": empty.name}).json()["media_url"]
        assert client.get(empty_url).content == b""
        assert client.get(empty_url, headers={"Range": "bytes=-1"}).headers["content-range"] == "bytes */0"
        assert client.get("/api/media/missing", params={"path": video.name}).status_code == 404
        assert client.get(url, params={"path": not_video.name}).content == content
        video.unlink()
        assert client.get(url).status_code == 404
