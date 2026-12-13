# USER_GUIDE.md — `subja` V0.2 用户使用指南

[中文首页](README_zh.md) · [English README](README.md)

`subja` V0.2 是一款本地优先的日语和英语视频简体中文字幕工具，基于 Python 3.11+ 构建，支持 `uv` / `pipx` 安装。核心 CLI 可独立使用，可选的 `subja[web]` 提供本地浏览器工作台。

---

## 1. 安装与前置依赖

### 1.1 运行环境要求
在运行 `subja` 之前，请先确认系统已安装以下外部工具：

1. **FFmpeg & FFprobe**（用于媒体探测和音频提取，硬字幕压制需要 FFmpeg 的 libass `subtitles` 滤镜）：
   ```bash
   ffmpeg -version
   ffprobe -version
   ffmpeg -hide_banner -filters | grep subtitles
   ```
2. **whisper.cpp (`whisper-cli`) 及模型文件**（仅本地 ASR 需要）：
   - `whisper-cli` 可执行文件（加入 `PATH` 或通过 `--whisper-bin` / `SUBJA_WHISPER_BIN` 指定）；
   - Whisper 模型：推荐 `ggml-large-v3-turbo.bin`；
   - Silero VAD 模型：推荐 `ggml-silero-v6.2.0.bin`（用于精确对齐静音停顿并还原全局时间轴）。
3. **翻译后端（二选一）**：
   - **本地 Ollama**（默认）。安装 Ollama 后，按 §1.3 配置本地翻译模型。
   - **OpenAI 兼容接口**：任意提供 `/chat/completions` 的云端 API、LM Studio 或实验性本地推理服务。

将两份模型放入对应平台的用户数据目录即可自动发现。程序也会检查 `platformdirs` 用户缓存目录下的 `models/`。

| 平台 | 用户数据目录下的 `models/` |
| --- | --- |
| Linux | `~/.local/share/subja/models/`（若设置 `$XDG_DATA_HOME`，则为 `$XDG_DATA_HOME/subja/models/`） |
| macOS | `~/Library/Application Support/subja/models/` |
| Windows | `%LOCALAPPDATA%\subja\subja\models\`（当前 `platformdirs` 默认行为） |

可通过 `SUBJA_WHISPER_MODEL` 和 `SUBJA_VAD_MODEL` 指定模型文件，例如 Windows 上存放在 `%LOCALAPPDATA%\subja\models\` 时。CLI 也可用 `--whisper-model` 和 `--vad-model` 覆写。仅导入已校对的 `.srt` 时，无需安装 `whisper-cli` 或这两份模型。

### 1.2 安装 `subja`
在仓库根目录中，可用 `uv` 或 `pipx` 从当前检出安装，也可直接运行：
```bash
# 使用 uv（推荐）
uv tool install .

# 或使用 pipx
pipx install .

