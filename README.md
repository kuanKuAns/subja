# subja

[简体中文](README_zh.md) · [User guide (中文)](USER_GUIDE.md)

`subja` is a lightweight, local-first CLI for turning Japanese and English videos into polished Simplified Chinese subtitles. It is designed for Japanese game and anime commentary and supports English audio with `--language en`. Its four Python runtime dependencies are `httpx`, `rich`, `filelock`, and `platformdirs`.

- Four cache layers save recognition or SRT import (L1), segmentation (L2), translation and batch checkpoints (L3), and rendering (L4). Re-export from a completed translation with zero model calls.
- Choose `tight` (default) for shorter segments or `sentence` to merge the source into longer sentences before translation and split the translated cues around pauses. The export view normalizes 258 CJK character variants to Simplified Chinese and preserves the original cached translations.
- Pure Python export produces Chinese and bilingual SRT plus ASS with `default`, `cc_box`, and `bottom_bar` styles. ASS scales with video resolution and supports cross-platform font fallback.

## Install

Use Python 3.11 or newer. From the repository root, choose one of these commands.

```bash
uv tool install .
pipx install .
uv run subja --help
```

The first two install the `subja` command. `uv run subja` runs it directly from the checkout.

- Install `ffmpeg` and `ffprobe` for video processing. For hard subtitles, use an FFmpeg build with the libass-backed `subtitles` filter.
- For local speech recognition, put `whisper-cli` on `PATH` and provide a GGML Whisper model and a Silero VAD model. The default filenames for automatic discovery are `ggml-large-v3-turbo.bin` and `ggml-silero-v6.2.0.bin`. Set `SUBJA_WHISPER_MODEL` and `SUBJA_VAD_MODEL` to use explicit paths, or pass `--whisper-model` and `--vad-model` to `run`.
- Install Noto Sans CJK SC for ASS playback and hard subtitles. System fonts such as Microsoft YaHei and PingFang SC get an additional font size multiplier of `0.82` by default.

## Commands

For local translation, start Ollama and use `ollama list` to find an installed model. Replace the example model name with one from that list. Choose it with `--model` or set `SUBJA_MODEL`. A model name is required for either translation backend.

```bash
subja doctor --json
ollama list
subja run demo.mp4 --model "your-installed-model"
subja render demo.mp4 --style cc_box --srt-format bilingual
subja burn demo.mp4 --ass demo.ass --out demo_hardsub.mp4
subja clean demo.mp4 --layer l3 --dry-run
```

`run` exports `demo.zh.srt`, `demo.bilingual.srt`, and `demo.ass` by default, with checkpoints under `demo.mp4.work/`. Add `--burn` to encode the subtitles in the same run. `render` reuses the saved translation. To remove L3 and downstream L4 cache, rerun the `clean` example without `--dry-run` and confirm.

## Ollama memory and timeouts

Set `LLAMA_ARG_CACHE_RAM=0` in the Ollama service environment before starting it to reduce RAM contention and heavy swapping, especially on systems with shared memory. When a large model is split between CPU and GPU, start with a batch size of 4–6 in `sentence` mode to reduce 180-second request timeouts and retries. Add `--unload-after` to ask Ollama to release model memory after translation.

```bash
subja run demo.mp4 --model "your-installed-model" --mode sentence --batch-size 5 --unload-after
```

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
