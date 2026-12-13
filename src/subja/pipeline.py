"""Locked orchestration of the four subtitle caches and local utilities."""

from __future__ import annotations

import os
import shutil
import warnings
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import httpx

from .adapters import media, ollama, openai_compat, whisper
from .adapters._translation import checked_batch_size
from .cache import (
    LAYER_ORDER, CacheCorruptionError, WorkDir, WorkDirNotFoundError,
    atomic_write_bytes, atomic_write_json, atomic_write_text,
    compute_l1_binding_hash, compute_l2_binding_hash, compute_l3_binding_hash,
    compute_l4_binding_hash, compute_source_digest, resolve_work_dir,
    sha256_canonical_json, sha256_file, sha256_text,
)
from .config import (
    ConfigError, available_cjk_fonts, detect_cjk_font, get_openai_api_key, redact_secrets,
    resolve_executable, resolve_model,
    resolve_ollama_url, resolve_openai_base_url, resolve_vad_model, resolve_whisper_bin,
    resolve_whisper_model,
)
from .core import glossary as terms
from .core import render, segment, translator, typeset
from .schema import SourceUnitsDocument, TranslatedUnitsDocument, read_json_file


class PipelineError(RuntimeError):
    """The requested pipeline operation cannot complete."""


@dataclass(frozen=True, slots=True)
class PipelineResult:
    work_dir: Path
    outputs: dict[str, Path]
    reused_layers: tuple[str, ...] = ()
    burned_video: Path | None = None