# 或直接从当前检出运行
uv run subja --help
```

安装完成后，**先执行一次环境体检**：
```bash
subja doctor
```

推荐安装 Noto Sans CJK SC。ASS 字号随视频分辨率等比缩放。回退到微软雅黑、苹方等系统黑体时，默认再乘 `0.82` 补偿字宽。

### 1.3 推荐本地模型与快速开始

将日语或英语字幕翻译成简体中文时，本地模型首推 **Qwen4-35B-A3B**。启动 Ollama 前，先按 §2.1 在服务环境中设置 `LLAMA_ARG_CACHE_RAM=0`。启动后即可拉取模型并生成字幕。

```bash
ollama pull qwen4:35b-a3b
subja run demo.mp4 --model qwen4:35b-a3b
```

如需让当前终端中的后续命令沿用该模型，可设置环境变量。

```bash
export SUBJA_MODEL=qwen4:35b-a3b
```

`subja` 不硬编码默认模型名。若使用 `qwen4:latest` 或其他尺寸、量化版本，请先运行 `ollama list`，再通过 `--model` 或 `SUBJA_MODEL` 指定实际安装的标签。

---

## 2. 必读避坑指南

### 2.1 Ollama 内存与翻译超时
运行 **Qwen4-35B-A3B**（35B MoE）时，Ollama 的 RAM 缓存可能加剧内存争抢和频繁换页（swap thrashing），尤其是在 32 GB 内存或 CPU 与 GPU 共享内存的机器上。

**强烈建议在启动 Ollama 服务前设置 `LLAMA_ARG_CACHE_RAM=0`**：

- **Linux (`systemd` 服务方式）**：
  ```bash
  sudo systemctl edit ollama
  ```
  添加以下内容并重启服务：
  ```ini
  [Service]
  Environment="LLAMA_ARG_CACHE_RAM=0"
  ```
  ```bash
  sudo systemctl daemon-reload && sudo systemctl restart ollama
  ```
- **Linux 终端临时启动**（先停止已运行的 Ollama 服务）：
  ```bash
  LLAMA_ARG_CACHE_RAM=0 ollama serve
  ```
- **macOS 图形应用**：完全退出 Ollama，在终端设置环境变量，再重新打开 Ollama。
  ```bash
  launchctl setenv LLAMA_ARG_CACHE_RAM 0
  ```
  如果直接从命令行启动，请先退出已运行的 Ollama，再执行：
  ```bash
  LLAMA_ARG_CACHE_RAM=0 ollama serve
  ```
- **Windows**：完全退出 Ollama（包括托盘进程），在 PowerShell 中设置变量并从同一窗口启动：
  ```powershell
  $env:LLAMA_ARG_CACHE_RAM = "0"
  ollama serve
  ```
  若常用图形应用，可在 Windows 的「环境变量」设置中添加值为 `0` 的 `LLAMA_ARG_CACHE_RAM` 用户或系统变量，然后重启 Ollama。
- 如果你机器内存特别紧张，建议在 `subja run` 时加上 `--unload-after`，翻译完成后自动向 Ollama 发送卸载指令释放显存/内存。
- `subja doctor` 的 `cache_ram_disabled` 取自当前终端启动的 `subja` 进程。使用 systemd 时，请在 Ollama 服务配置中核对该变量。
- 模型由 CPU 和 GPU 共同运行时，建议在 `sentence` 模式下把 `--batch-size` 降至 4–6，减少 180 秒请求超时与重试。续跑时沿用同一批大小，以复用已完成批次。

```bash
subja run demo.mp4 --model qwen4:35b-a3b --mode sentence --batch-size 5 --unload-after
```

### 2.2 【跳过 ASR 红线】`--from-srt` 仅限人工 CC / 已校验字幕
`subja run` 支持通过 `--from-srt FILE` 或直接传入 `.srt` 作为位置参数跳过 Whisper 识别，直接进入切轴与翻译。无视频输入时，`.ass` 默认按 `1920x1080` 导出（可用 `--resolution` 覆写）。`--burn` 需要以含有效视频流的现有视频作为位置参数，此时可用 `--from-srt FILE` 同时导入字幕。

仅推荐使用人工精校 CC 或已验证文本和时间轴的 SRT。原始自动字幕可能缺少标点、时间轴漂移或断句破碎，影响翻译语序与字幕对齐。

### 2.3 OpenAI 兼容端点与显存受限环境建议
- 通过 `--backend openai --openai-base-url URL --model MODEL` 可接入云端 API、LM Studio、vLLM 或其他 OpenAI 兼容本地网关/代理。遇到 HTTP 400/422 时，兼容处理仅在当前批次的请求副本中剥离不兼容字段，不影响后续批次模板。
- CLI 全局禁用 `--api-key`。密钥从 `SUBJA_OPENAI_API_KEY` 读取，回退到 `OPENAI_API_KEY`。错误、诊断和写入磁盘的缓存内容会经过密钥脱敏。
- 在显存受限或 CPU/GPU 混合卸载环境中，同时运行本地 ASR 与重型大模型容易引发内存争抢、高延迟或超时。建议：
  1. 优先使用单卡/低显存量化模型并启用 `--unload-after`（确保 ASR 与翻译错峰占用显存）；
  2. 或改用远程 OpenAI 兼容 API 进行翻译，本地仅运行 `whisper-cli` 提取日语语音轴。

---

## 3. 常用命令示例

### 3.1 `doctor`：检查运行环境
```bash
subja doctor
# 机器可读 JSON 输出
subja doctor --json
```

### 3.2 `run`：一键生成中文字幕（默认日语、`tight` 模式、Ollama）
```bash
# 如果本地标签不同，请用 ollama list 查到的实际标签替换
export SUBJA_MODEL=qwen4:35b-a3b
# 生成 .zh.srt、.bilingual.srt 与 .ass，缓存保存在 demo.mp4.work/
subja run demo.mp4

# 显存紧张时，翻译结束后自动卸载 Ollama 模型
subja run demo.mp4 --unload-after

# 挂载术语表与 Whisper 词表提示，并直接压制硬字幕 MP4
subja run demo.mp4 \
  --glossary glossary.json \
  --asr-prompt "织云灯, 琥珀观风台" \
  --burn

# 使用整句合并模式（sentence，默认 --max-cue-chars 26），或手动收紧至 24 字
subja run demo.mp4 --mode sentence --max-cue-chars 24

# 使用英文视频
subja run talk.mp4 --language en

# 未启用 --burn 时可直接传入人工已校对的 .srt（默认按 1920x1080 导出 .ass，可用 --resolution 覆写）
subja run episode01.ja.verified.srt

# 或在配合视频 / 准备后续压制时使用 --from-srt
subja run episode01.mp4 --from-srt episode01.ja.verified.srt
```

**使用 OpenAI 兼容接口（Cloud / LM Studio / vLLM / 本地代理）**：
如端点要求认证，先在环境中设置密钥。将示例中的端点和模型名替换为服务实际提供的值。
```bash
subja run demo.mp4 \
  --backend openai \
  --openai-base-url https://api.example.com/v1 \
  --model "your-endpoint-model" \
  --batch-size 25
