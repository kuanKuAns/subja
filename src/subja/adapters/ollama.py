"""Ollama's native chat endpoint."""

from __future__ import annotations

import os
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from threading import Event
from typing import Any

import httpx

from ..cache import WorkDir, atomic_write_json
from ..config import redact_secrets, resolve_model, resolve_ollama_url
from ..core.translator import parse_batch_translations
from ..schema import SourceUnit, TranslatedUnit
from ._translation import (
    TranslationCancelledError, TranslationError, Usage, check_cancelled, checked_batch_size,
    translate_batches,
)


def translate(
    sources: Sequence[SourceUnit], *, model: str | None = None, base_url: str | None = None,
    batch_size: int | None = None, glossary: Sequence[Mapping[str, str]] | None = None,
    work_dir: WorkDir | None = None, binding_hash: str | None = None,
    transport: httpx.BaseTransport | None = None, num_ctx: int = 8192,
    unload_after: bool = False,
    on_batch_progress: Callable[[int, int, bool, str], None] | None = None,
    cancel_event: Event | None = None,
) -> tuple[TranslatedUnit, ...]:
    try:
        check_cancelled(cancel_event)
        model = resolve_model(model)
        url = resolve_ollama_url(base_url)
        if type(num_ctx) is not int or num_ctx < 6144:
            raise ValueError("Ollama num_ctx must be at least 6144.")
        if batch_size is None:
            env_size = os.environ.get("SUBJA_OLLAMA_BATCH_SIZE", "").strip()
            batch_size = int(env_size) if env_size else (
                12 if sources and sources[0].mode == "sentence" else 15
            )
        batch_size = checked_batch_size(batch_size)
        options = {"temperature": 0.1, "num_ctx": num_ctx, "num_predict": 4096}
        template = {
            "model": model, "stream": False, "think": False, "format": "json",
            "keep_alive": "5m", "options": options,
        }
        usage = Usage()
        with httpx.Client(transport=transport, timeout=180) as client:
            def complete(payload: dict[str, Any], indices: list[int]) -> dict[int, str]:
                usage.requests_total += 1
                response = client.post(f"{url}/api/chat", json=payload)
                response.raise_for_status()
                data = response.json()
                if isinstance(data, dict):
                    prompt = data.get("prompt_eval_count")
                    completion = data.get("eval_count")
                    valid_prompt = type(prompt) is int and prompt >= 0
                    valid_completion = type(completion) is int and completion >= 0
                    usage.prompt_tokens += prompt if valid_prompt else 0
                    usage.completion_tokens += completion if valid_completion else 0
                    usage.total_tokens = usage.prompt_tokens + usage.completion_tokens
                    usage.usage_reported_requests += int(valid_prompt or valid_completion)
                return parse_batch_translations(data["message"]["content"], indices)

            try:
                return translate_batches(
                    sources, batch_size=batch_size, glossary=glossary, work_dir=work_dir,
                    binding_hash=binding_hash, template=template, complete=complete, usage=usage,
                    max_split_depth=None, retry_options={"options": {**options, "temperature": 0.05}},
                    on_batch_progress=on_batch_progress, cancel_event=cancel_event,
                )
            finally:
                if unload_after and not (cancel_event is not None and cancel_event.is_set()):
                    warning = None
                    try:
                        response = client.post(
                            f"{url}/api/generate", json={"model": model, "keep_alive": 0}, timeout=30,
                        )
                        if not response.is_success:
                            warning = f"Ollama model unload failed with HTTP {response.status_code}."
                    except (httpx.HTTPError, httpx.InvalidURL) as exc:
                        warning = f"Ollama model unload failed: {type(exc).__name__}: {exc}"
                    if warning is not None:
                        try:
                            warnings.warn(redact_secrets(warning), RuntimeWarning, stacklevel=2)
                        except RuntimeWarning:
                            # A warning promoted to an error must leave the translation outcome intact.
                            pass
                if work_dir is not None and binding_hash:
                    atomic_write_json(work_dir.usage_path, asdict(usage))
    except TranslationCancelledError:
        raise
    except (RuntimeError, ValueError, OSError, httpx.HTTPError, httpx.InvalidURL) as exc:
        raise TranslationError(redact_secrets(str(exc))) from None
