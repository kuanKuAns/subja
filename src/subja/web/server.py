"""FastAPI entry point for the local subtitle workspace."""

from __future__ import annotations

import errno
import mimetypes
import os
import re
import socket
import stat
import threading
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path, PureWindowsPath
from typing import Any
from urllib.parse import unquote

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from subja import __version__, config, pipeline
from subja.cache import LAYER_ORDER, CacheError, WorkDir, WorkDirLockError, resolve_work_dir
from subja.schema import read_json_file

from .jobs import JobConflictError, JobManager
from .schemas import (
    BurnJobRequest, CancelRequest, CleanDirectoryCachesRequest, CleanRequest, PreviewRequest, RenderRequest,
    RunJobRequest, UpdateTranslationsRequest,
)
from .security import (
    VIDEO_SUFFIXES, LocalRequestMiddleware, MediaRegistry, PathJail, PathSecurityError, redact_data, redact_text,
)

_OUTPUT_SUFFIXES = (".zh.srt", ".bilingual.srt", ".ass", ".subja.mp4")
_STATIC_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".svg": "image/svg+xml",
}
_STATIC_HEADERS = {"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"}
_RANGE = re.compile(r"bytes=([0-9]*)-([0-9]*)", re.I)
_URL_USERINFO = re.compile(r"^(https?://)[^/?#]*@", re.I)
_ABSOLUTE_TEXT = re.compile(
    r"(?P<url>\bhttps?://[^\s\"'<>]+)|"
    r"(?<=[\"'])(?:[a-z]:[\\/]|/|\\\\)[^\"'\r\n]*|"
    r"(?<![\w:/\\])(?:[a-z]:[\\/]|/|\\\\)[^\s\"'<>(),;]*",
    re.I,
)


def _public_text(value: str) -> str:
    def replace(match: re.Match[str]) -> str:
        url = match["url"]
        return _URL_USERINFO.sub(r"\1[REDACTED]@", url) if url else "[PATH]"

    return redact_text(_ABSOLUTE_TEXT.sub(replace, value))


