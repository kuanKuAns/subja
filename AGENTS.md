# AGENTS.md — `subja` V0.2.1 Engineering Guidelines

`subja` is a **Japanese-first, Local-first** tool for generating Simplified Chinese subtitles from Japanese and English video (Python 3.11+, distributed via `uv` / `pipx`). The CLI can run on its own, and the optional Web UI provides a local browser workspace. All contributors and coding agents working on this repository must follow these guidelines.

---

## 1. Dependencies & Portability

- **Python & Packaging**: Python 3.11+ with standard `pyproject.toml` packaging for `uv` and `pipx`.
- **Core CLI runtime dependencies (exactly four)**:
  1. `httpx` — HTTP calls to local Ollama native API and OpenAI-compatible endpoints;
  2. `rich` — CLI progress, status tables, and diagnostic output;
  3. `filelock` — cross-platform exclusive locking on `<video>.work/.subja.lock`;
  4. `platformdirs` — cross-platform config/cache/model directory discovery.
- **Optional Web UI** uses only the following direct dependencies. Development dependencies are restricted to `pytest`.

  ```toml
  [project.optional-dependencies]
  web = ["fastapi>=0.115,<1.0", "uvicorn>=0.32,<1.0"]
  ```

- **Prohibited Dependencies & Patterns**:
  - Do NOT add `torch` / PyTorch, Transformers, or similar ML runtimes (ASR uses external `whisper-cli`; translation uses Ollama or OpenAI-compatible HTTP endpoints).
  - Do NOT add `pysubs2` (`.srt` parsing/line-count checks and `.ass` rendering must remain pure Python).
  - Do NOT add `jsonschema` (use Python 3.11 `dataclasses` with strict parsing and validation).
  - Do NOT use `fcntl` or platform-specific GPU device probing.
  - Do NOT add `python-multipart`, `websockets`, a Node/npm build chain, or external CDN assets. Ship HTML, CSS, and JavaScript with the package.
  - Do NOT hardcode host-specific local paths; discover binaries, models, and fonts via CLI flags, `SUBJA_*` environment variables, `platformdirs`, or `PATH`.

---

## 2. Architecture Boundary: Shell vs Pure-Function Kernel

The codebase is strictly split into a **pure-function kernel (`src/subja/core/`)** and an **application shell (`src/subja/`)**. Dependencies are strictly unidirectional: **shell -> kernel**. `src/subja/core/` must never import from `src/subja/` (other than pure data structures in `subja.schema`) or external adapters.

### 2.1 Pure-Function Kernel (`src/subja/core/`)
Must stay 100% deterministic: no file I/O, no network requests, no subprocess calls, no global mutable state, and no `os.environ` reads:
- `core/timeline.py`: `whisper.log` `vad_segment_info` parsing, `remap_vad_timestamp()`, `restore_whisper_times()`, split UTF-8 byte recovery, `whisper_units()` (including leading-stretch clamping).
- `core/segment.py`: `is_punctuation_only()`, `filter_whisper_hallucinations()`, `tight` regrouping (`split_whisper_span` / `merge_whisper_fragments` / `regroup_whisper_transcription`), `sentence` merging and pause-anchor generation (`build_sentence_segments`).
- `core/glossary.py`: `sanitize_asr_prompt()`, glossary validation and normalization (up to 40 entries, `src <= 64`, `dst <= 64`, `note <= 40`, blocking `MODEL_CONTROL_TOKENS`), and prompt glossary formatting.
- `core/translator.py`: 3-cue sliding context messages (`context_previous`), `<think>...</think>` stripping and batch JSON parsing, `STANDARD_ACRONYMS` (97 acronyms) and `find_stray_english_words()`, `collapse_repeats()`, and structural/semantic translation QC (including numeric normalization and residual Japanese kana detection).
- `core/typeset.py`: 258-entry `CJK_VARIANT_TO_SIMPLIFIED` mapping (applied only to the export view; never mutates L3 cache), paired delimiter protection (`《「『“（(`), balanced two-line wrapping (`<= 20` chars/line, max 2 lines, spoken-pause space priority), `rebalance_chinese_bad_breaks()`, `split_sentence_translation_rows()`, and `split_long_subtitle_rows()`.
- `core/render.py`: pure-Python `.srt` generation (`zh` / `bilingual` / `both`, `-->` replaced with `→`) and parsing/line-count checks, plus pure-Python `.ass` export with two visual presets (`default` and `cc_box`), resolution scaling, and cross-platform font fallback with `0.78–0.85` system gothic font scaling.

