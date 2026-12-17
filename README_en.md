# subja

[简体中文](README.md) · [User Guide (中文)](USER_GUIDE.md) · [API Contract (中文)](API_CONTRACT.md)

`subja` V0.2.1 is a lightweight, local-first tool for generating Simplified Chinese subtitles from Japanese or English videos. The core CLI uses only four Python runtime dependencies (`httpx`, `rich`, `filelock`, `platformdirs`) with zero PyTorch dependency. The optional `subja[web]` extra adds a local browser workbench with bundled static assets, no build step, and offline operation with local tools and models.

- **Four-layer checkpoint cache**: saves speech recognition or SRT import (`L1`), timeline segmentation (`L2`), batch-checkpointed translation (`L3`), and rendering (`L4`). Re-export with adjusted styles or line wrapping using zero model calls.
- **Japanese-first segmentation & view-only normalization**: `tight` (default) produces concise subtitle cues; `sentence` merges cues before translation and splits around pause anchors. A 258-entry CJK variant table normalizes characters to Simplified Chinese in the export view only, leaving L3 cached translations untouched.
- **Pure-Python SRT & ASS export**: generates Simplified Chinese `.zh.srt`, bilingual `.bilingual.srt`, and `.ass` (`default` outline and `cc_box` translucent backdrop presets) with automatic resolution scaling and cross-platform CJK font fallback.

> **Scope note**
> `subja` is built for **spoken-dialogue videos** (anime dialogue, interviews, commentary, game story scenes).
> **It is not suitable for heavy-BGM songs or music videos (MVs)** — Silero VAD targets speech and can suppress singing vocals or introduce timing drift under dense accompaniment.

---

## Hardware Quick Reference

| Tier | Setup | Recommended Hardware | Best For |
| :--- | :--- | :--- | :--- |
| **1. SRT import + Cloud API** | Verified `.srt` + OpenAI-compatible API | Almost any laptop/desktop (no GPU required) | Translating existing human-checked captions |
| **2. Local ASR + Cloud API** | Local `whisper-cli` + OpenAI-compatible API | 8 GB+ RAM; CPU or Vulkan-capable GPU | Low local VRAM with fast ASR + cloud translation |
| **3. Full-local 7B–14B** | Local `whisper-cli` + 7B–14B quantized model | 16 GB RAM + 8–12 GB VRAM | Lightweight completely offline workflows |
| **4. Primary local flagship** | Local `whisper-cli` + **Qwen4-35B-A3B** (4-bit) | **32 GB RAM + 16 GB VRAM** (with NVMe SSD) | Best offline Japanese spoken context quality |

### Understanding `Qwen4-35B-A3B` Memory vs Disk Size

Although the 4-bit quantized package occupies ~**36.98 GB** on disk, **disk size does not equal active RAM/VRAM usage**:
- The 35B MoE backbone activates ~**3B** parameters per token and takes ~**21–23 GB** in active RAM/VRAM;
- The remaining ~**11.5–13.1 GB** is an N-gram vocabulary/embedding layer streamed on demand from SSD.

When splitting across CPU and GPU on a 32 GB RAM + 16 GB VRAM machine:
1. Set `LLAMA_ARG_CACHE_RAM=0` in the Ollama service environment to avoid RAM contention and swap thrashing;
2. Start with `--batch-size 4`–`6` in `--mode sentence` to avoid 180-second request timeouts;
3. Add `--unload-after` to release RAM and VRAM right after translation completes.

*(Benchmarks and tuning notes for 8 GB / 12 GB low-VRAM small models will be added in an upcoming update.)*

---

## Install & Setup

Use Python 3.11 or newer. From the repository root:

```bash
# Core CLI + local Web UI (recommended)
uv tool install ".[web]"
pipx install ".[web]"

# Or core CLI only
uv tool install .
pipx install .
```

To launch the Web UI directly from source without global installation: `uv run --extra web subja web --root ./videos`.

### External Tools & Model Sources