```

### 3.3 `render`：零模型重渲染样式与排版
首次翻译完成后，`render` 可复用译文切换 `.ass` 样式（`default` / `cc_box`）、调整边距或用 `--srt-format zh` 生成简中 SRT 和 ASS。

```bash
# 使用默认描边样式，并调整底部边距
subja render demo.mp4 --style default --margin-v 45

# 切换为 CC 黑框样式，导出双语 SRT 和 ASS
subja render demo.mp4 --style cc_box --srt-format bilingual
```

### 3.4 `burn`：独立硬字幕压制
默认使用 CPU `libx264`（`-preset veryfast -crf 23 -threads 0 -pix_fmt yuv420p -c:a aac -movflags +faststart`）：
```bash
# 自动读取 demo.mp4.work/l4_render/ 下的 .ass 烧录到 demo.subja.mp4
subja burn demo.mp4

# 指定自定义 .ass 与输出路径
subja burn demo.mp4 --ass custom.ass --out demo_hardsub.mp4 --crf 21
```

### 3.5 `clean`：安全清理缓存
```bash
# 预览将清理的文件（不实际删除）
subja clean demo.mp4 --layer l4 --dry-run

# 清理 L3 翻译与 L4 渲染缓存，保留 L1 和 L2
subja clean demo.mp4 --layer l3

# 彻底删除 demo.mp4.work/ 整个工作目录
subja clean demo.mp4 --all
```

### 3.6 `web`：本地 WebUI 工作台

在源码仓库根目录选择一种方式安装包含 WebUI 的 `subja[web]`：

```bash
uv tool install ".[web]"
pipx install ".[web]"
```

安装后执行 `subja web --root ./videos`，也可直接从源码启动 `uv run --extra web subja web --root ./videos`。示例中的 `./videos` 必须是已存在的目录。

| 参数 | 行为 |
| --- | --- |
| `--root <DIR>` | 指定工作区根目录，省略时使用当前目录。页面中的输入、缓存与输出路径限定在此目录内。 |
| `--host <HOST>` | 默认 `127.0.0.1`，仅监听本机回环。仅在本机使用时请保留默认值。 |
| `--port <PORT>` | 省略时从 `8765` 开始，遇到占用逐个尝试，最远到 `8784`。显式指定 `1..65535` 内的端口时只尝试该端口。 |
| `--no-open` | 禁止自动打开浏览器，可手动访问实际监听地址。 |

1. **浏览文件并检查环境。** 在文件页选择视频、已校对 SRT，或已有的 `.work` 目录。环境体检显示媒体工具、Whisper、字体和翻译后端的状态，Ollama 模型列表会从本机服务读取。
2. **新建翻译任务。** 选择输入、语种、切轴模式、后端和模型，提交到串行队列。通过 SSE 查看阶段与批次进度，也可取消排队或运行中的任务。运行中取消会通知流水线，FFmpeg 和 Whisper 通常在数秒内退出，已发出的翻译请求需等到请求或批次边界。用相同输入和翻译选项重新提交、关闭强制重跑开关，即可复用已经完成的缓存和批次。
3. **预览和校订。** 打开已有 L3 译文的工作区，选择 `default` 或 `cc_box`，调整边距、字体或每条字幕字符数，在 HTML5 视频上实时预览。行内校订只编辑译文，保存后重算译文 QC。用 `Ctrl/Cmd+S` 保存修改。焦点离开表单等交互控件后，用 `Space` 播放或暂停。
4. **导出、压制和清理。** 用当前预览设置零模型重渲染 SRT/ASS，或提交硬字幕压制任务。清理时先选层级并预览路径，再确认删除。工作目录外的成品会保留。

静态资源随包提供，无需构建或访问外链 CDN。WebUI 没有 API Key 输入框。若使用需要认证的 OpenAI 兼容端点，在启动 WebUI 前为服务进程设置 `SUBJA_OPENAI_API_KEY`（回退 `OPENAI_API_KEY`），并用 `SUBJA_OPENAI_BASE_URL` 配置与密钥对应的端点。诊断只显示密钥配置状态。

---

## 4. 术语表（Glossary）JSON 格式

术语表为 UTF-8 JSON 数组，**V0.2 上限 40 条**（`src <= 64` 字符，`dst <= 64` 字符，可选 `note <= 40` 字符）：

```json
[
  {"src": "雲織灯", "dst": "织云灯", "note": "虚构道具"},
  {"src": "琥珀風見台", "dst": "琥珀观风台"},
  {"src": "HP", "dst": "HP"}
]
```

---

## 5. 断点续跑说明

`subja` 会在视频同级自动建立 `<video>.work/` 目录保存四层进度：
- 如果翻译途中（L3）被 `Ctrl+C` 或网络波动中断，已完成批次均已原子写入 `l3_translate/batches/batch_XXXX.json`；
- 直接重新执行同一条 `subja run` 命令即可从断点继续，无需重跑已完成的批次与 ASR。