### 2.2 Application Shell (`src/subja/`)
Handles I/O, locking, atomic cache persistence, external adapters, and CLI orchestration:
- `schema.py`: 3 core dataclass schemas (`AsrDocument`, `SourceUnit`, `TranslatedUnit`) and strict JSON I/O (rejecting duplicate keys and `NaN`/`Infinity`).
- `config.py`: `SUBJA_*` environment variable resolution, default settings, cross-platform executable/model/font discovery, and `redact_secrets()`.
- `cache.py`: `<video>.work/` 4-layer cache layout, `filelock` exclusive locking, `flush + fsync + os.replace()` atomic writes, and SHA-256 binding validation.
- `adapters/media.py`: `ffprobe` media inspection, `ffmpeg` 16kHz mono WAV extraction, `ffmpeg` `subtitles` filter hardsub burning, and output verification.
- `adapters/whisper.py`: `whisper-cli` invocation (forbidding `-dtw`, requiring `-ojf --vad -vm`) and `--from-srt` import.
- `adapters/ollama.py`: Ollama `/api/chat` client with optional `--unload-after` (`/api/generate` `keep_alive=0`), `httpx` exponential-backoff retries, recursive halving down to batch size 1, and clean missing-word retranslation.
- `adapters/openai_compat.py`: OpenAI-compatible `/chat/completions` client (Cloud APIs, LM Studio, vLLM, and OpenAI-compatible gateways/proxies), `CLOUD_MAX_SPLIT_DEPTH=2`, per-batch request-copy field stripping on HTTP 400/422, and usage tracking.
- `pipeline.py`: L1 -> L2 -> L3 -> L4 pipeline orchestration, checkpoint resume, structured progress, cooperative cancellation, read-only preview, and text-only translation edits with QC.
- `cli.py`: `run` / `render` / `burn` / `doctor` / `clean` / `web` subcommands and redacted error output. Import the Web UI only when dispatching `web`.
- `web/` belongs to the application shell alongside `cli.py`. Dependencies are one-way (`web -> pipeline / cache / config / core`). Keep `fastapi`, `starlette`, and `uvicorn` out of top-level imports in `core/`, `pipeline.py`, `adapters/`, and `cli.py`.

---

## 3. Security & Test Hygiene

- **Credential Isolation & Redaction**:
  - API keys may only be read from environment variables (`SUBJA_OPENAI_API_KEY` / `OPENAI_API_KEY`). Never add an `--api-key` CLI flag.
  - All exception messages, logs, `usage.json`, diagnostics, and persisted cache metadata must pass through `redact_secrets()` (masking `Bearer ...`, `sk-...`, and full key values).
- **Local Web UI** defaults to a loopback binding. Preserve the Host, Origin, and `Sec-Fetch-Site` checks and confine workspace paths and media access to the configured root. Reject credential fields in request schemas and keep API key inputs out of the UI. Use DOM APIs and bundled scripts without `innerHTML`, `eval`, or inline scripts.
- **Synthetic Fixtures Only**:
  - Tests must use synthetic, anonymized fixtures only. Never commit `.work/` directories, media files, logs, screenshots, or real credentials to the repository.

---

## 4. Contribution Workflow

- **Contract First**: Update `API_CONTRACT.md` whenever public module interfaces, cache schemas, CLI flags, or default parameters change.
- **Verification**: Every module or behavior change must include corresponding unit or mock tests and pass `uv run --no-sync pytest -v` offline without external services in a prepared environment. Web test modules use `pytest.importorskip("fastapi")` so core-only environments can run the rest of the suite offline. Include the `web` extra for a full test run.