def _public_data(value: Any) -> Any:
    if isinstance(value, str):
        return _public_text(value)
    if isinstance(value, dict):
        return {_public_data(key): _public_data(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_public_data(item) for item in value]
    return value


def _check_openai_override(url: str | None) -> None:
    # The underlying doctor and translation calls attach the configured API key.
    if url and url.strip():
        resolved = config.resolve_openai_base_url(url)
        if config.get_openai_api_key() and resolved != config.resolve_openai_base_url():
            raise config.ConfigError("Use the OpenAI endpoint associated with the configured API key.")


def _range_bounds(header: str, size: int) -> tuple[int, int]:
    match = _RANGE.fullmatch(header)
    if not match or not size or not any(match.groups()):
        raise ValueError("Invalid byte range.")
    first, last = match.groups()
    if not first:
        suffix = int(last)
        if suffix:
            return max(0, size - suffix), size - 1
    else:
        start = int(first)
        end = min(int(last), size - 1) if last else size - 1
        if start <= end:
            return start, end
    raise ValueError("Invalid byte range.")


def _media_chunks(path: Path, start: int, length: int):
    with path.open("rb") as file:
        file.seek(start)
        while length and (chunk := file.read(min(length, 65536))):
            yield chunk
            length -= len(chunk)


def create_app(
    *, root: Path | str, host: str = "127.0.0.1", port: int = 8765,
    static_dir: Path | None = None, job_manager: JobManager | None = None,
    ollama_transport: httpx.BaseTransport | None = None,
) -> FastAPI:
    jail = PathJail(root)
    registry = MediaRegistry(jail)
    resolved_static_dir = (Path(__file__).resolve().parent / "static") if static_dir is None else Path(static_dir)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.job_manager = job_manager if job_manager is not None else JobManager()
        try:
            yield
        finally:
            app.state.job_manager.shutdown()

    def unexpected_error(exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": _public_text(str(exc) or "Internal server error.")}, status_code=500)

    app = FastAPI(title="subja", version=__version__, lifespan=lifespan)
    app.add_middleware(LocalRequestMiddleware, host=host, unexpected_error=unexpected_error)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, exc: RequestValidationError):
        errors = [{key: error[key] for key in ("type", "loc", "msg")} for error in exc.errors()]
        return JSONResponse({"detail": _public_data(redact_data(errors))}, status_code=422)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_request: Request, exc: StarletteHTTPException):
        return JSONResponse({"detail": _public_text(str(exc.detail))}, status_code=exc.status_code,
                            headers=redact_data(exc.headers))

    @app.exception_handler(PathSecurityError)
    @app.exception_handler(FileNotFoundError)
    @app.exception_handler(WorkDirLockError)
    @app.exception_handler(JobConflictError)
    @app.exception_handler(CacheError)
    @app.exception_handler(config.ConfigError)
    @app.exception_handler(pipeline.PipelineError)
    @app.exception_handler(ValueError)
    async def operation_error(_request: Request, exc: Exception):
        status = 400
        if isinstance(exc, PathSecurityError):
            status = 403
        elif isinstance(exc, FileNotFoundError):
            status = 404
        elif isinstance(exc, (WorkDirLockError, JobConflictError)):
            status = 409
        return JSONResponse({"detail": _public_text(str(exc))}, status_code=status)

    @app.exception_handler(Exception)
    async def server_error(_request: Request, exc: Exception):
        return unexpected_error(exc)

    def optional_path(raw: str | None, *, output: bool = False, directory: bool = False) -> Path | None:
        if raw is None:
            return None
        path = jail.resolve_path(raw, allow_root=directory, must_exist=not output)
        if output and directory:
            if path.exists() and not path.is_dir():
                raise ValueError("Output directory must be a directory.")
        elif not output and not path.is_file():
            raise ValueError("Expected a workspace file.")
        return path

    def target_work(raw: str) -> tuple[Path, WorkDir]:
        target = jail.resolve_path(raw)
        if target.is_dir() and target.name.endswith(".work"):
            return target, WorkDir(target)
        if not target.is_file() or target.suffix.lower() not in VIDEO_SUFFIXES | {".srt"}:
            raise ValueError("Expected a video, SRT, or .work directory.")
        path = resolve_work_dir(target)
        if jail.checked(path) == jail.root:
            raise PathSecurityError("Work directory must be below the workspace root.")
        return target, WorkDir(path)

    def json_object(path: Path) -> dict | None:
        if jail.checked(path).is_file():
            value = read_json_file(path)
            if isinstance(value, dict):
                return value
        return None

    def input_info(manifest: dict) -> dict:
        entry = manifest.get("input")
        return entry if isinstance(entry, dict) else {}

    def listed_path(path: Path) -> Path | None:
        try:
            return jail.checked(path)
        except PathSecurityError:
            return None

    def recorded_path(raw: str) -> Path:
        path = Path(raw)
        return path if path.is_absolute() else jail.root / path

    def disk_stage(media_path: Path, *, is_video: bool) -> str:
        if is_video:
            burned = media_path.parent / f"{media_path.stem}.subja.mp4"
            try:
                if (not burned.is_symlink() and listed_path(burned) == burned
                        and stat.S_ISREG(burned.lstat().st_mode)):
                    return "burned"
            except OSError:
                pass
        work_path = listed_path(resolve_work_dir(media_path))
        if work_path is not None and work_path != jail.root and work_path.is_dir():
            work = WorkDir(work_path)
            try:
                manifest = json_object(work.manifest_path)
            except (ValueError, OSError):
                manifest = None
            if isinstance(manifest, dict) and isinstance(layers := manifest.get("layers"), dict):
                for layer_name, artifact in (("l3_translate", work.translated_path),
                                             ("l4_render", work.render_manifest_path)):
                    entry = layers.get(layer_name)
                    if isinstance(entry, dict) and (art := listed_path(artifact)) is not None and art.is_file():
                        return "translated"
        return "none"

    def work_target_candidates(work: WorkDir, manifest: dict | None, target: Path | None = None) -> list[str]:
        candidates: list[str] = []

        def add_path(path: Path | None) -> None:
            if path is None or path == work.root:
                return
            resolved = listed_path(path)
            if resolved is not None and resolved != jail.root:
                rel = jail.to_rel(resolved)
                if rel not in candidates:
                    candidates.append(rel)

        add_path(target)
        info = input_info(manifest) if isinstance(manifest, dict) else {}
        for key in ("path", "srt_path"):
            if isinstance(raw := info.get(key), str) and raw.strip():
                add_path(recorded_path(raw))
        if work.root.name.endswith(".work"):
            add_path(work.root.with_name(work.root.name.removesuffix(".work")))
        return candidates

    def public_input(raw: dict) -> dict:
        result = _public_data(raw)
        for key in ("path", "srt_path"):
            if isinstance(value := raw.get(key), str) and value:
                path = listed_path(recorded_path(value))
                result[key] = (jail.to_rel(path) if path is not None else PureWindowsPath(value).name)
        return redact_data(result)

    def check_write(path: Path) -> None:
        jail.checked(path)
        jail.checked(path.with_name(f"{path.name}.tmp.{os.getpid()}"))

    def check_work(work: WorkDir, *, locks_only: bool = False) -> None:
        root_path = jail.checked(work.root)
        if root_path == jail.root:
            raise PathSecurityError("Work directory must be below the workspace root.")
        jail.checked(root_path.with_name(f".{root_path.name}.subja.lock"))
        jail.checked(work.lock_path)
        if locks_only:
            return
        for path in (
            work.manifest_path, work.media_json_path, work.audio_wav_path, work.whisper_native_json_path,
            work.whisper_log_path, work.l1_dir / "imported.srt", work.asr_doc_path, work.source_units_path,
            work.batches_dir, work.translated_path, work.qc_path, work.usage_path, work.render_manifest_path,
        ):
            check_write(path)
        for batch in work.batches_dir.glob("batch_*.json*"):
            jail.checked(batch)
        manifest = json_object(work.manifest_path) or {}
        layers = manifest.get("layers")
        if isinstance(layers, dict):
            for entry in layers.values():
                if isinstance(entry, dict) and isinstance(artifact := entry.get("artifact_path"), str):
                    jail.checked(work.root / artifact)

    def cleanable_work(work: WorkDir) -> bool:
        try:
            if (work.root == jail.root or work.root.is_symlink() or jail.checked(work.root) != work.root
                    or work.manifest_path.is_symlink() or not work.manifest_path.is_file()):
                return False
            # FileLock can truncate an existing lock file when acquiring it.
            gate = work.root.with_name(f".{work.root.name}.subja.lock")
            for lock in (gate, work.lock_path):
                try:
                    info = lock.lstat()
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    return False
            work.read_manifest()
            check_work(work)
            known = {*LAYER_ORDER, work.manifest_path.name, work.lock_path.name}
            prefix = f"{work.manifest_path.name}.tmp."
            return all(
                child.name in known or (child.name.startswith(prefix) and child.name.removeprefix(prefix).isdecimal())
                for child in work.root.iterdir()
            )
        except (CacheError, ValueError, OSError):
            return False

    def cache_size(root_path: Path) -> tuple[int, int]:
        file_count = total_bytes = 0
        for current, dirs, files in os.walk(root_path, followlinks=False):
            parent = Path(current)
            # Prune symlinks and Windows junctions before os.walk visits them.
            dirs[:] = [name for name in dirs if not (child := parent / name).is_symlink()
                       and listed_path(child) == child]
            for name in files:
                child = parent / name
                info = child.lstat()
                if stat.S_ISREG(info.st_mode) and listed_path(child) == child:
                    file_count += 1
                    total_bytes += info.st_size
        return file_count, total_bytes

    def check_exports(work: WorkDir, source: Path, out_dir: Path | None, srt_format: str, burn=False):
        destination = out_dir if out_dir is not None else source.parent
        kinds = ("zh", "bilingual") if srt_format == "both" else (srt_format,)
        names = [f"{source.stem}.{kind}.srt" for kind in kinds] + [f"{source.stem}.ass"]
        for name in names:
            check_write(work.l4_dir / name)
            check_write(destination / name)
        if burn:
            jail.checked(destination / f"{source.stem}.subja.mp4")

    def public_result(result: pipeline.PipelineResult) -> dict:
        return redact_data({
            "work_dir": jail.to_rel(result.work_dir),
            "outputs": {kind: jail.to_rel(path) for kind, path in result.outputs.items()},
            "reused_layers": list(result.reused_layers),
            "burned_video": jail.to_rel(result.burned_video) if result.burned_video is not None else None,
        })

    def static_response(asset_path: str) -> FileResponse:
        # ASGI decodes the URL once. Check any remaining encoded path components.
        spelling = asset_path
        while True:
            parts = spelling.replace("\\", "/").split("/")
            if spelling.startswith(("/", "\\")) or "\x00" in spelling or ".." in parts or any(
                PureWindowsPath(part).drive for part in parts
            ):
                raise PathSecurityError("Expected a safe static asset path.")
            decoded = unquote(spelling)
            if decoded == spelling:
                break
            spelling = decoded

        if not resolved_static_dir.is_dir():
            raise FileNotFoundError("Static asset not found.")
        static_jail = PathJail(resolved_static_dir)
        relative = Path(asset_path.replace("\\", "/"))
        asset = static_jail.resolve_path(asset_path, allow_root=True, must_exist=False)
        if not asset.is_file():
            for part in (relative, *relative.parents):
                candidate = static_jail.root / part
                if candidate.is_symlink() and not candidate.exists():
                    raise PathSecurityError("Static asset link has no target.")
            raise FileNotFoundError("Static asset not found.")

        suffix = relative.suffix.lower()
        if suffix not in _STATIC_TYPES or asset.suffix.lower() != suffix:
            raise HTTPException(404, "Static asset not found.")
        return FileResponse(asset, media_type=_STATIC_TYPES[suffix], headers=_STATIC_HEADERS)

    @app.get("/", response_class=HTMLResponse)
    def index():
        try:
            return static_response("index.html")
        except (PathSecurityError, FileNotFoundError, HTTPException):
            return "<!doctype html><html lang='en'><title>subja</title><h1>subja</h1></html>"

    @app.get("/static/{asset_path:path}", response_class=FileResponse)
    def static_asset(asset_path: str):
        return static_response(asset_path)

    @app.get("/api/health")
    def health():
        return redact_data({"status": "ok", "version": __version__, "root_name": jail.root.name})

    @app.get("/api/doctor")
    def doctor(ollama_url: str | None = None, openai_base_url: str | None = None):
        _check_openai_override(openai_base_url)
        report = pipeline.run_doctor(ollama_url=ollama_url, openai_base_url=openai_base_url)
        return _public_data(redact_data(report))

    @app.get("/api/ollama/models")
    def ollama_models(ollama_url: str | None = None):
        url = config.resolve_ollama_url(ollama_url)
        models = []
        error = None
        try:
            with httpx.Client(timeout=5.0, transport=ollama_transport) as client:
                data = client.get(f"{url}/api/tags").raise_for_status().json()
            if not isinstance(data, dict) or not isinstance(entries := data.get("models"), list):
                raise ValueError("Ollama returned an invalid model list.")
            models = [item["name"] for item in entries
                      if isinstance(item, dict) and isinstance(item.get("name"), str)]
        except Exception as exc:
            error = _public_text(str(exc) or "Unable to list Ollama models.")
        return redact_data({
            "reachable": error is None, "models": models, "recommended": "qwen4:35b-a3b",
            "configured_model": os.environ.get("SUBJA_MODEL") or None, "error": error,
        })

    @app.get("/api/files")
    def files(path: str = ""):
        directory = jail.resolve_path(path, allow_root=True)
        if not directory.is_dir():
            raise ValueError("Expected a workspace directory.")
        entries = []
        for entry in sorted(directory.iterdir(), key=lambda path: (path.name.casefold(), path.name)):
            if entry.name.startswith(".") and entry.name.endswith(".subja.lock"):
                continue
            resolved = listed_path(entry)
            if resolved is None:
                continue
            item = {"name": entry.name, "path": entry.relative_to(jail.root).as_posix()}
            suffix = entry.suffix.lower()
            if resolved.is_dir():
                item["kind"] = "work_dir" if suffix == ".work" else "directory"
            elif resolved.is_file() and suffix in VIDEO_SUFFIXES:
                work = listed_path(resolve_work_dir(resolved))
                if work == jail.root:
                    work = None
                item.update(kind="video", has_work_dir=work is not None and work.is_dir(),
                            work_dir=jail.to_rel(work) if work is not None else None,
                            disk_stage=disk_stage(resolved, is_video=True))
            elif resolved.is_file() and suffix in {".srt", ".ass", ".json"}:
                item["kind"] = suffix[1:]
                if suffix == ".srt":
                    item["disk_stage"] = disk_stage(resolved, is_video=False)
            else:
                continue
            entries.append(item)
        return redact_data({"path": jail.to_rel(directory), "entries": entries})

    @app.post("/api/files/clean-caches")
    def clean_directory_caches(payload: CleanDirectoryCachesRequest):
        directory = jail.resolve_path(payload.path, allow_root=True)
        if not directory.is_dir():
            raise ValueError("Expected a workspace directory.")
        if not payload.dry_run and not payload.confirm:
            raise HTTPException(400, "Confirm the cleanup before deleting caches.")

        candidates = []
        for entry in sorted(directory.iterdir(), key=lambda p: (p.name.casefold(), p.name)):
            try:
                if not entry.name.endswith(".work") or entry.is_symlink() or not entry.is_dir():
                    continue
                resolved = jail.checked(entry)
                if resolved != entry or not cleanable_work(WorkDir(resolved)):
                    continue
                file_count, total_bytes = cache_size(resolved)
                candidates.append((resolved, {
                    "name": entry.name, "path": jail.to_rel(resolved),
                    "file_count": file_count, "total_bytes": total_bytes,
                }))
            except OSError:
                continue

        items = [item for _, item in candidates]
        deleted = []
        skipped_locked = []
        cleaned_targets: list[str] = []
        if not payload.dry_run:
            for resolved, item in candidates:
                work = WorkDir(resolved)
                if not cleanable_work(work):
                    continue
                try:
                    manifest = json_object(work.manifest_path)
                except (ValueError, OSError):
                    manifest = None
                target_candidates = work_target_candidates(work, manifest)
                try:
                    pipeline.clean_work_dir(resolved, layer="all", all=True, dry_run=False, yes=True)
                except WorkDirLockError as exc:
                    skipped_locked.append({"name": item["name"], "path": item["path"],
                                           "reason": _public_text(str(exc))})
                else:
                    deleted.append(item)
                    cleaned_targets.extend(target_candidates)
            if cleaned_targets:
                app.state.job_manager.clear_terminal_targets(cleaned_targets)

        totals = items if payload.dry_run else deleted
        return _public_data(redact_data({
            "path": jail.to_rel(directory), "dry_run": payload.dry_run, "work_dirs": items,
            "total_count": len(totals), "total_files": sum(item["file_count"] for item in totals),
            "total_bytes": sum(item["total_bytes"] for item in totals),
            "deleted": deleted, "skipped_locked": skipped_locked,
        }))

    @app.get("/api/workspace")
    def workspace(path: str):
        target, work = target_work(path)
        manifest = json_object(work.manifest_path)
        info = input_info(manifest or {})
        source = target
        if target == work.root:
            value = info.get("path")
            recorded = listed_path(recorded_path(value)) if isinstance(value, str) and value else None
            source = recorded if recorded is not None else target.with_name(target.name.removesuffix(".work"))
        elif target.suffix.lower() == ".srt" and isinstance(value := info.get("path"), str) and value:
            recorded = listed_path(recorded_path(value))
            if recorded is not None and recorded.suffix.lower() in VIDEO_SUFFIXES:
                source = recorded
        safe_source = listed_path(source)
        media_id = (registry.register(safe_source) if safe_source is not None
                    and safe_source.suffix.lower() in VIDEO_SUFFIXES and safe_source.is_file() else None)
        artifacts = work.asr_doc_path, work.source_units_path, work.translated_path, work.render_manifest_path
        recorded_layers = (manifest or {}).get("layers")
        layers = {}
        for layer, artifact in zip(LAYER_ORDER, artifacts):
            entry = recorded_layers.get(layer) if isinstance(recorded_layers, dict) else None
            metadata = _public_data(entry) if isinstance(entry, dict) else None
            if metadata is not None and isinstance(raw := entry.get("artifact_path"), str):
                resolved = listed_path(work.root / raw)
                metadata["artifact_path"] = jail.to_rel(resolved) if resolved is not None else None
            exists = jail.checked(artifact).is_file()
            layers[layer] = {"exists": exists, "complete": exists and metadata is not None, "metadata": metadata}
        summary = None
        if manifest is not None:
            summary = _public_data({key: manifest.get(key) for key in ("schema_version", "status", "created_at", "updated_at")})
            summary.update(input=public_input(info), layers={key: layer["metadata"] for key, layer in layers.items()})
        outputs = []
        for suffix in _OUTPUT_SUFFIXES:
            output = source.parent / f"{source.stem}{suffix}"
            resolved = listed_path(output)
            if resolved is not None and resolved.is_file():
                outputs.append(output.relative_to(jail.root).as_posix())
        return redact_data({
            "target_path": jail.to_rel(target), "work_dir": jail.to_rel(work.root), "exists": work.root.is_dir(),
            "manifest": summary, "layers": layers, "qc": _public_data(json_object(work.qc_path)),
            "usage": _public_data(json_object(work.usage_path)), "outputs": outputs, "media_id": media_id,
            "media_url": f"/api/media/{media_id}" if media_id else None,
        })

    @app.post("/api/workspace/preview")
    def preview(payload: PreviewRequest):
        target, work = target_work(payload.target_path)
        check_work(work)
        result = pipeline.preview_render_pipeline(target, **payload.model_dump(exclude={"target_path"}))
        return redact_data(result | {"qc": _public_data(result.get("qc"))})

    @app.patch("/api/workspace/translations")
    def translations(payload: UpdateTranslationsRequest):
        target, work = target_work(payload.target_path)
        check_work(work)
        return _public_data(pipeline.update_translations_pipeline(target, payload.edits))

    @app.post("/api/workspace/render")
    def render(payload: RenderRequest):
        target, work = target_work(payload.target_path)
        out_dir = optional_path(payload.out_dir, output=True, directory=True)
        check_work(work)
        source = target
        if target == work.root:
            recorded = input_info(json_object(work.manifest_path) or {}).get("path")
            source = Path(recorded).absolute() if recorded else target.with_name(target.name.removesuffix(".work"))
            if out_dir is None:
                jail.checked(source)
        check_exports(work, source, out_dir, payload.srt_format)
        result = pipeline.render_pipeline(target, out_dir=out_dir,
                                          **payload.model_dump(exclude={"target_path", "out_dir"}))
        return public_result(result)

    @app.post("/api/workspace/clean")
    def clean(payload: CleanRequest):
        target, work = target_work(payload.target_path)
        if not payload.dry_run and not payload.confirm:
            raise HTTPException(400, "Confirm the cleanup before deleting files.")
        check_work(work)
        try:
            manifest = json_object(work.manifest_path)
        except (ValueError, OSError):
            manifest = None
        target_candidates = work_target_candidates(work, manifest, target=target)
        paths = pipeline.clean_work_dir(target, layer=payload.layer, all=payload.all,
                                        dry_run=payload.dry_run, yes=payload.confirm)
        for path in paths:
            jail.checked(path)
        if not payload.dry_run and paths and (payload.all or payload.layer in {"all", "l1", "l2", "l3", "l4"}):
            app.state.job_manager.clear_terminal_targets(target_candidates)
        return redact_data({"paths": [path.relative_to(jail.root).as_posix() for path in paths],
                            "dry_run": payload.dry_run})

    @app.get("/api/media/{media_id}")
    def media(media_id: str, request: Request):
        path = registry.get(media_id)
        if path is None:
            raise HTTPException(404, "Media ID not found.")
        size = path.stat().st_size
        headers = {"Accept-Ranges": "bytes"}
        status, start, end = 200, 0, size - 1
        if ranges := request.headers.getlist("range"):
            try:
                start, end = _range_bounds(",".join(ranges), size)
            except ValueError:
                headers["Content-Range"] = f"bytes */{size}"
                raise HTTPException(416, "Invalid byte range.", headers=headers) from None
            status = 206
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        length = end - start + 1
        headers["Content-Length"] = str(length)
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        return StreamingResponse(_media_chunks(path, start, length), status_code=status,
                                 headers=headers, media_type=content_type)

    @app.get("/api/jobs")
    def jobs():
        return app.state.job_manager.list_jobs()

    @app.post("/api/jobs/run", status_code=202)
    def run_job(payload: RunJobRequest):
        input_path = optional_path(payload.input_path)
        from_srt = optional_path(payload.from_srt)
        glossary = optional_path(payload.glossary_path)
        if glossary is not None and glossary.suffix.lower() != ".json":
            raise ValueError("Glossary path must end in .json.")
        out_dir = optional_path(payload.out_dir, output=True, directory=True)
        source = input_path or from_srt
        work = WorkDir(resolve_work_dir(source))
        options = payload.model_dump(exclude={"input_path", "from_srt", "glossary_path", "out_dir"})
        _check_openai_override(payload.openai_base_url)

        def runner(on_progress, cancel_event):
            for path in (input_path, from_srt, glossary, out_dir):
                if path is not None:
                    jail.checked(path)
            check_work(work)
            check_exports(work, source, out_dir, payload.srt_format, burn=payload.burn)
            _check_openai_override(payload.openai_base_url)
            return public_result(pipeline.run_pipeline(
                input_path=input_path, from_srt=from_srt, glossary=glossary, out_dir=out_dir,
                on_progress=on_progress, cancel_event=cancel_event, **options,
            ))

        return app.state.job_manager.submit("run", jail.to_rel(source), runner, clean_text=_public_text)

    @app.post("/api/jobs/burn", status_code=202)
    def burn_job(payload: BurnJobRequest):
        video = optional_path(payload.video_path)
        ass = optional_path(payload.ass_path)
        out = optional_path(payload.out_path, output=True)
        options = payload.model_dump(exclude={"video_path", "ass_path", "out_path"})

        def runner(on_progress, cancel_event):
            jail.checked(video)
            work = WorkDir(resolve_work_dir(video))
            check_work(work, locks_only=True)
            if ass is None:
                cached_ass = jail.checked(work.l4_dir / f"{video.stem}.ass")
                if not cached_ass.is_file():
                    jail.checked(video.with_suffix(".ass"))
            else:
                jail.checked(ass)
            jail.checked(out if out is not None else video.with_suffix(".subja.mp4"))
            output = pipeline.burn_pipeline(video, ass=ass, out=out, on_progress=on_progress,
                                            cancel_event=cancel_event, **options)
            return {"burned_video": jail.to_rel(output)}

        return app.state.job_manager.submit("burn", jail.to_rel(video), runner, clean_text=_public_text)

    def require_job(snapshot):
        if snapshot is None:
            raise HTTPException(404, "Job ID not found.")
        return snapshot

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str):
        return require_job(app.state.job_manager.get_job(job_id))

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel_job(job_id: str, _payload: CancelRequest | None = None):
        return require_job(app.state.job_manager.cancel(job_id))

    @app.delete("/api/jobs/{job_id}")
    def delete_job(job_id: str):
        snapshot = require_job(app.state.job_manager.delete_job(job_id))
        return redact_data({"deleted": True, "job_id": snapshot["job_id"], "target": snapshot["target"]})

    @app.get("/api/jobs/{job_id}/events")
    def job_events(job_id: str):
        manager = app.state.job_manager
        require_job(manager.get_job(job_id))
        return StreamingResponse(manager.iter_events(job_id), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return app


def resolve_bind_port(host: str, port: int, *, auto_fallback: bool = False, max_attempts: int = 20) -> int:
    if max_attempts < 1:
        raise ValueError("max_attempts must be positive.")
    last = min(65535, port + max_attempts - 1) if auto_fallback else port
    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        for candidate in range(port, last + 1):
            try:
                for family, kind, protocol, _, address in addresses:
                    with socket.socket(family, kind, protocol) as listener:
                        if os.name != "nt":
                            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                        if family == socket.AF_INET6:
                            listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                        listener.bind((address[0], candidate, *address[2:]))
                return candidate
            except OSError as exc:
                if exc.errno not in (errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", errno.EADDRINUSE)):
                    raise
    except OSError as exc:
        raise RuntimeError(config.redact_secrets(f"Cannot bind web server on {host}: {exc}")) from None
    if last == port:
        raise RuntimeError(f"Port {port} is already in use. Choose a different --port.")
    raise RuntimeError(f"Ports {port}–{last} are already in use. Choose a different --port.")


def run_web_server(
    *, host: str = "127.0.0.1", port: int = 8765, root: Path | str | None = None,
    open_browser: bool = True, static_dir: Path | None = None, auto_port: bool = False,
) -> None:
    import uvicorn

    requested_port = port
    port = resolve_bind_port(host, port, auto_fallback=auto_port)
    address = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    if ":" in address and not address.startswith("["):
        address = f"[{address}]"
    url = f"http://{address}:{port}/"
    if port != requested_port:
        print(config.redact_secrets(f"Port {requested_port} is already in use. Using {url}"), flush=True)

    app = create_app(root=Path.cwd() if root is None else root, host=host, port=port, static_dir=static_dir)
    timer = None
    if open_browser:
        timer = threading.Timer(0.5, webbrowser.open, args=(url,))
        timer.daemon = True
        timer.start()
    try:
        # Uvicorn's default access log includes the unvalidated request path and query string.
        uvicorn.run(app, host=host, port=port, access_log=False)
    finally:
        if timer is not None:
            timer.cancel()
