"""Offline coverage of the workbench entry point and static file boundaries."""

import re
from html.parser import HTMLParser

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from subja.web import create_app

_PLACEHOLDER = "<!doctype html><html lang='en'><title>subja</title><h1>subja</h1></html>"


class _PageResources(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []
        self.styles = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        assert not any(re.fullmatch(r"on[a-z]+", name) for name in attributes)
        if tag == "script":
            self.scripts.append(attributes)
        if tag == "link":
            self.styles.append(attributes)
        if tag == "input":
            assert not any(
                re.search(r"api[_-]?key|token", value, re.I)
                for value in attributes.values() if value
            )


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(root=tmp_path)) as test_client:
        yield test_client


def _assert_static(response, mime):
    assert response.status_code == 200
    assert response.headers["content-type"] == mime
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert not re.search(r"https?://", response.text, re.I)


def test_default_index_loads_only_local_resources(client):
    response = client.get("/")
    _assert_static(response, "text/html; charset=utf-8")
    assert "<h1>subja</h1>" in response.text
    page = _PageResources()
    page.feed(response.text)
    page.close()
    assert page.scripts == [{"type": "module", "src": "/static/app.js"}]
    assert page.styles == [{"rel": "stylesheet", "href": "/static/styles.css"}]
    assert re.findall(r"<script\b[^>]*>(.*?)</script\s*>", response.text, re.I | re.S) == [""]


@pytest.mark.parametrize("asset,mime", [
    ("styles.css", "text/css; charset=utf-8"),
    ("app.js", "application/javascript; charset=utf-8"),
    ("preview.js", "application/javascript; charset=utf-8"),
])
def test_static_assets_have_explicit_mime_and_safe_dom_access(client, asset, mime):
    response = client.get(f"/static/{asset}")
    _assert_static(response, mime)
    assert not re.search(
        r"\b(?:innerHTML|outerHTML|insertAdjacentHTML|eval)\b|document\s*\.\s*write\b|new\s+Function\b",
        response.text,
    )
    assert not re.search(r"\bapi[_-]?key\b", response.text, re.I)


def test_doctor_assets_include_optional_status_and_default_model_directories(client):
    app = client.get("/static/app.js").text
    styles = client.get("/static/styles.css").text
    assert "可选 · 未启用" in app
    assert '.doctor-badge[data-tone="muted"]' in styles
    assert "~/.local/share/subja/models/" in app
    assert "~/Library/Application Support/subja/models/" in app
    assert r"%LOCALAPPDATA%\\subja\\models\\" in app


def test_static_assets_include_directory_cleanup_controls_and_preference(client):
    page = client.get("/").text
    for element_id in ("toggle-work-dirs", "open-dir-clean", "clean-workspace-quick", "clean-directory-quick", "clean-advanced"):
        assert f'id="{element_id}"' in page
    for label in ("显示缓存目录", "清理本目录缓存", "一键清理临时缓存", "清理当前目录全部缓存", "高级选项：按阶段分层清理"):
        assert label in page
    assert '<input id="toggle-work-dirs" type="checkbox">' in page
    assert '<details id="clean-advanced" class="accordion">' in page
    app = client.get("/static/app.js").text
    assert "/api/files/clean-caches" in app
    assert "subja_show_work_dirs" in app
    assert not re.search(r"\btoken\b", page + app + client.get("/static/styles.css").text, re.I)


@pytest.mark.parametrize("path", [
    "/static/../server.py",
    "/static/%2e%2e/security.py",
    "/static/..%2fserver.py",
    "/static/%252e%252e/preview.js",
    "/static/%2e%2e%5cpreview.js",
    "/static/%2fpreview.js",
    "/static/%5cpreview.js",
    "/static/C:%5cpreview.js",
    "/static/preview%00.js",
    "/static/missing.js",
    "/static/",
])
def test_invalid_static_paths_are_rejected(client, path):
    response = client.get(path)
    assert response.status_code in {403, 404}
    assert "FastAPI entry point" not in response.text


def test_custom_static_directory_confines_files_and_index(tmp_path):
    static = tmp_path / "assets"
    static.mkdir()
    (static / "directory.js").mkdir()
    (static / "archive.py").write_text("synthetic private source")
    (static / "source.js").symlink_to("archive.py")
    (static / "loop.js").symlink_to("loop.js")
    (static / "dangling.js").symlink_to("missing.js")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "outside.js").write_text("synthetic private asset")
    (static / "escape.js").symlink_to(outside / "outside.js")
    (static / "escape").symlink_to(outside, target_is_directory=True)
    (outside / "index.html").write_text("<h1>synthetic private index</h1>")
    (static / "index.html").symlink_to(outside / "index.html")
    (static / "icon.svg").write_text("<svg></svg>")
    (static / "alias.svg").symlink_to("icon.svg")
    with TestClient(create_app(root=tmp_path, static_dir=static)) as client:
        assert client.get("/").text == _PLACEHOLDER
        for path, status in {
            "archive.py": 404, "source.js": 404, "directory.js": 404, "dangling.js": 403,
            "loop.js": 403, "escape.js": 403, "escape/outside.js": 403, "index.html": 403,
        }.items():
            response = client.get(f"/static/{path}")
            assert response.status_code == status
            assert "synthetic private" not in response.text
        _assert_static(client.get("/static/icon.svg"), "image/svg+xml")
        _assert_static(client.get("/static/alias.svg"), "image/svg+xml")


@pytest.mark.parametrize("static_kind", ["missing", "file", "empty"])
def test_custom_static_directory_placeholder(tmp_path, static_kind):
    static = tmp_path / "assets"
    if static_kind == "empty":
        static.mkdir()
    elif static_kind == "file":
        static.touch()
    with TestClient(create_app(root=tmp_path, static_dir=static)) as client:
        response = client.get("/")
        assert response.status_code == 200
        assert response.text == _PLACEHOLDER
        assert client.get("/static/app.js").status_code == 404
        if static_kind == "empty":
            (static / "index.html").write_text("<h1>custom</h1>")
            response = client.get("/")
            _assert_static(response, "text/html; charset=utf-8")
            assert response.text == "<h1>custom</h1>"
