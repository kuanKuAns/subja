"""Request origin checks, workspace confinement, and media authorization."""

from __future__ import annotations

import re
import secrets
from collections import deque
from ipaddress import IPv6Address
from pathlib import Path, PureWindowsPath
from threading import RLock
from typing import Any
from urllib.parse import parse_qsl

from starlette.responses import JSONResponse

from subja.config import redact_secrets

VIDEO_SUFFIXES = frozenset({".mp4", ".mkv", ".mov", ".webm", ".m4v", ".avi"})
_WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_HOST = re.compile(r"(\[[0-9a-f:.]+\]|[a-z0-9.-]+)(?::([0-9]+))?", re.ASCII | re.I)


def redact_text(text: str) -> str:
    return redact_secrets(text)


def redact_data(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {redact_data(key): redact_data(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(redact_data(item) for item in value)
    return value


def _host_name(authority: str, *, bare_ipv6: bool = True) -> str | None:
    match = _HOST.fullmatch(authority)
    if match:
        host, port = match.groups()
        if port is not None:
            digits = port.lstrip("0")
            if not digits or len(digits) > 5 or int(digits) > 65535:
                return None
        if not host.startswith("["):
            return host.lower()
        authority = host[1:-1]
    elif not bare_ipv6 or ":" not in authority or not re.fullmatch(r"[0-9a-f:.]+", authority, re.I):
        return None
    try:
        return IPv6Address(authority).compressed
    except ValueError:
        return None


class LocalRequestMiddleware:
    """Gate API calls before routing without buffering streamed responses."""

    def __init__(self, app, *, host: str, unexpected_error):
        self.app = app
        self.unexpected_error = unexpected_error
        self.allowed = {"127.0.0.1", "localhost", "::1"}
        explicit = _host_name(host)
        if explicit and explicit not in {"0.0.0.0", "::"}:
            self.allowed.add(explicit)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith("/api/"):
            def values(name: bytes) -> list[str]:
                return [value.decode("latin-1") for key, value in scope["headers"] if key == name]

            hosts = values(b"host")
            error = None
            if len(hosts) != 1 or _host_name(hosts[0]) not in self.allowed:
                error = "Invalid Host header."
            elif scope["method"] in _WRITE_METHODS:
                origins = values(b"origin")
                if any(value.strip().lower() == "cross-site" for value in values(b"sec-fetch-site")):
                    error = "Cross-site API writes are forbidden."
                elif origins:
                    origin = re.fullmatch(r"http://([^/?#]+)", origins[0], re.I)
                    if (len(origins) != 1 or origin is None
                            or _host_name(origin[1], bare_ipv6=False) not in self.allowed):
                        error = "Invalid Origin header."
            if error is not None:
                await JSONResponse({"detail": redact_text(error)}, status_code=403)(scope, receive, send)
                return
            query = parse_qsl(scope["query_string"].decode("latin-1"), keep_blank_values=True)
            if any(key.lower().replace("-", "_") in {"api_key", "openai_api_key", "token"}
                   for key, _ in query):
                await JSONResponse({"detail": redact_text("Credential parameters are forbidden.")},
                                   status_code=422)(scope, receive, send)
                return

        started = False

        async def track_response(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, track_response)
        except Exception as exc:
            if scope["type"] != "http":
                raise
            response = self.unexpected_error(exc)
            if started:
                raise RuntimeError(response.body.decode("utf-8")) from None
            await response(scope, receive, send)


class PathSecurityError(PermissionError):
    """The path is outside the allowed workspace or unsafe to resolve."""


class PathJail:
    def __init__(self, root: Path | str):
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise ValueError("Web root must be an existing directory.")

    def checked(self, path: Path) -> Path:
        """Resolve an internal absolute path, checking each symlink before following it."""
        error = "Path escapes the workspace or cannot be resolved safely."
        if "\x00" in str(path) or not path.is_relative_to(self.root):
            raise PathSecurityError(error)
        pending = deque(path.relative_to(self.root).parts)
        current = self.root
        links = 0
        while pending:
            part = pending.popleft()
            if part == "..":
                if current == self.root:
                    raise PathSecurityError(error)
                current = current.parent
                continue
            candidate = current / part
            if candidate.is_symlink():
                links += 1
                if links > 40:
                    raise PathSecurityError(error)
                target = candidate.readlink()
                if target.is_absolute():
                    if not target.is_relative_to(self.root):
                        raise PathSecurityError(error)
                    target = target.relative_to(self.root)
                    current = self.root
                elif target.anchor:
                    raise PathSecurityError(error)
                pending.extendleft(reversed(target.parts))
            else:
                # Also resolves Windows junctions, which are not reported as symlinks.
                current = candidate.resolve()
                if not current.is_relative_to(self.root):
                    raise PathSecurityError(error)
        return current

    def resolve_path(self, raw: str, *, allow_root: bool = False, must_exist: bool = True) -> Path:
        path = Path(raw.replace("\\", "/"))
        if "\x00" in raw or path.anchor or PureWindowsPath(raw).drive or ".." in path.parts:
            raise PathSecurityError("Expected a safe workspace-relative path.")
        result = self.checked(self.root / path)
        if result == self.root and not allow_root:
            raise PathSecurityError("A path below the workspace root is required.")
        if must_exist and not result.exists():
            raise FileNotFoundError(f"Workspace path does not exist: {self.to_rel(result)}")
        return result

    def to_rel(self, path: Path) -> str:
        return self.checked(path).relative_to(self.root).as_posix()


class MediaRegistry:
    def __init__(self, jail: PathJail):
        self.jail = jail
        self._lock = RLock()
        self._by_id: dict[str, Path] = {}
        self._by_path: dict[Path, str] = {}

    def register(self, path: Path) -> str:
        path = self.jail.checked(path)
        if path.suffix.lower() not in VIDEO_SUFFIXES or not path.is_file():
            raise ValueError("Only existing video files can be registered.")
        with self._lock:
            media_id = self._by_path.get(path)
            if media_id is None:
                media_id = secrets.token_urlsafe(16)
                self._by_path[path] = media_id
                self._by_id[media_id] = path
            return media_id

    def get(self, media_id: str) -> Path | None:
        with self._lock:
            path = self._by_id.get(media_id)
        if path is None:
            return None
        current = self.jail.checked(path)
        return path if current == path and path.is_file() else None
