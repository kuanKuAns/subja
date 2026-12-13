# subja

[English](README.md) · [用户使用指南](USER_GUIDE.md)

`subja` V0.2 是一款轻量、本地优先的日语和英语视频简体中文字幕工具。核心 CLI 仅依赖 `httpx`、`rich`、`filelock` 和 `platformdirs`。可选的 `subja[web]` 提供本地 WebUI 工作台，静态资源随包分发，零构建，搭配本地工具和模型可离线运行。

- 四层断点缓存分别保存语音识别或 SRT 导入（L1）、切轴（L2）、翻译及批次检查点（L3）和导出（L4）。翻译完成后可以零模型调用快速复渲染。
- `tight`（默认）采用较紧凑的切轴。`sentence` 先合并较长原句再翻译，译后按停顿锚点重新分条。258 组中日韩异体字归一化仅作用于简体中文导出视图，L3 保存原始译文。
- 纯 Python 生成简中 SRT、双语 SRT 与 ASS。ASS 提供 `default` 和 `cc_box` 两套视觉预设，支持按视频分辨率缩放与跨平台字体回退。

## 安装与前置依赖

使用 Python 3.11 或更新版本。在仓库根目录任选一种方式安装核心 CLI。

```bash
uv tool install .
pipx install .
```

如需本地 WebUI，可用以下任一命令安装，也可直接从源码运行 `uv run --extra web subja web`。

```bash
uv tool install ".[web]"
pipx install ".[web]"
```

- 视频处理需要 `ffmpeg` 和 `ffprobe`。压制硬字幕时，FFmpeg 需包含由 libass 提供的 `subtitles` 滤镜。
- 本地语音识别需要 `whisper-cli`、GGML Whisper 模型与 Silero VAD 模型。将 `whisper-cli` 加入 `PATH`，或用 `SUBJA_WHISPER_BIN` 指定可执行文件。将 `ggml-large-v3-turbo.bin` 和 `ggml-silero-v6.2.0.bin` 放入下表目录即可自动发现，也可用 `SUBJA_WHISPER_MODEL` 和 `SUBJA_VAD_MODEL` 指定模型文件。
- 推荐安装 Noto Sans CJK SC 供 ASS 播放与硬字幕压制使用。回退到微软雅黑、苹方等系统黑体时，ASS 字号在分辨率缩放之外默认再乘 `0.82` 补偿字宽。

| 平台 | 默认模型目录 |
| --- | --- |
| Linux | `~/.local/share/subja/models/`（设置了 `$XDG_DATA_HOME` 时使用该目录下的 `subja/models/`） |
| macOS | `~/Library/Application Support/subja/models/` |
| Windows | `%LOCALAPPDATA%\subja\subja\models\`（当前 `platformdirs` 默认行为） |

Windows 上也可将模型放在 `%LOCALAPPDATA%\subja\models\`，再通过上述两个模型环境变量指定文件。

## 推荐本地模型与快速开始

将日语或英语字幕翻译成简体中文时，本地模型首推 **Qwen4-35B-A3B**。先启动 Ollama，再拉取模型并运行 `subja`。

```bash
ollama pull qwen4:35b-a3b
subja run demo.mp4 --model qwen4:35b-a3b
```

如需让当前终端中的后续命令沿用该模型，可设置环境变量。

```bash
export SUBJA_MODEL=qwen4:35b-a3b
```

`subja` 不硬编码默认模型名。两个翻译后端都要求通过 `--model` 或 `SUBJA_MODEL` 指定模型。如果使用 `qwen4:latest` 或其他尺寸、量化版本，请先运行 `ollama list`，再填入实际安装的标签。

### Ollama 内存与超时

启动 Ollama 前，在服务环境中设置 `LLAMA_ARG_CACHE_RAM=0`，减少运行这款 35B MoE 模型时的内存争抢和频繁换页。模型由 CPU 和 GPU 共同运行时，建议在 `sentence` 模式下把 `--batch-size` 降至 4–6，减少 180 秒请求超时与重试。加上 `--unload-after` 可在翻译结束后请求 Ollama 卸载模型，释放显存和内存。

```bash
subja run demo.mp4 --model qwen4:35b-a3b --mode sentence --batch-size 5 --unload-after
```

## 六个命令

```bash
subja doctor --json
subja run demo.mp4 --model qwen4:35b-a3b
subja render demo.mp4 --style cc_box --srt-format bilingual
subja burn demo.mp4 --ass demo.ass --out demo_hardsub.mp4
subja clean demo.mp4 --layer l3 --dry-run
subja web --root ./videos
```

`run` 默认生成 `demo.zh.srt`、`demo.bilingual.srt` 和 `demo.ass`，并在 `demo.mp4.work/` 保存检查点。加 `--burn` 可在同一次运行中压制硬字幕。`render` 复用译文。确认删除 L3 及下游 L4 缓存时，去掉 `clean` 示例中的 `--dry-run` 并按提示确认。

## 本地 WebUI

运行 `subja web --root <DIR>`，在浏览器中访问指定目录里的本地文件。服务默认仅监听回环地址 `127.0.0.1:8765`。省略 `--port` 时，端口被占用会逐个尝试后续端口，最远到 `8784`。本机使用时保留默认监听地址。

- 在页面执行环境体检，自动探测本地 Ollama 模型，将翻译和压制提交至串行队列，并通过 SSE 查看进度。取消时，FFmpeg 与 Whisper 子进程通常在数秒内退出，正在进行的翻译请求则要等到请求或批次边界。
- 在 HTML5 视频上实时预览 `default` 和 `cc_box` 双预设，在线行内改字并查看更新后的 QC。可零模型重渲染导出、压制硬字幕，也可先预览缓存清理范围再确认删除。

WebUI 静态资源纯本地加载，无外链 CDN，也没有 API Key 输入框。OpenAI 兼容密钥由服务进程从环境变量读取。使用远程翻译端点时需要联网。

## 导入已校对的 SRT

仅推荐使用人工精校 CC，或已核对文本与时间轴的 SRT 跳过 Whisper 识别。原始自动字幕的时间轴漂移和破碎断句会传到后续翻译。

```bash
subja run --from-srt demo.ja.verified.srt --model "your-installed-model"
subja run demo.ja.verified.srt --model "your-installed-model"
```

无视频时 ASS 默认按 `1920x1080` 导出，可用 `--resolution` 覆写。`--burn` 需要含有效视频流的现有视频。若需在一次运行中导入 SRT 并压制，请将视频作为位置参数，再用 `--from-srt` 指定字幕。

## OpenAI 兼容翻译

通过 `--backend openai` 接入云端 API、LM Studio、vLLM 等 OpenAI 兼容服务端或本地代理网关。端点需要认证时，通过 `SUBJA_OPENAI_API_KEY` 设置密钥，回退到 `OPENAI_API_KEY`。CLI 全局禁用 `--api-key`。错误、诊断输出与缓存落盘均执行密钥脱敏。遇到 HTTP 400/422 时，仅在当前批次的请求副本中剥离不兼容字段，后续批次继续使用原模板。

```bash
subja run demo.mp4 --backend openai --openai-base-url https://api.example.com/v1 --model "your-endpoint-model"
```
