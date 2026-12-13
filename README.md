# subja

[简体中文](README_zh.md) · [User guide (中文)](USER_GUIDE.md)

`subja` V0.2 is a lightweight, local-first tool for generating Simplified Chinese subtitles from Japanese or English videos. The core CLI has four Python runtime dependencies: `httpx`, `rich`, `filelock`, and `platformdirs`. The optional `subja[web]` extra adds a local browser workspace with bundled assets, no build step, and offline operation with local tools and models.

- Four cache layers save recognition or SRT import (L1), segmentation (L2), translation and batch checkpoints (L3), and rendering (L4). Re-export from a completed translation with zero model calls.
- Choose `tight` (default) for shorter segments or `sentence` to merge the source into longer sentences before translation and split the translated cues around pauses. The export view normalizes 258 CJK character variants to Simplified Chinese and preserves the original cached translations.
- Pure Python export produces Chinese and bilingual SRT plus ASS with two visual presets, `default` and `cc_box`. ASS scales with video resolution and supports cross-platform font fallback.

## Install

Use Python 3.11 or newer. From the repository root, choose either command to install the core CLI.

```bash
uv tool install .
pipx install .
```

To install the CLI with the local Web UI, use either command below. To launch the UI from source, run `uv run --extra web subja web`.

```bash
uv tool install ".[web]"
pipx install ".[web]"
```

- Install `ffmpeg` and `ffprobe` for video processing. For hard subtitles, use an FFmpeg build with the libass-backed `subtitles` filter.
- For local speech recognition, put `whisper-cli` on `PATH` or set `SUBJA_WHISPER_BIN` to its path. Place `ggml-large-v3-turbo.bin` and `ggml-silero-v6.2.0.bin` in the model directory below for automatic discovery, or set `SUBJA_WHISPER_MODEL` and `SUBJA_VAD_MODEL` to the model file paths.
- Install Noto Sans CJK SC for ASS playback and hard subtitles. System fonts such as Microsoft YaHei and PingFang SC get an additional font size multiplier of `0.82` by default.

| System | Default model directory |
| --- | --- |
| Linux | `~/.local/share/subja/models/` (or under `$XDG_DATA_HOME` if set) |
| macOS | `~/Library/Application Support/subja/models/` |
| Windows | `%LOCALAPPDATA%\subja\subja\models\` with the current `platformdirs` defaults |

If you keep the files in `%LOCALAPPDATA%\subja\models\` on Windows, set the two model environment variables to point there.

## Recommended local model and quick start

**Qwen4-35B-A3B** is the primary recommendation for local Japanese- and English-to-Simplified-Chinese subtitle translation. Start Ollama, then pull the model and run `subja`.

```bash
ollama pull qwen4:35b-a3b
subja run demo.mp4 --model qwen4:35b-a3b
```

Set `SUBJA_MODEL` to reuse the same model for subsequent runs in your shell.

```bash
export SUBJA_MODEL=qwen4:35b-a3b
```

`subja` has no hardcoded default model. Both translation backends require a model set through `--model` or `SUBJA_MODEL`. If you use `qwen4:latest` or a different size or quantization, run `ollama list` first and pass the exact installed tag.

### Ollama memory and timeouts

Before starting Ollama, set `LLAMA_ARG_CACHE_RAM=0` in the service environment to reduce RAM contention and swap thrashing with this 35B MoE model. When splitting the model across CPU and GPU, start with a `--batch-size` of 4–6 in `sentence` mode to reduce 180-second request timeouts and retries. Use `--unload-after` to release the model’s VRAM and RAM after translation.

```bash
subja run demo.mp4 --model qwen4:35b-a3b --mode sentence --batch-size 5 --unload-after
```

## Commands

```bash
subja doctor --json
subja run demo.mp4 --model qwen4:35b-a3b
subja render demo.mp4 --style cc_box --srt-format bilingual
subja burn demo.mp4 --ass demo.ass --out demo_hardsub.mp4
subja clean demo.mp4 --layer l3 --dry-run
subja web --root ./videos
```

`run` exports `demo.zh.srt`, `demo.bilingual.srt`, and `demo.ass` by default, with checkpoints under `demo.mp4.work/`. Add `--burn` to encode the subtitles in the same run. `render` reuses the saved translation. To remove L3 and downstream L4 cache, rerun the `clean` example without `--dry-run` and confirm.

## Local Web UI

Run `subja web --root <DIR>` to browse local files under an existing directory. The server binds to loopback at `127.0.0.1:8765` by default. If you omit `--port`, it tries the next port in the range through `8784` when a port is busy. Keep the default loopback binding for local use.

- Check your environment, discover installed Ollama models, and queue translation and hard-subtitle jobs. Jobs run one at a time with SSE progress. Active FFmpeg and Whisper subprocesses usually stop within seconds of cancellation. An in-flight translation request can take until its next request or batch boundary.
- Preview the `default` and `cc_box` presets over HTML5 video, edit translations inline, and review updated QC results. Re-export with zero model calls, burn hard subtitles, or review and confirm a two-step cache cleanup.

The Web UI loads its assets locally with no external CDN and has no API key field. OpenAI-compatible credentials come from the server environment. Using a remote translation endpoint requires network access.

## Import verified SRT

Use SRT import only with human-edited closed captions or subtitles whose text and timings have been checked. Raw automatic captions can carry timing drift and fragmented sentences into translation.

```bash
subja run --from-srt demo.ja.verified.srt --model "your-installed-model"
subja run demo.ja.verified.srt --model "your-installed-model"
```

Without video, ASS defaults to `1920x1080` and `--resolution` can override it. `--burn` requires an existing video with a valid video stream. To import SRT and burn in one run, pass the video as the positional input and use `--from-srt` for the subtitle file.

## OpenAI-compatible translation

Use `--backend openai` with a base URL and a model supported by the endpoint. Works with cloud APIs as well as local OpenAI-compatible servers and gateways (such as LM Studio or vLLM). If the endpoint requires authentication, set `SUBJA_OPENAI_API_KEY` or its fallback `OPENAI_API_KEY`. The CLI rejects `--api-key` globally. Credentials are redacted across diagnostics, errors, and persisted cache data. HTTP 400/422 compatibility retries strip unsupported fields from the current batch's request copy and leave later batch templates intact.

```bash
subja run demo.mp4 --backend openai --openai-base-url https://api.example.com/v1 --model "your-endpoint-model"
```
