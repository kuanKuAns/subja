"""Work directory layout, filelock locking, atomic writes, and SHA-256 cache binding."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import filelock

from subja.schema import (
    AsrDocument,
    SchemaError,
    SourceUnit,
    SourceUnitsDocument,
    TranslatedUnit,
    TranslatedUnitsDocument,
    TranslationBatchDocument,
    dumps_strict_json,
    read_json_file,
    validate_translated_alignment,
)

MANIFEST_SCHEMA_VERSION = "subja.manifest.v1"
LAYER_ORDER: tuple[str, ...] = ("l1_asr", "l2_segment", "l3_translate", "l4_render")
_BATCH_FILENAME_RE = re.compile(r"^batch_(\d{4,})\.json$")


class CacheError(RuntimeError):
    """Base error for work directory and cache operations."""


class WorkDirLockError(CacheError):
    """Raised when the exclusive .subja.lock is already held by another process/holder."""


class WorkDirNotFoundError(CacheError):
    """Raised when an operation requires an existing work directory."""


class CacheCorruptionError(CacheError):
    """Raised when cached files violate strict JSON, schema, or integrity checks."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Atomic File Writes
# ---------------------------------------------------------------------------


def _best_effort_fsync_dir(directory: Path) -> None:
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def atomic_write_bytes(target: Path | str, data: bytes) -> Path:
    """Atomically write bytes via <name>.tmp.<pid> -> flush -> fsync -> os.replace."""
    target_path = Path(target)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.parent / f"{target_path.name}.tmp.{os.getpid()}"
    try:
        with open(tmp_path, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
        _best_effort_fsync_dir(target_path.parent)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target_path


def atomic_write_text(
    target: Path | str,
    text: str,
    *,
    encoding: str = "utf-8",
) -> Path:
    """Atomically write UTF-8 text to target."""
    return atomic_write_bytes(target, text.encode(encoding))


def atomic_write_json(
    target: Path | str,
    data: Any,
    *,
    indent: int | None = 2,
    sort_keys: bool = False,
) -> Path:
    """Strictly serialize JSON (allow_nan=False) and atomically write to target."""
    serialized = dumps_strict_json(data, indent=indent, sort_keys=sort_keys) + "\n"
    return atomic_write_text(target, serialized, encoding="utf-8")


# ---------------------------------------------------------------------------
# Stable SHA-256 Hashing & Binding Key Builders
# ---------------------------------------------------------------------------


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def sha256_file(path: Path | str, *, chunk_size: int = 1024 * 1024) -> str:
    file_path = Path(path)
    digest = hashlib.sha256()
    with open(file_path, "rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def sha256_canonical_json(payload: Any) -> str:
    canonical = dumps_strict_json(
        payload,
        indent=None,
        sort_keys=True,
        separators=(",", ":"),
        max_bytes=None,
    )
    return sha256_text(canonical)


def compute_source_digest(units: Sequence[SourceUnit]) -> str:
    """Compute stable SHA-256 over L2 source units (id, index, start_ms, end_ms, text, language, mode)."""
    payload = [
        {
            "id": u.id,
            "index": u.index,
            "start_ms": u.start_ms,
            "end_ms": u.end_ms,
            "text": u.text,
            "language": u.language,
            "mode": u.mode,
        }
        for u in units
    ]
    return sha256_canonical_json(payload)


def compute_binding_hash(layer: str, params: Mapping[str, Any]) -> str:
    if layer not in LAYER_ORDER:
        raise CacheError(f"Unknown cache layer {layer!r}; expected one of {LAYER_ORDER}")
    return sha256_canonical_json({"layer": layer, "params": dict(params)})


def compute_l1_binding_hash(
    *,
    input_sha256: str,
    input_kind: Literal["video", "srt"],
    language: str,
    whisper_model: str,
    whisper_params: Mapping[str, Any],
    vad_model: str,
    asr_prompt_sha256: str,
) -> str:
    return compute_binding_hash(
        "l1_asr",
        {
            "input_sha256": input_sha256,
            "input_kind": input_kind,
            "language": language,
            "whisper_model": whisper_model,
            "whisper_params": dict(whisper_params),
            "vad_model": vad_model,
            "asr_prompt_sha256": asr_prompt_sha256,
        },
    )


def compute_l2_binding_hash(
    *,
    asr_doc_sha256: str,
    language: str,
    mode: str,
) -> str:
    return compute_binding_hash(
        "l2_segment",
        {
            "asr_doc_sha256": asr_doc_sha256,
            "language": language,
            "mode": mode,
        },
    )


def compute_l3_binding_hash(
    *,
    source_digest: str,
    backend: str,
    model: str,
    batch_size: int,
    reasoning_effort: str,
    glossary_sha256: str,
    prompt_version: str,
) -> str:
    return compute_binding_hash(
        "l3_translate",
        {
            "source_digest": source_digest,
            "backend": backend,
            "model": model,
            "batch_size": batch_size,
            "reasoning_effort": reasoning_effort,
            "glossary_sha256": glossary_sha256,
            "prompt_version": prompt_version,
        },
    )


def compute_l4_binding_hash(
    *,
    translated_sha256: str,
    srt_format: str,
    style: str,
    margin_v: int | None,
    font: str | None,
    max_cue_chars: int,
    resolution: str,
) -> str:
    return compute_binding_hash(
        "l4_render",
        {
            "translated_sha256": translated_sha256,
            "srt_format": srt_format,
            "style": style,
            "margin_v": margin_v,
            "font": font,
            "max_cue_chars": max_cue_chars,
            "resolution": resolution,
        },
    )


# ---------------------------------------------------------------------------
# WorkDir Manager & 4-Layer Cache
# ---------------------------------------------------------------------------


def resolve_work_dir(
    input_path: Path | str,
    work_dir: Path | str | None = None,
) -> Path:
    """Resolve default <input>.work/ sibling directory or explicit override."""
    if work_dir is not None:
        return Path(work_dir)
    p = Path(input_path)
    return p.parent / f"{p.name}.work"


class WorkDir:
    """Manages <video>.work/ four-layer directory structure, filelock, and typed caches."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)

    # --- Layout paths ---

    @property
    def lock_path(self) -> Path:
        return self.root / ".subja.lock"

    @property
    def manifest_path(self) -> Path:
        return self.root / "manifest.json"

    @property
    def l1_dir(self) -> Path:
        return self.root / "l1_asr"

    @property
    def media_json_path(self) -> Path:
        return self.l1_dir / "media.json"

    @property
    def audio_wav_path(self) -> Path:
        return self.l1_dir / "audio.wav"

    @property
    def whisper_native_json_path(self) -> Path:
        return self.l1_dir / "whisper.native.json"

    @property
    def whisper_log_path(self) -> Path:
        return self.l1_dir / "whisper.log"

    @property
    def asr_doc_path(self) -> Path:
        return self.l1_dir / "asr_doc.json"

    @property
    def l2_dir(self) -> Path:
        return self.root / "l2_segment"

    @property
    def source_units_path(self) -> Path:
        return self.l2_dir / "source_units.json"

    @property
    def l3_dir(self) -> Path:
        return self.root / "l3_translate"

    @property
    def batches_dir(self) -> Path:
        return self.l3_dir / "batches"

    @property
    def translated_path(self) -> Path:
        return self.l3_dir / "translated.json"

    @property
    def qc_path(self) -> Path:
        return self.l3_dir / "qc.json"

    @property
    def usage_path(self) -> Path:
        return self.l3_dir / "usage.json"

    @property
    def l4_dir(self) -> Path:
        return self.root / "l4_render"

    @property
    def render_manifest_path(self) -> Path:
        return self.l4_dir / "render_manifest.json"

    def batch_path(self, batch_index: int) -> Path:
        if isinstance(batch_index, bool) or not isinstance(batch_index, int) or batch_index < 0:
            raise CacheError(f"batch_index must be a non-negative int, got {batch_index!r}")
        return self.batches_dir / f"batch_{batch_index:04d}.json"

    # --- Locking & Layout ---

    def _default_manifest(self) -> dict[str, Any]:
        return {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "created_at": _utc_now_iso(),
            "updated_at": _utc_now_iso(),
            "layers": {layer: None for layer in LAYER_ORDER},
        }

    def ensure_layout(self) -> None:
        """Create 4-layer directory layout and initialize manifest.json idempotently."""
        self.root.mkdir(parents=True, exist_ok=True)
        self.l1_dir.mkdir(parents=True, exist_ok=True)
        self.l2_dir.mkdir(parents=True, exist_ok=True)
        self.batches_dir.mkdir(parents=True, exist_ok=True)
        self.l4_dir.mkdir(parents=True, exist_ok=True)
        if not self.manifest_path.exists():
            atomic_write_json(self.manifest_path, self._default_manifest())

    @contextmanager
    def entry_lock(self) -> Iterator[None]:
        """Keep the lock namespace stable while a work directory is removed."""
        root = self.root.resolve()
        gate = root.with_name(f".{root.name}.subja.lock")
        root.parent.mkdir(parents=True, exist_ok=True)
        try:
            with filelock.FileLock(str(gate), timeout=0):
                yield
        except filelock.Timeout as exc:
            raise WorkDirLockError(f"Work directory is already locked: {self.root}") from exc

    @contextmanager
    def lock(self, *, entry_locked: bool = False, create: bool = True) -> Iterator[WorkDir]:
        """Acquire non-blocking cross-platform exclusive lock on .subja.lock."""
        with nullcontext() if entry_locked else self.entry_lock():
            if create:
                self.root.mkdir(parents=True, exist_ok=True)
            elif not self.root.is_dir():
                raise WorkDirNotFoundError(f"Work directory does not exist: {self.root}")
            fl = filelock.FileLock(str(self.lock_path), timeout=0)
            try:
                fl.acquire(timeout=0)
            except filelock.Timeout as exc:
                raise WorkDirLockError(
                    f"Work directory is already locked by another process: {self.lock_path}"
                ) from exc
        try:
            yield self
        finally:
            if fl.is_locked:
                fl.release()

    # --- Manifest & Binding Validation ---

    def _resolve_relative_artifact(self, rel_path: str) -> Path | None:
        if not isinstance(rel_path, str) or not rel_path:
            return None
        p = Path(rel_path)
        if p.is_absolute():
            return None
        resolved_root = self.root.resolve()
        candidate = (resolved_root / p).resolve()
        try:
            candidate.relative_to(resolved_root)
        except ValueError:
            return None
        return candidate

    def read_manifest(self) -> dict[str, Any]:
        if not self.manifest_path.exists():
            return self._default_manifest()
        try:
            data = read_json_file(self.manifest_path)
        except SchemaError as exc:
            raise CacheCorruptionError(f"Corrupted manifest.json: {exc}") from exc
        if not isinstance(data, dict):
            raise CacheCorruptionError("manifest.json root must be a JSON object")
        if data.get("schema_version") != MANIFEST_SCHEMA_VERSION:
            raise CacheCorruptionError(
                f"Unsupported manifest schema_version: {data.get('schema_version')!r}"
            )
        layers = data.get("layers")
        if not isinstance(layers, dict):
            raise CacheCorruptionError("manifest.json 'layers' must be an object")
        for layer in LAYER_ORDER:
            layers.setdefault(layer, None)
        return data

    def write_manifest(self, manifest: Mapping[str, Any]) -> None:
        payload = dict(manifest)
        payload["schema_version"] = MANIFEST_SCHEMA_VERSION
        payload["updated_at"] = _utc_now_iso()
        atomic_write_json(self.manifest_path, payload)

    def record_layer_state(
        self,
        layer: str,
        *,
        binding_hash: str,
        artifact_path: Path,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if layer not in LAYER_ORDER:
            raise CacheError(f"Unknown layer {layer!r}")
        if not binding_hash:
            raise CacheError("binding_hash must be non-empty")
        resolved_root = self.root.resolve()
        resolved_artifact = artifact_path.resolve()
        try:
            rel_path = resolved_artifact.relative_to(resolved_root).as_posix()
        except ValueError as exc:
            raise CacheError(
                f"Artifact {artifact_path} must reside inside work directory {self.root}"
            ) from exc

        artifact_sha = sha256_file(resolved_artifact)
        manifest = self.read_manifest()
        entry: dict[str, Any] = {
            "binding_hash": binding_hash,
            "artifact_path": rel_path,
            "artifact_sha256": artifact_sha,
            "updated_at": _utc_now_iso(),
        }
        if extra:
            entry["extra"] = dict(extra)
        manifest["layers"][layer] = entry
        self.write_manifest(manifest)
        return manifest

    def is_layer_valid(self, layer: str, expected_binding_hash: str) -> bool:
        """Check whether layer matches expected binding_hash and artifact SHA-256 on disk."""
        if layer not in LAYER_ORDER:
            raise CacheError(f"Unknown layer {layer!r}")
        if not expected_binding_hash or not self.manifest_path.exists():
            return False
        try:
            manifest = self.read_manifest()
        except CacheCorruptionError:
            return False
        entry = manifest["layers"].get(layer)
        if not isinstance(entry, dict):
            return False
        if entry.get("binding_hash") != expected_binding_hash:
            return False
        rel_path = entry.get("artifact_path")
        expected_sha = entry.get("artifact_sha256")
        if not isinstance(expected_sha, str) or not expected_sha:
            return False
        artifact = self._resolve_relative_artifact(rel_path)
        if artifact is None or not artifact.is_file():
            return False
        return sha256_file(artifact) == expected_sha

    def invalidate_layer(self, layer: str, *, cascade: bool = True) -> None:
        if layer not in LAYER_ORDER:
            raise CacheError(f"Unknown layer {layer!r}")
        if not self.manifest_path.exists():
            return
        manifest = self.read_manifest()
        start_idx = LAYER_ORDER.index(layer)
        targets = LAYER_ORDER[start_idx:] if cascade else (layer,)
        for name in targets:
            manifest["layers"][name] = None
        self.write_manifest(manifest)

    # --- L1: ASR Document ---

    def save_asr_document(self, doc: AsrDocument, *, binding_hash: str) -> Path:
        self.ensure_layout()
        atomic_write_json(self.asr_doc_path, doc.to_dict())
        self.record_layer_state(
            "l1_asr",
            binding_hash=binding_hash,
            artifact_path=self.asr_doc_path,
        )
        return self.asr_doc_path

    def load_asr_document(
        self,
        *,
        expected_binding_hash: str | None = None,
    ) -> AsrDocument | None:
        if expected_binding_hash is not None and not self.is_layer_valid(
            "l1_asr", expected_binding_hash
        ):
            return None
        if not self.asr_doc_path.is_file():
            return None
        try:
            raw = read_json_file(self.asr_doc_path)
            return AsrDocument.from_dict(raw)
        except SchemaError as exc:
            raise CacheCorruptionError(f"Invalid asr_doc.json: {exc}") from exc

    # --- L2: Source Units ---

    def save_source_units(
        self,
        doc: SourceUnitsDocument,
        *,
        binding_hash: str | None = None,
    ) -> Path:
        self.ensure_layout()
        computed_digest = compute_source_digest(doc.units)
        effective_digest = doc.source_digest or computed_digest
        if doc.source_digest and doc.source_digest != computed_digest:
            raise CacheError(
                f"SourceUnitsDocument.source_digest mismatch: "
                f"{doc.source_digest} != {computed_digest}"
            )
        effective_binding = binding_hash or doc.binding_hash
        if not effective_binding:
            raise CacheError("binding_hash must be provided to save_source_units")
        normalized = SourceUnitsDocument(
            language=doc.language,
            mode=doc.mode,
            units=doc.units,
            pause_anchors_ms=doc.pause_anchors_ms,
            source_digest=effective_digest,
            binding_hash=effective_binding,
            schema_version=doc.schema_version,
        )
        atomic_write_json(self.source_units_path, normalized.to_dict())
        self.record_layer_state(
            "l2_segment",
            binding_hash=effective_binding,
            artifact_path=self.source_units_path,
            extra={"source_digest": effective_digest, "unit_count": len(doc.units)},
        )
        return self.source_units_path

    def load_source_units(
        self,
        *,
        expected_binding_hash: str | None = None,
    ) -> SourceUnitsDocument | None:
        if expected_binding_hash is not None and not self.is_layer_valid(
            "l2_segment", expected_binding_hash
        ):
            return None
        if not self.source_units_path.is_file():
            return None
        try:
            raw = read_json_file(self.source_units_path)
            doc = SourceUnitsDocument.from_dict(raw)
        except SchemaError as exc:
            raise CacheCorruptionError(f"Invalid source_units.json: {exc}") from exc

        expected_digest = compute_source_digest(doc.units)
        if doc.source_digest and doc.source_digest != expected_digest:
            raise CacheCorruptionError(
                f"source_units.json source_digest mismatch: "
                f"{doc.source_digest} != {expected_digest}"
            )
        if expected_binding_hash is not None and doc.binding_hash != expected_binding_hash:
            return None
        return doc

    # --- L3: Translation Batches & Commit ---

    def save_translation_batch(self, batch: TranslationBatchDocument) -> Path:
        self.ensure_layout()
        target = self.batch_path(batch.batch_index)
        atomic_write_json(target, batch.to_dict())
        return target

    def load_translation_batch(
        self,
        batch_index: int,
        *,
        expected_binding_hash: str | None = None,
    ) -> TranslationBatchDocument | None:
        target = self.batch_path(batch_index)
        if not target.is_file():
            return None
        try:
            raw = read_json_file(target)
            doc = TranslationBatchDocument.from_dict(raw)
        except SchemaError as exc:
            raise CacheCorruptionError(f"Invalid {target.name}: {exc}") from exc
        if doc.batch_index != batch_index:
            raise CacheCorruptionError(
                f"Batch filename index {batch_index} != payload batch_index {doc.batch_index}"
            )
        if expected_binding_hash is not None and doc.binding_hash != expected_binding_hash:
            return None
        return doc

    def _translation_batch_files(self) -> Iterator[tuple[int, Path]]:
        if not self.batches_dir.is_dir():
            return
        for entry in self.batches_dir.glob("batch_*.json"):
            match = _BATCH_FILENAME_RE.fullmatch(entry.name)
            if match and (entry.is_file() or entry.is_symlink()):
                yield int(match.group(1)), entry

    @staticmethod
    def _parse_translation_batch(
        raw: Any, file_idx: int, entry: Path, expected_binding_hash: str,
    ) -> TranslationBatchDocument | None:
        if isinstance(raw, dict) and raw.get("binding_hash") != expected_binding_hash:
            return None
        try:
            doc = TranslationBatchDocument.from_dict(raw)
        except SchemaError as exc:
            raise CacheCorruptionError(f"Invalid batch file {entry.name}: {exc}") from exc
        if doc.batch_index != file_idx:
            raise CacheCorruptionError(
                f"Batch file {entry.name} has mismatched batch_index={doc.batch_index}"
            )
        return doc

    def load_completed_translation_batches(
        self,
        *,
        expected_binding_hash: str,
    ) -> list[TranslationBatchDocument]:
        """Load all valid batch_XXXX.json files matching expected_binding_hash in order."""
        if not expected_binding_hash:
            raise CacheError("expected_binding_hash must be non-empty")
        batches: list[TranslationBatchDocument] = []
        for file_idx, entry in sorted(self._translation_batch_files()):
            try:
                raw = read_json_file(entry)
            except SchemaError as exc:
                raise CacheCorruptionError(f"Invalid batch file {entry.name}: {exc}") from exc
            doc = self._parse_translation_batch(raw, file_idx, entry, expected_binding_hash)
            if doc is not None:
                batches.append(doc)
        return batches

    def prune_stale_translation_batches(
        self, *, expected_binding_hash: str, max_batches: int | None = None,
    ) -> int:
        """Remove obsolete checkpoints while preserving batches for the current binding."""
        removed = 0
        for file_idx, entry in self._translation_batch_files():
            raw = None
            if max_batches is None or file_idx < max_batches:
                try:
                    raw = read_json_file(entry)
                except SchemaError:
                    pass
            if isinstance(raw, dict) and raw.get("binding_hash") == expected_binding_hash:
                continue
            entry.unlink()
            removed += 1
        return removed

    def clear_translation_batches(self) -> int:
        if not self.batches_dir.is_dir():
            return 0
        removed = 0
        for entry in self.batches_dir.iterdir():
            if entry.is_file() and _BATCH_FILENAME_RE.match(entry.name):
                entry.unlink()
                removed += 1
        return removed

    def commit_translated_units(
        self,
        *,
        sources: Sequence[SourceUnit],
        expected_binding_hash: str,
        source_digest: str | None = None,
    ) -> TranslatedUnitsDocument:
        """Assemble matching L3 batches, verify full 1-to-1 alignment, and atomically commit translated.json."""
        if not expected_binding_hash:
            raise CacheError("expected_binding_hash must be non-empty")
        self.ensure_layout()

        merged: list[TranslatedUnit] = []
        cursor = 0
        max_batches = 0
        gap = None
        for file_idx, entry in sorted(self._translation_batch_files()):
            try:
                raw = read_json_file(entry)
            except SchemaError as exc:
                # An unreadable higher-numbered checkpoint is obsolete after full coverage.
                if gap is None and cursor == len(sources) and file_idx >= max_batches:
                    continue
                raise CacheCorruptionError(f"Invalid batch file {entry.name}: {exc}") from exc
            batch = self._parse_translation_batch(raw, file_idx, entry, expected_binding_hash)
            if batch is None or gap is not None:
                continue
            if batch.start_unit_index != cursor:
                gap = batch
            else:
                merged.extend(batch.units)
                cursor = batch.end_unit_index
                max_batches = file_idx + 1

        if gap is not None:
            raise CacheError(
                f"Incomplete or non-contiguous L3 batches before batch {gap.batch_index}: "
                f"expected start_unit_index={cursor}, got {gap.start_unit_index}"
            )
        if cursor != len(sources):
            raise CacheError(
                f"Incomplete L3 batches: covered {cursor} of {len(sources)} source units"
            )

        try:
            validate_translated_alignment(sources, merged)
            effective_digest = source_digest or compute_source_digest(sources)
            doc = TranslatedUnitsDocument(
                units=tuple(merged),
                source_digest=effective_digest,
                binding_hash=expected_binding_hash,
            )
        except SchemaError as exc:
            raise CacheCorruptionError(f"Failed L3 alignment validation: {exc}") from exc

        atomic_write_json(self.translated_path, doc.to_dict())
        self.record_layer_state(
            "l3_translate",
            binding_hash=expected_binding_hash,
            artifact_path=self.translated_path,
            extra={"source_digest": effective_digest, "unit_count": len(doc.units)},
        )
        self.prune_stale_translation_batches(
            expected_binding_hash=expected_binding_hash, max_batches=max_batches,
        )
        return doc

    def load_translated_units(
        self,
        *,
        expected_binding_hash: str | None = None,
    ) -> TranslatedUnitsDocument | None:
        if expected_binding_hash is not None and not self.is_layer_valid(
            "l3_translate", expected_binding_hash
        ):
            return None
        if not self.translated_path.is_file():
            return None
        try:
            raw = read_json_file(self.translated_path)
            doc = TranslatedUnitsDocument.from_dict(raw)
        except SchemaError as exc:
            raise CacheCorruptionError(f"Invalid translated.json: {exc}") from exc
        if expected_binding_hash is not None and doc.binding_hash != expected_binding_hash:
            return None
        return doc


__all__ = [
    "CacheCorruptionError",
    "CacheError",
    "LAYER_ORDER",
    "MANIFEST_SCHEMA_VERSION",
    "WorkDir",
    "WorkDirLockError",
    "WorkDirNotFoundError",
    "atomic_write_bytes",
    "atomic_write_json",
    "atomic_write_text",
    "compute_binding_hash",
    "compute_l1_binding_hash",
    "compute_l2_binding_hash",
    "compute_l3_binding_hash",
    "compute_l4_binding_hash",
    "compute_source_digest",
    "resolve_work_dir",
    "sha256_bytes",
    "sha256_canonical_json",
    "sha256_file",
    "sha256_text",
]