- **FFmpeg & FFprobe**: required for audio probing/extraction; hard-subtitle burning requires an FFmpeg build with the libass-backed `subtitles` filter ([FFmpeg downloads](https://ffmpeg.org/download.html), [Windows BtbN builds](https://github.com/BtbN/FFmpeg-Builds/releases)).
- **`whisper.cpp` (`whisper-cli`) + models**: required for local ASR (skip if importing verified `.srt` files). Put `whisper-cli` on `PATH` or set `SUBJA_WHISPER_BIN` ([whisper.cpp releases with Windows Vulkan builds](https://github.com/ggml-org/whisper.cpp/releases)). Place [`ggml-large-v3-turbo.bin`](https://huggingface.co/ggerganov/whisper.cpp/tree/main) and [`ggml-silero-v6.2.0.bin`](https://huggingface.co/ggml-org/whisper-vad/tree/main) into the auto-discovery directory below, or point `SUBJA_WHISPER_MODEL` and `SUBJA_VAD_MODEL` to them.
- **CJK Font**: install [Noto Sans CJK SC](https://github.com/notofonts/noto-cjk/tree/main/Sans) for ASS playback and hardsub burning. Fallback system gothic fonts (such as Microsoft YaHei or PingFang SC) apply a `0.82` default size multiplier (`0.78–0.85`).

| System | Default model directory |
| :--- | :--- |
| Windows | `%LOCALAPPDATA%\subja\models\` (single-layer; backward compatible with legacy `%LOCALAPPDATA%\subja\subja\models\`) |
| Linux | `~/.local/share/subja/models/` (or under `$XDG_DATA_HOME/subja/models/` if set) |
| macOS | `~/Library/Application Support/subja/models/` |

*(After updating environment variables or adding model files, restart the `subja web` process for changes to take effect in diagnostics.)*

### Native Windows Options (Ollama & LM Studio via Vulkan)

> **AMD GPU on Windows tip**: Avoid WSL2 ROCm passthrough on AMD GPUs (e.g., RX 9000 series), which can trigger driver resets or display artifacts. Native Windows **Ollama (Vulkan)** or **LM Studio (Vulkan)** provides stable GPU acceleration.

- **Option A — Native Ollama (Vulkan, recommended)**: set `LLAMA_ARG_CACHE_RAM=0`, pull a model (`ollama pull <tag>`), and start `subja web`. The WebUI automatically detects and pre-fills the first installed Ollama tag.
- **Option B — Native LM Studio (Vulkan)**: load your model in LM Studio with Vulkan enabled, start its Local Server (default `http://127.0.0.1:1234/v1`), and select the `OpenAI 兼容` backend in the WebUI (no API key required for local servers), or pass `--backend openai --openai-base-url http://127.0.0.1:1234/v1 --model "<model-id>"` in the CLI.

---

## Commands

```bash
subja doctor --json
subja run demo.mp4 --model "your-installed-model"
subja render demo.mp4 --style cc_box --srt-format bilingual
subja burn demo.mp4 --ass demo.ass --out demo_hardsub.mp4
subja clean demo.mp4 --layer l3 --dry-run
subja web --root ./videos
```

`subja` has no hardcoded default translation model. Specify an installed model tag via `--model` or `SUBJA_MODEL` (run `ollama list` to check installed Ollama tags). `run` exports `demo.zh.srt`, `demo.bilingual.srt`, and `demo.ass`, saving checkpoints under `demo.mp4.work/`. Add `--burn` to encode hard subtitles in the same run.

---

## Local Web UI (`subja web`)

Run `subja web --root <DIR>` to manage media under an existing root directory. The server binds to `127.0.0.1:8765` by default and auto-falls back up to `8784` when `--port` is omitted.

- **Single-state binding per media target**: each video displays one unified status badge across the left sidebar and job queue (`排队中`, `翻译中`, `压制中`, `已翻译`, `已压制`, `失败`, `已取消`). In-progress items are hard-locked against duplicate submission (`409 Conflict`), completed items ask for confirmation before re-running translation, and failed/cancelled cards can be dismissed with `×` (`DELETE /api/jobs/{job_id}`).
- **Live & full-window preview**: preview `default` and `cc_box` presets over HTML5 video, toggle full-window mode (`Esc` to exit), edit translations inline (`Ctrl/Cmd+S` to save) with 17 localized QC pills, re-render with zero model calls, burn hard subtitles, and clean workspace or directory `.work` caches in one click.
- **Offline & credential isolated**: zero external CDN assets, no build chain, and no API key input in the UI. Credentials come strictly from server environment variables (`SUBJA_OPENAI_API_KEY` / `OPENAI_API_KEY`).

---

## Import Verified SRT & OpenAI-Compatible Endpoints

- **Verified SRT import**: use `--from-srt` (or pass a `.srt` path directly) only with human-edited closed captions or checked subtitles; raw auto-captions propagate timing drift and fragmented clauses. Pass the video path positionally when combining `--from-srt` with `--burn`. Without video, ASS defaults to `1920x1080` (`--resolution` overrides).
- **OpenAI-compatible translation**: works with cloud APIs, LM Studio, vLLM, and local gateways (`--backend openai --openai-base-url <URL> --model <MODEL>`). Credentials come only from `SUBJA_OPENAI_API_KEY` or `OPENAI_API_KEY` (`--api-key` is rejected globally), and all diagnostics, errors, and caches pass through `redact_secrets()`.
