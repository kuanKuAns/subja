"""Shared builders for synthetic Whisper payloads (fictional sample text only)."""

from __future__ import annotations

from typing import Any

from subja.core.timeline import build_asr_document
from subja.schema import AsrDocument


def token(text: str, start: int, end: int, token_id: int = 1000) -> dict[str, Any]:
    return {"text": text, "id": token_id, "offsets": {"from": start, "to": end}}


def segment(
    tokens: list[tuple[str, int, int]],
    seg_from: int | None = None,
    seg_to: int | None = None,
    text: str | None = None,
) -> dict[str, Any]:
    start = tokens[0][1] if seg_from is None else seg_from
    end = tokens[-1][2] if seg_to is None else seg_to
    return {
        "offsets": {"from": start, "to": end},
        "text": text if text is not None else "".join(t[0] for t in tokens),
        "tokens": [token(*t) for t in tokens],
    }


def payload(*segments: dict[str, Any]) -> dict[str, Any]:
    return {"transcription": list(segments)}


def document(
    *segments: dict[str, Any],
    language: str = "ja",
    vad_map: list[tuple[int, int, int, int]] | None = None,
) -> AsrDocument:
    return build_asr_document(payload(*segments), language, vad_map=vad_map)