def _safe_data(value: Any) -> Any:
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        return {key: _safe_data(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe_data(item) for item in value]
    return value


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _discard_from(work: WorkDir, layer: str, *, protected: Sequence[Path | None] = ()) -> None:
    targets = [work.root / name for name in reversed(LAYER_ORDER[LAYER_ORDER.index(layer):])]
    target_paths = {path for target in targets
                    for path in (target.resolve(), target.parent.resolve() / target.name)}
    for raw in protected:
        if raw is None:
            continue
        path = Path(raw)
        for candidate in (path.resolve(), path.parent.resolve() / path.name):
            if any(candidate == target or candidate.is_relative_to(target) for target in target_paths):
                raise PipelineError(redact_secrets(f"Cache invalidation would remove a protected input: {path}"))
    for target in targets:
        _remove(target)
    work.invalidate_layer(layer)


def _file_identity(path: Path) -> dict[str, Any]:
    stat = path.stat()
    return {"path": str(path.resolve()), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def _run_asr(work, source, srt, video, *, language, whisper_bin, whisper_model,
             vad_model, threads, asr_prompt, force_asr, burn, protected):
    input_hash = sha256_file(srt or source)
    video_hash = (sha256_file(video) if srt else input_hash) if video is not None else None
    cached_metadata = (
        read_json_file(work.media_json_path) if not force_asr and work.media_json_path.is_file() else {}
    )
    metadata = dict(cached_metadata)
    if not metadata or metadata.get("video_sha256") != video_hash:
        info = media.probe_media(video) if video is not None else None
        metadata = asdict(info) if info is not None else {"width": 0, "height": 0}
        metadata["video_sha256"] = video_hash
    if burn and not (metadata.get("width") and metadata.get("height")):
        raise PipelineError("--burn requires a video file with a valid video stream.")

    prompt = terms.sanitize_asr_prompt(redact_secrets(asr_prompt) if asr_prompt else None, language)
    settings = {}
    if srt is None:
        binary = resolve_whisper_bin(whisper_bin)
        weights = resolve_whisper_model(whisper_model)
        vad = resolve_vad_model(vad_model)
        settings = {"bin": _file_identity(binary), "threads": threads,
                    "max_len": 0 if language == "ja" else 60, "split_on_word": language == "en"}
    binding = compute_l1_binding_hash(
        input_sha256=input_hash, input_kind="srt" if srt else "video", language=language,
        whisper_model=sha256_canonical_json(_file_identity(weights)) if srt is None else "",
        whisper_params=settings,
        vad_model=sha256_canonical_json(_file_identity(vad)) if srt is None else "",
        asr_prompt_sha256=sha256_text(prompt or "") if srt is None else "",
    )
    doc = None if force_asr else work.load_asr_document(expected_binding_hash=binding)
    if doc is not None and srt is None and not work.media_json_path.is_file():
        doc = None
    reused = doc is not None
    if not reused:
        _discard_from(work, "l1_asr", protected=protected)
        work.ensure_layout()
        if srt is not None:
            doc = whisper.import_from_srt(srt, language=language)
            atomic_write_text(work.l1_dir / "imported.srt",
                              redact_secrets(srt.read_text(encoding="utf-8-sig")))
        else:
            media.extract_audio_wav(source, work.audio_wav_path)
            metadata["audio_sha256"] = sha256_file(work.audio_wav_path)
            doc = whisper.run_whisper_asr(
                work.audio_wav_path, work, language=language, whisper_bin=binary,
                whisper_model=weights, vad_model=vad, threads=threads, prompt=prompt,
                duration_ms=metadata["duration_ms"],
            )
    if srt is not None:
        metadata["srt_sha256"] = input_hash
        metadata.setdefault("duration_ms", doc.duration_ms)
    if not reused or metadata != cached_metadata:
        atomic_write_json(work.media_json_path, _safe_data(metadata))
    if not reused:
        payload = doc.to_dict()
        safe = _safe_data(payload)
        if safe != payload:
            doc = type(doc).from_dict(safe)
        work.save_asr_document(doc, binding_hash=binding)
    return doc, metadata, reused


def _run_segmentation(work, doc, mode, *, protected):
    binding = compute_l2_binding_hash(
        asr_doc_sha256=sha256_file(work.asr_doc_path), language=doc.language, mode=mode,
    )
    sources = work.load_source_units(expected_binding_hash=binding)
    if sources is not None:
        return sources, True
    _discard_from(work, "l2_segment", protected=protected)
    units, anchors = segment.segment_asr_document(doc, mode)
    sources = SourceUnitsDocument(doc.language, mode, units, anchors, compute_source_digest(units))
    work.save_source_units(sources, binding_hash=binding)
    return sources, False


def _run_translation(work, sources, duration_ms, *, backend, model, base_url, batch_size,
                     reasoning_effort, glossary, unload_after, force_translate, protected):
    digest = sources.source_digest
    binding = compute_l3_binding_hash(
        source_digest=digest, backend=backend, model=model, batch_size=batch_size,
        reasoning_effort=reasoning_effort, glossary_sha256=sha256_canonical_json(glossary),
        prompt_version=translator.PROMPT_VERSIONS[sources.language],
    )
    if force_translate:
        _discard_from(work, "l3_translate", protected=protected)
    translated = work.load_translated_units(expected_binding_hash=binding)
    if translated is not None:
        return translated, True

    _discard_from(work, "l4_render", protected=protected)
    work.translated_path.unlink(missing_ok=True)
    work.qc_path.unlink(missing_ok=True)
    work.invalidate_layer("l3_translate")
    work.ensure_layout()
    work.prune_stale_translation_batches(
        expected_binding_hash=binding, max_batches=len(range(0, len(sources.units), batch_size)),
    )
    options = dict(model=model, base_url=base_url, glossary=glossary, work_dir=work,
                   batch_size=batch_size, binding_hash=binding)
    if backend == "ollama":
        units = ollama.translate(sources.units, unload_after=unload_after, **options)
    else:
        units = openai_compat.translate(sources.units, reasoning_effort=reasoning_effort, **options)
    qc = translator.translation_qc(sources.units, units, duration_ms, sources.language)
    atomic_write_json(work.qc_path, _safe_data(qc.to_dict()))
    translated = work.commit_translated_units(
        sources=sources.units, expected_binding_hash=binding, source_digest=digest,
    )
    return translated, False


def _render(work: WorkDir, source: Path, translated: TranslatedUnitsDocument,
            sources: SourceUnitsDocument | None, *, srt_format, style, margin_v, font,
            max_cue_chars, resolution, out_dir, reuse=False, protected=()):
    mode = sources.mode if sources else "tight"
    if max_cue_chars is None:
        max_cue_chars = (typeset.DEFAULT_SENTENCE_MAX_CUE_CHARS if mode == "sentence"
                        else typeset.DEFAULT_TIGHT_MAX_CUE_CHARS)
    if max_cue_chars < 1:
        raise PipelineError("--max-cue-chars must be positive.")
    metadata = read_json_file(work.media_json_path) if work.media_json_path.is_file() else {}
    if resolution is None:
        width = metadata.get("width") or render.BASE_WIDTH
        height = metadata.get("height") or render.BASE_HEIGHT
    else:
        width, height = render.parse_resolution(resolution)
    name, _ = detect_cjk_font(font)
    ass_style = render.resolve_ass_style(style, width=width, height=height, margin_v=margin_v, font=name)
    binding = compute_l4_binding_hash(
        translated_sha256=sha256_file(work.translated_path), srt_format=srt_format, style=style,
        margin_v=margin_v, font=name, max_cue_chars=max_cue_chars, resolution=f"{width}x{height}",
    )
    if srt_format not in render.SRT_FORMATS:
        raise PipelineError("SRT format must be zh, bilingual, or both.")
    formats = ("zh", "bilingual", "ass") if srt_format == "both" else (srt_format, "ass")
    names = {kind: f"{source.stem}.{kind}.srt" if kind != "ass" else f"{source.stem}.ass"
             for kind in formats}
    cache_paths = {kind: work.l4_dir / name for kind, name in names.items()}
    destination = Path(out_dir) if out_dir is not None else source.parent
    outputs = {kind: destination / name for kind, name in names.items()}
    protected_paths = {path.resolve() for path in (source, *protected)}
    for kind, target in outputs.items():
        if target.resolve() in protected_paths or cache_paths[kind].resolve() in protected_paths:
            raise PipelineError(f"Subtitle export would overwrite an input file: {target}")
    reused = False
    if reuse and work.is_layer_valid("l4_render", binding):
        report = read_json_file(work.render_manifest_path)
        reused = all(
            path.is_file() and report["artifacts"].get(kind, {}).get("sha256") == sha256_file(path)
            for kind, path in cache_paths.items()
        )
    if not reused:
        rows = typeset.typeset_translated_units(
            translated.units, mode=mode, max_cue_chars=max_cue_chars,
            pause_anchors_ms=(sources.pause_anchors_ms or None) if sources else None,
        )
        srt = render.render_srt_bundle(rows, srt_format=srt_format)
        if render.validate_srt_line_counts(srt.get("zh") or render.render_srt(rows)):
            raise PipelineError("Chinese SRT contains a cue with more than two lines.")
        ass = render.render_ass(rows, ass_style)
        if style == "bottom_bar" and ass.event_count != 2 * len(rows):
            raise PipelineError("Bottom-bar ASS must contain two events per cue.")
        atomic_write_text(cache_paths["ass"], redact_secrets(ass.content))
        ass_packet_check = None
        if style == "bottom_bar":
            try:
                resolve_executable("ffprobe")
            except ConfigError:
                with warnings.catch_warnings():
                    warnings.simplefilter("always", RuntimeWarning)
                    warnings.warn("ffprobe not found; skipped bottom_bar ASS packet count check.",
                                  RuntimeWarning, stacklevel=2)
                ass_packet_check = "SKIPPED"
            else:
                if media.count_ass_packets(cache_paths["ass"]) != ass.event_count:
                    cache_paths["ass"].unlink()
                    raise PipelineError("Bottom-bar ASS packet count differs from its event count.")
                ass_packet_check = "PASS"
        for kind, content in srt.items():
            atomic_write_text(cache_paths[kind], redact_secrets(content))
        report = {
            "binding_hash": binding, "max_cue_chars": max_cue_chars, "srt_format": srt_format,
            "style": asdict(ass.style), "cue_count": len(rows), "ass_event_count": ass.event_count,
            "zh_srt_line_check": "PASS",
            "artifacts": {
                kind: {"name": path.name, "sha256": sha256_file(path)}
                for kind, path in cache_paths.items()
            },
        }
        if ass_packet_check is not None:
            report["ass_packet_check"] = ass_packet_check
        atomic_write_json(work.render_manifest_path, _safe_data(report))
    for kind, target in outputs.items():
        if target.resolve() != cache_paths[kind].resolve() and (
            not target.is_file() or sha256_file(target) != report["artifacts"][kind]["sha256"]
        ):
            atomic_write_bytes(target, cache_paths[kind].read_bytes())
    if not reused:
        work.record_layer_state("l4_render", binding_hash=binding, artifact_path=work.render_manifest_path)
    return outputs, reused


def run_pipeline(
    input_path: str | Path | None = None, *, language="ja", mode="tight", backend="ollama",
    model=None, ollama_url=None, openai_base_url=None, batch_size=None, reasoning_effort="",
    unload_after=False, glossary=None, asr_prompt=None, whisper_bin=None, whisper_model=None,
    vad_model=None, threads=4, from_srt=None, srt_format="both", style="default", margin_v=None,
    font=None, max_cue_chars=None, resolution=None, out_dir=None, work_dir=None, burn=False,
    force_asr=False, force_translate=False, progress: Callable[[str], None] | None = None,
) -> PipelineResult:
    """Run ASR/import, segmentation, translation, and export under one lock."""
    source = Path(input_path or from_srt) if input_path or from_srt else None
    if source is None:
        raise PipelineError("Specify an input video or --from-srt FILE.")
    srt = Path(from_srt) if from_srt else (source if source.suffix.lower() == ".srt" else None)
    video = source if source.suffix.lower() != ".srt" and source.is_file() else None
    if burn and video is None:
        raise PipelineError("--burn requires an existing video file.")
    if not (srt or source).is_file():
        raise PipelineError(f"Input file does not exist: {srt or source}")
    if language not in ("ja", "en") or mode not in ("tight", "sentence"):
        raise PipelineError("Select language ja or en and mode tight or sentence.")
    if backend not in ("ollama", "openai"):
        raise PipelineError("Select backend ollama or openai.")
    if reasoning_effort not in ("", "low", "medium", "high"):
        raise PipelineError("Invalid reasoning effort.")
    model = resolve_model(model, backend=backend)
    base_url = resolve_ollama_url(ollama_url) if backend == "ollama" else resolve_openai_base_url(openai_base_url)
    if batch_size is None:
        env_size = os.environ.get("SUBJA_OLLAMA_BATCH_SIZE", "").strip() if backend == "ollama" else ""
        try:
            batch_size = int(env_size) if env_size else (
                25 if backend == "openai" else (12 if mode == "sentence" else 15)
            )
        except ValueError:
            raise PipelineError("SUBJA_OLLAMA_BATCH_SIZE must be an integer.") from None
    batch_size = checked_batch_size(batch_size)
    glossary_entries = terms.normalize_glossary(read_json_file(glossary), strict=True) if glossary else []
    glossary_entries = terms.normalize_glossary(_safe_data(glossary_entries))
    protected_inputs = tuple(p for p in (source, srt, Path(glossary) if glossary else None) if p is not None)
    work = WorkDir(resolve_work_dir(source, work_dir))
    report_progress = progress or (lambda stage: None)
    with work.lock():
        work.ensure_layout()
        manifest = work.read_manifest()
        manifest["status"] = "running"
        work.write_manifest(manifest)
        try:
            report_progress("L1 · Import SRT" if srt else "L1 · Recognize audio")
            doc, metadata, l1_hit = _run_asr(
                work, source, srt, video, language=language, whisper_bin=whisper_bin,
                whisper_model=whisper_model, vad_model=vad_model, threads=threads,
                asr_prompt=asr_prompt, force_asr=force_asr, burn=burn, protected=protected_inputs,
            )
            manifest = work.read_manifest()
            manifest["input"] = {
                "path": redact_secrets(str(source.absolute())),
                "video_sha256": metadata.get("video_sha256"),
                "srt_sha256": metadata.get("srt_sha256"),
            }
            if srt is not None:
                manifest["input"]["srt_path"] = redact_secrets(str(srt.absolute()))
            work.write_manifest(manifest)
            report_progress("L2 · Segment subtitles")
            sources, l2_hit = _run_segmentation(work, doc, mode, protected=protected_inputs)
            report_progress("L3 · Translate subtitles")
            translated, l3_hit = _run_translation(
                work, sources, doc.duration_ms, backend=backend, model=model, base_url=base_url,
                batch_size=batch_size, reasoning_effort=reasoning_effort, glossary=glossary_entries,
                unload_after=unload_after, force_translate=force_translate, protected=protected_inputs,
            )
            report_progress("L4 · Export subtitles")
            outputs, l4_hit = _render(
                work, source, translated, sources, srt_format=srt_format, style=style,
                margin_v=margin_v, font=font, max_cue_chars=max_cue_chars, resolution=resolution,
                out_dir=out_dir, reuse=True, protected=protected_inputs,
            )
            burned = None
            if burn:
                report_progress("Burn · Encode video")
                burned = _burn(video, work, ass=outputs["ass"],
                               out=outputs["ass"].with_suffix(".subja.mp4"), verify_ass_packets=True)
        except (Exception, KeyboardInterrupt):
            manifest = work.read_manifest()
            work.write_manifest({**manifest, "status": "incomplete"})
            raise
        manifest = work.read_manifest()
        work.write_manifest({**manifest, "status": "complete"})
        hits = tuple(name for name, hit in zip(LAYER_ORDER, (l1_hit, l2_hit, l3_hit, l4_hit)) if hit)
        return PipelineResult(work.root, outputs, hits, burned)


def _work_for(input_path, work_dir) -> WorkDir:
    source = Path(input_path)
    if work_dir is None and (source.is_dir() or source.name.endswith(".work")):
        return WorkDir(source)
    return WorkDir(resolve_work_dir(source, work_dir))


def render_pipeline(
    input_path: str | Path, *, work_dir=None, srt_format="both", style="default", margin_v=None,
    font=None, max_cue_chars=None, resolution=None, out_dir=None,
) -> PipelineResult:
    """Export L3 translations with new presentation options and zero inference."""
    work = _work_for(input_path, work_dir)
    if not work.root.is_dir():
        raise PipelineError("Missing L3 translations. Run subja run first.")
    with ExitStack() as stack:
        try:
            stack.enter_context(work.lock(create=False))
        except WorkDirNotFoundError:
            raise PipelineError("Missing L3 translations. Run subja run first.") from None
        if not work.manifest_path.is_file():
            raise PipelineError("Missing or invalid L3 translations. Run subja run first.")
        manifest = work.read_manifest()
        entry = manifest["layers"].get("l3_translate")
        binding = entry.get("binding_hash") if isinstance(entry, dict) else None
        if not isinstance(binding, str) or not binding:
            raise PipelineError("Missing or invalid L3 translations. Run subja run first.")
        translated = work.load_translated_units(expected_binding_hash=binding)
        if translated is None:
            raise PipelineError("Missing or invalid L3 translations. Run subja run first.")
        input_info = manifest.get("input", {})
        source = Path(input_path)
        if source.resolve() == work.root.resolve():
            recorded = input_info.get("path")
            source = Path(recorded) if recorded else source.with_name(source.name.removesuffix(".work"))
        sources = work.load_source_units()
        if sources and sources.source_digest != translated.source_digest:
            sources = None
        outputs, _ = _render(
            work, source, translated, sources, srt_format=srt_format, style=style,
            margin_v=margin_v, font=font, max_cue_chars=max_cue_chars, resolution=resolution,
            out_dir=out_dir, protected=(Path(input_info["srt_path"]),) if "srt_path" in input_info else (),
        )
    return PipelineResult(work.root, outputs)


def _burn(video: Path, work: WorkDir, *, ass=None, out=None, crf=23, preset="veryfast",
          threads=0, audio_codec="aac", verify_ass_packets=True) -> Path:
    if not video.is_file() or video.suffix.lower() == ".srt":
        raise PipelineError("Burn requires an existing video file.")
    if ass is None:
        cached_ass = work.l4_dir / f"{video.stem}.ass"
        ass = cached_ass if cached_ass.is_file() else video.with_suffix(".ass")
    ass = Path(ass)
    if not ass.is_file():
        raise PipelineError("ASS file is missing. Run subja render or specify --ass.")
    if verify_ass_packets:
        dialogue = [line for line in ass.read_text(encoding="utf-8-sig").splitlines()
                    if line.startswith("Dialogue:")]
        if any(",Bar," in line for line in dialogue) and media.count_ass_packets(ass) != len(dialogue):
            raise PipelineError("Bottom-bar ASS packet count differs from its event count.")
    # The media adapter preflights the filter before encoding.
    return media.burn_subtitles(
        video, ass, out if out is not None else video.with_suffix(".subja.mp4"),
        crf=crf, preset=preset, threads=threads, audio_codec=audio_codec,
    )


def burn_pipeline(
    video: str | Path, *, ass=None, work_dir=None, out=None, crf=23, preset="veryfast",
    threads=0, audio_codec="aac", verify_ass_packets=True,
) -> Path:
    """Encode a video using an explicit ASS or the latest cached/local ASS."""
    video = Path(video)
    work = WorkDir(resolve_work_dir(video, work_dir))
    with ExitStack() as stack:
        if work.root.is_dir():
            try:
                stack.enter_context(work.lock(create=False))
            except WorkDirNotFoundError:
                pass
        return _burn(video, work, ass=ass, out=out, crf=crf, preset=preset,
                     threads=threads, audio_codec=audio_codec, verify_ass_packets=verify_ass_packets)


def _doctor_path(resolve, *args) -> dict:
    try:
        return {"available": True, "path": str(resolve(*args))}
    except (OSError, ValueError) as exc:
        return {"available": False, "error": str(exc)}


def _doctor_endpoint(resolve, override, endpoint, headers=None) -> dict:
    try:
        url = resolve(override)
    except ValueError as exc:
        return {"configured": False, "reachable": False, "error": str(exc)}
    try:
        response = httpx.get(f"{url}{endpoint}", headers=headers, timeout=5)
        return {"configured": True, "url": url, "reachable": response.is_success,
                "status_code": response.status_code}
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        return {"configured": True, "url": url, "reachable": False, "error": str(exc)}


def run_doctor(*, ollama_url=None, openai_base_url=None, whisper_bin=None) -> dict:
    """Check executables, model files, fonts and HTTP metadata endpoints."""
    ffmpeg = _doctor_path(resolve_executable, "ffmpeg")
    ffmpeg["subtitles_filter"] = False
    if ffmpeg["available"]:
        try:
            ffmpeg["subtitles_filter"] = media.check_subtitles_filter(ffmpeg=ffmpeg["path"])
        except (OSError, media.MediaError) as exc:
            ffmpeg["filter_error"] = str(exc)
    ollama_status = _doctor_endpoint(resolve_ollama_url, ollama_url, "/api/tags")
    ollama_status["cache_ram_disabled"] = os.environ.get("LLAMA_ARG_CACHE_RAM") == "0"
    if not ollama_status["cache_ram_disabled"]:
        ollama_status["hint"] = "Set LLAMA_ARG_CACHE_RAM=0 in the Ollama service environment."
    key = get_openai_api_key()
    openai_status = _doctor_endpoint(
        resolve_openai_base_url, openai_base_url, "/models",
        headers={"Authorization": f"Bearer {key}"} if key else None,
    )
    openai_status.update(
        api_key_configured=bool(key),
        SUBJA_OPENAI_API_KEY=bool(os.environ.get("SUBJA_OPENAI_API_KEY", "").strip()),
        OPENAI_API_KEY=bool(os.environ.get("OPENAI_API_KEY", "").strip()),
    )
    fonts = available_cjk_fonts()
    name, scale = detect_cjk_font(available_fonts=fonts)
    return _safe_data({
        "ffmpeg": ffmpeg, "ffprobe": _doctor_path(resolve_executable, "ffprobe"),
        "whisper_cli": _doctor_path(resolve_whisper_bin, whisper_bin),
        "whisper_model": _doctor_path(resolve_whisper_model),
        "vad_model": _doctor_path(resolve_vad_model),
        "ollama": ollama_status, "openai": openai_status,
        "cjk_font": {"name": name, "scale": scale, "available": fonts},
    })


def clean_work_dir(
    input_path: str | Path, *, work_dir=None, layer="l4", all=False, dry_run=False, yes=False,
    confirm: Callable[[list[Path]], bool] | None = None,
) -> list[Path]:
    """Preview or remove cache layers, with cascade, while holding the work lock."""
    work = _work_for(input_path, work_dir)
    layers = ("l1", "l2", "l3", "l4")
    if layer not in (*layers, "all"):
        raise PipelineError("Invalid cache layer.")

    def validate_work_dir() -> None:
        if work.root.is_symlink():
            raise PipelineError("Clean requires a work directory, not a symbolic link.")
        if not work.root.is_dir():
            raise PipelineError("Clean requires a valid subja work directory. The directory does not exist.")
        if not work.manifest_path.is_file():
            raise PipelineError("Clean requires a valid subja work directory with manifest.json.")
        try:
            work.read_manifest()
        except CacheCorruptionError as exc:
            raise PipelineError(redact_secrets(f"Clean requires a valid subja work directory. {exc}")) from None

    validate_work_dir()
    start = 0 if layer == "all" else layers.index(layer)
    with work.entry_lock():
        validate_work_dir()
        with work.lock(entry_locked=True, create=False):
            if all:
                known = {*LAYER_ORDER, work.manifest_path.name, work.lock_path.name}
                prefix = f"{work.manifest_path.name}.tmp."
                if any(path.name not in known and not (
                    path.name.startswith(prefix) and path.name.removeprefix(prefix).isdecimal()
                ) for path in work.root.iterdir()):
                    raise PipelineError("Work directory contains unrelated files. Clean individual layers instead.")
            paths = [work.root] if all else [
                path for name in LAYER_ORDER[start:]
                if (path := work.root / name).exists() or path.is_symlink()
            ]
            if dry_run or not paths:
                return paths
            if not (yes or (confirm and confirm(paths))):
                raise PipelineError("Cleanup declined. Use --yes to confirm non-interactively.")
            if all:
                for path in work.root.iterdir():
                    if path != work.lock_path:
                        _remove(path)
            else:
                work.invalidate_layer(LAYER_ORDER[start])
                for path in paths:
                    _remove(path)
        if all:
            work.lock_path.unlink(missing_ok=True)
            work.root.rmdir()
        return paths
