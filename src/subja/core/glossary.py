"""Glossary and ASR-prompt validation (pure functions)."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any

from subja.core.segment import strip_punctuation

MODEL_CONTROL_TOKENS = ("<bos>", "<eos>", "<start_of_turn>", "<end_of_turn>", "<|im_start|>", "<|im_end|>")
MAX_GLOSSARY_ENTRIES = 40
GLOSSARY_LIMITS = {"src": 64, "dst": 64, "note": 40}
ASR_PROMPT_LIMITS = {"ja": 80, "en": 120}


class GlossaryError(ValueError):
    """Raised for an invalid glossary or ASR prompt."""


def clean_text(text: str) -> str:
    """Drop control characters (keeping whitespace) and collapse whitespace runs."""
    return " ".join(
        "".join(ch for ch in text if ch.isspace() or unicodedata.category(ch) != "Cc").split()
    )


def sanitize_asr_prompt(text: str | None, language: str) -> str | None:
    """Clean a Whisper vocabulary hint: strip URLs/control chars, cap length, trim punctuation."""
    if text is None:
        return None
    if not isinstance(text, str):
        raise GlossaryError("INVALID_ASR_PROMPT")
    text = re.sub(r"https?://\S+|www\.\S+", "", clean_text(text), flags=re.I)
    limit = ASR_PROMPT_LIMITS["ja"] if language == "ja" else ASR_PROMPT_LIMITS["en"]
    text = strip_punctuation(clean_text(text))
    return strip_punctuation(text[:limit]) or None


def normalize_glossary(
    raw: Any,
    *,
    max_entries: int = MAX_GLOSSARY_ENTRIES,
    strict: bool = False,
) -> list[dict[str, str]]:
    """Validate a parsed glossary list and return normalized ``{src, dst[, note]}`` entries.

    Entries with a repeated ``src`` or an empty ``src``/``dst`` are skipped. Valid entries
    beyond ``max_entries`` are ignored, or rejected when ``strict`` is true.
    """
    if not isinstance(raw, list):
        raise GlossaryError("INVALID_GLOSSARY: expected a JSON list")
    glossary: list[dict[str, str]] = []
    seen: set[str] = set()
    for position, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise GlossaryError(f"INVALID_GLOSSARY: entry {position} must be an object")
        entry: dict[str, str] = {}
        for key, limit in GLOSSARY_LIMITS.items():
            value = item.get(key)
            if key == "note" and value is None:
                continue
            if not isinstance(value, str):
                raise GlossaryError(f"INVALID_GLOSSARY: entry {position} field {key!r} must be a string")
            value = clean_text(value)
            if len(value) > limit:
                raise GlossaryError(
                    f"INVALID_GLOSSARY: entry {position} field {key!r} exceeds {limit} characters"
                )
            if any(token in value for token in MODEL_CONTROL_TOKENS):
                raise GlossaryError(
                    f"INVALID_GLOSSARY: entry {position} field {key!r} contains a model control token"
                )
            if value or key != "note":
                entry[key] = value
        if not (entry["src"] and entry["dst"]) or entry["src"] in seen:
            continue
        if len(glossary) >= max_entries:
            if strict:
                raise GlossaryError(f"INVALID_GLOSSARY: more than {max_entries} entries")
            continue
        glossary.append(entry)
        seen.add(entry["src"])
    return glossary


def format_glossary_section(glossary: Sequence[Mapping[str, str]] | None, heading: str) -> str:
    """Render a prompt glossary block; empty glossary yields an empty string."""
    if not glossary:
        return ""
    terms = "\n".join(
        f"{item['src']} -> {item['dst']}" + (f" ({item['note']})" if item.get("note") else "")
        for item in glossary
    )
    return f"\n{heading}:\n{terms}"
