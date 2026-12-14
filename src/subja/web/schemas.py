"""JSON request contracts for the local Web API."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator, model_validator

from subja.core.render import parse_resolution


def _nonblank(value: str) -> str:
    if not value.strip():
        raise ValueError("Expected a non-blank string.")
    return value


def _resolution(value: str) -> str:
    try:
        width, height = parse_resolution(value)
    except ValueError:
        raise ValueError("Expected a supported WxH resolution.") from None
    return f"{width}x{height}"


NonBlank = Annotated[str, AfterValidator(_nonblank)]
Resolution = Annotated[str, AfterValidator(_resolution)]
Index = Annotated[StrictInt, Field(ge=0)]


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _RenderOptions(_Request):
    srt_format: Literal["zh", "bilingual", "both"] = "both"
    style: Literal["default", "cc_box"] = "default"
    margin_v: StrictInt | None = Field(default=None, ge=0, le=300)
    font: str | None = None
    max_cue_chars: StrictInt | None = Field(default=None, ge=1)
    resolution: Resolution | None = None


class RunJobRequest(_RenderOptions):
    input_path: NonBlank | None = None
    from_srt: NonBlank | None = None
    language: Literal["ja", "en"] = "ja"
    mode: Literal["tight", "sentence"] = "tight"
    backend: Literal["ollama", "openai"] = "ollama"
    model: str | None = None
    ollama_url: str | None = None
    openai_base_url: str | None = None
    batch_size: StrictInt | None = Field(default=None, ge=1, le=50)
    reasoning_effort: Literal["", "low", "medium", "high"] = ""
    unload_after: StrictBool = False
    glossary_path: str | None = None
    asr_prompt: str | None = None
    threads: StrictInt = Field(default=4, ge=1)
    out_dir: str | None = None
    burn: StrictBool = False
    force_asr: StrictBool = False
    force_translate: StrictBool = False

    @model_validator(mode="after")
    def _require_input(self) -> RunJobRequest:
        if self.input_path is None and self.from_srt is None:
            raise ValueError("Provide input_path or from_srt.")
        return self


class BurnJobRequest(_Request):
    video_path: NonBlank
    ass_path: str | None = None
    out_path: str | None = None
    crf: StrictInt = Field(default=23, ge=0, le=51)
    preset: NonBlank = "veryfast"
    threads: StrictInt = Field(default=0, ge=0)
    audio_codec: NonBlank = "aac"


class PreviewRequest(_RenderOptions):
    target_path: NonBlank


class RenderRequest(PreviewRequest):
    out_dir: str | None = None


class UpdateTranslationsRequest(_Request):
    target_path: NonBlank
    edits: dict[Index, NonBlank] = Field(min_length=1)

    @field_validator("edits", mode="before")
    @classmethod
    def _parse_json_indices(cls, value):
        if not isinstance(value, dict):
            return value
        edits = {}
        for key, text in value.items():
            if isinstance(key, str) and key.isascii() and key.isdecimal():
                key = int(key)
            if type(key) is not int or key < 0 or key in edits:
                raise ValueError("Edit indices must be unique non-negative integers.")
            edits[key] = text
        return edits


class CleanRequest(_Request):
    target_path: NonBlank
    layer: Literal["l1", "l2", "l3", "l4", "all"] = "l4"
    all: StrictBool = False
    dry_run: StrictBool = True
    confirm: StrictBool = False


class CleanDirectoryCachesRequest(_Request):
    path: str = ""
    dry_run: StrictBool = False
    confirm: StrictBool = False


class CancelRequest(_Request):
    """Cancellation accepts an empty body or an empty JSON object."""
