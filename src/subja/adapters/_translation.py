"""Batch orchestration shared by the two translation backends."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from threading import Event
from typing import Any

import httpx

from ..cache import WorkDir
from ..config import redact_secrets
from ..core.glossary import normalize_glossary
from ..core.translator import (
    build_batch_messages, build_retry_system_prompt, build_system_prompt,
    find_stray_english_words, prepare_translation_items,
)
from ..schema import (
    SourceUnit, TranslatedUnit, TranslationBatchDocument, validate_translated_alignment,
)


class TranslationError(RuntimeError):
    """A translation request or batch could not be completed."""


class TranslationCancelledError(TranslationError):
    """Translation was cancelled at a request or batch boundary."""


def check_cancelled(cancel_event: Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise TranslationCancelledError("Translation cancelled.")


@dataclass
class Usage:
    batches_initial: int = 0
    requests_total: int = 0
    retries_total: int = 0
    splits_total: int = 0
    dropped_fields: list[str] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    usage_reported_requests: int = 0


def checked_batch_size(value: int) -> int:
    if type(value) is not int:
        raise ValueError("Batch size must be an integer.")
    return min(50, max(1, value))


def translate_batches(
    sources: Sequence[SourceUnit], *,
    batch_size: int,
    glossary: Sequence[Mapping[str, str]] | None,
    work_dir: WorkDir | None,
    binding_hash: str | None,
    template: dict[str, Any],
    complete: Callable[[dict[str, Any], list[int]], dict[int, str]],
    usage: Usage,
    max_split_depth: int | None,
    retry_options: dict[str, Any],
    secrets: tuple[str, ...] = (),
    on_batch_progress: Callable[[int, int, bool, str], None] | None = None,
    cancel_event: Event | None = None,
) -> tuple[TranslatedUnit, ...]:
    check_cancelled(cancel_event)
    if (work_dir is None) != (binding_hash is None) or binding_hash == "":
        raise ValueError("Batch caching requires both work_dir and a non-empty binding_hash.")
    if not sources:
        return ()
    language, mode = sources[0].language, sources[0].mode
    if binding_hash is not None and redact_secrets(binding_hash, secrets) != binding_hash:
        raise ValueError("Translation binding hash contains a credential.")
    for index, source in enumerate(sources):
        if source.index != index or source.language != language or source.mode != mode:
            raise ValueError("Source units must have contiguous indices and a shared language and mode.")
        if redact_secrets(source.id, secrets) != source.id:
            raise ValueError("Source unit ID contains a credential.")
    glossary = normalize_glossary(list(glossary) if glossary is not None else [])
    system = build_system_prompt(language, glossary)
    retry_system = build_retry_system_prompt(glossary)
    source_texts = [redact_secrets(source.text, secrets) for source in sources]
    items = prepare_translation_items(source_texts)
    context_sources = [item["text"] for item in items]
    result: list[TranslatedUnit] = []
    context_translations: list[str] = []

    def append_units(units: Sequence[TranslatedUnit]) -> None:
        result.extend(units)
        context_translations.extend(unit.text for unit in units)

    def request(
        payload: dict[str, Any], indices: list[int], depth: int, attempts: int = 3,
    ) -> dict[int, str] | None:
        for attempt in range(attempts):
            check_cancelled(cancel_event)
            try:
                return complete(payload, indices)
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                reason = f"HTTP {status}"
                retryable = status == 429 or 500 <= status < 600
                splittable = status == 500
            except httpx.RequestError as exc:
                reason = f"{type(exc).__name__}: {exc}"
                retryable = True
                splittable = isinstance(exc, httpx.TimeoutException)
            except (KeyError, IndexError, ValueError, TypeError, RecursionError) as exc:
                reason = f"Invalid translation response: {exc}"
                retryable = splittable = True
            if not retryable:
                break
            if attempt + 1 < attempts:
                delay = 0.25 * 2 ** attempt
                if cancel_event is None:
                    time.sleep(delay)
                elif cancel_event.wait(delay):
                    raise TranslationCancelledError("Translation cancelled.")
                usage.retries_total += 1
        check_cancelled(cancel_event)
        if splittable and len(indices) > 1 and (max_split_depth is None or depth < max_split_depth):
            return None
        raise TranslationError(redact_secrets(reason, secrets))

    def translate_chunk(start: int, end: int, depth: int = 0) -> None:
        batch = items[start:end]
        payload = {
            **template,
            "messages": build_batch_messages(system, context_sources, context_translations, batch),
        }
        translated = request(payload, list(range(start, end)), depth)
        if translated is None:
            usage.splits_total += 1
            middle = start + (end - start) // 2
            translate_chunk(start, middle, depth + 1)
            translate_chunk(middle, end, depth + 1)
            return

        stray = find_stray_english_words(batch, translated, glossary) if language == "ja" else {}
        for index, words in stray.items():
            check_cancelled(cancel_event)
            single = [items[index]]
            clean_payload = {
                **template, **retry_options,
                "messages": [
                    {"role": "system", "content": retry_system},
                    {"role": "user", "content": json.dumps({"items": single}, ensure_ascii=False)},
                ],
            }
            try:
                fixed = request(clean_payload, [index], depth, attempts=1)
            except TranslationCancelledError:
                raise
            except TranslationError:
                continue
            if fixed is not None and len(find_stray_english_words(single, fixed, glossary).get(index, ())) < len(words):
                translated[index] = fixed[index]

        append_units([
            TranslatedUnit(
                id=source.id, index=source.index, start_ms=source.start_ms, end_ms=source.end_ms,
                source_text=source_texts[i], text=redact_secrets(translated[i], secrets),
                anchors=source.anchors, retried_stray_en=i in stray,
            )
            for i, source in enumerate(sources[start:end], start)
        ])

    batch_starts = range(0, len(sources), batch_size)
    usage.batches_initial = len(batch_starts)

    def report_batch(batch_index: int, cache_hit: bool) -> None:
        if on_batch_progress is not None:
            completed, total = batch_index + 1, len(batch_starts)
            outcome = "restored from cache" if cache_hit else "translated"
            message = redact_secrets(f"Batch {completed}/{total} {outcome}.", secrets)
            on_batch_progress(completed, total, cache_hit, message)
        check_cancelled(cancel_event)

    for batch_index, start in enumerate(batch_starts):
        check_cancelled(cancel_event)
        end = min(start + batch_size, len(sources))
        cached = work_dir.load_translation_batch(
            batch_index, expected_binding_hash=binding_hash,
        ) if work_dir is not None else None
        if cached is not None and (cached.start_unit_index, cached.end_unit_index) == (start, end):
            validate_translated_alignment(sources[start:end], cached.units)
            units = tuple(
                replace(
                    unit, source_text=redact_secrets(unit.source_text, secrets),
                    text=redact_secrets(unit.text, secrets),
                    qc_warnings=tuple(redact_secrets(warning, secrets) for warning in unit.qc_warnings),
                )
                for unit in cached.units
            )
            if tuple(unit.source_text for unit in units) == tuple(source_texts[start:end]):
                append_units(units)
                if units != cached.units:
                    work_dir.save_translation_batch(replace(cached, units=units))
                report_batch(batch_index, True)
                continue
        translate_chunk(start, end)
        if work_dir is not None:
            work_dir.save_translation_batch(TranslationBatchDocument(
                batch_index, start, end, binding_hash, tuple(result[start:end]),
            ))
        report_batch(batch_index, False)
    return tuple(result)
