"""Translation via OpenAI-compatible chat completions endpoints."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from threading import Event
from typing import Any

import httpx

from ..cache import WorkDir, atomic_write_json
from ..config import get_openai_api_key, redact_secrets, resolve_model, resolve_openai_base_url
from ..core.translator import parse_batch_translations
from ..schema import SourceUnit, TranslatedUnit
from ._translation import (
    TranslationCancelledError, TranslationError, Usage, check_cancelled, checked_batch_size,
    translate_batches,
)

CLOUD_MAX_SPLIT_DEPTH = 2


def _record_usage(data: Any, usage: Usage) -> None:
    if not isinstance(data, dict):
        return
    details = data.get("completion_tokens_details")
    reasoning_values = (
        details.get("reasoning_tokens") if isinstance(details, dict) else None,
        data.get("reasoning_tokens"),
        data.get("thoughts_token_count"),
    )
    reasoning = next((value for value in reasoning_values if type(value) is int and value >= 0), None)
    counts = {
        "prompt_tokens": data.get("prompt_tokens"), "completion_tokens": data.get("completion_tokens"),
        "reasoning_tokens": reasoning, "total_tokens": data.get("total_tokens"),
    }
    valid = {field: value for field, value in counts.items() if type(value) is int and value >= 0}
    for field, value in valid.items():
        setattr(usage, field, getattr(usage, field) + value)
    usage.usage_reported_requests += bool(valid)


def _unsupported_field(response: httpx.Response, payload: Mapping[str, Any]) -> str | None:
    fields = [field for field in ("reasoning_effort", "response_format") if field in payload]
    if response.status_code not in (400, 422) or not fields:
        return None
    body = response.content[:8192].lower()
    return next((field for field in fields if field.encode() in body), fields[0])


def translate(
    sources: Sequence[SourceUnit], *, model: str | None = None, base_url: str | None = None,
    batch_size: int | None = None, reasoning_effort: str = "",
    glossary: Sequence[Mapping[str, str]] | None = None,
    work_dir: WorkDir | None = None, binding_hash: str | None = None,
    transport: httpx.BaseTransport | None = None,
    on_batch_progress: Callable[[int, int, bool, str], None] | None = None,
    cancel_event: Event | None = None,
) -> tuple[TranslatedUnit, ...]:
    key = get_openai_api_key()
    secrets = (key,)
    try:
        check_cancelled(cancel_event)
        model = resolve_model(model, backend="openai")
        url = resolve_openai_base_url(base_url)
        if reasoning_effort not in ("", "low", "medium", "high"):
            raise ValueError("reasoning_effort must be empty, low, medium, or high.")
        batch_size = checked_batch_size(25 if batch_size is None else batch_size)
        template: dict[str, Any] = {
            "model": model, "temperature": 0.2, "response_format": {"type": "json_object"},
        }
        if reasoning_effort:
            template["reasoning_effort"] = reasoning_effort
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        usage = Usage()
        with httpx.Client(transport=transport, headers=headers, timeout=120) as client:
            def complete(payload: dict[str, Any], indices: list[int]) -> dict[int, str]:
                # payload is a new copy of the template for this batch, split, or clean retry.
                while True:
                    check_cancelled(cancel_event)
                    usage.requests_total += 1
                    response = client.post(f"{url}/chat/completions", json=payload)
                    field = _unsupported_field(response, payload)
                    if field is None:
                        response.raise_for_status()
                        break
                    del payload[field]
                    usage.retries_total += 1
                    if field not in usage.dropped_fields:
                        usage.dropped_fields.append(field)
                data = response.json()
                if isinstance(data, dict):
                    _record_usage(data.get("usage"), usage)
                return parse_batch_translations(
                    data["choices"][0]["message"]["content"], indices, allow_list=True,
                )

            try:
                return translate_batches(
                    sources, batch_size=batch_size, glossary=glossary, work_dir=work_dir,
                    binding_hash=binding_hash, template=template, complete=complete, usage=usage,
                    max_split_depth=CLOUD_MAX_SPLIT_DEPTH, retry_options={}, secrets=secrets,
                    on_batch_progress=on_batch_progress, cancel_event=cancel_event,
                )
            finally:
                if work_dir is not None and binding_hash:
                    atomic_write_json(work_dir.usage_path, asdict(usage))
    except TranslationCancelledError:
        raise
    except (RuntimeError, ValueError, OSError, httpx.HTTPError, httpx.InvalidURL) as exc:
        raise TranslationError(redact_secrets(str(exc), secrets)) from None
