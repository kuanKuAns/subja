# subja

[English](README_en.md) · [详细使用指南](USER_GUIDE.md) · [接口契约](API_CONTRACT.md)

**`subja`（V0.2.1）是一款专为日语视频打磨的轻量、本地优先简体中文字幕生成工具**（同时支持英语视频）。

不捆绑 PyTorch，不搞复杂前端构建，把本地语音识别、切轴断句、本地/云端大模型翻译、中文排版与软硬字幕导出做成一个开箱即用的工具箱：既能命令行一条命令跑完，也能在浏览器里打开本地工作台点选预览、校对与压制。

---

## 为什么用 `subja`

- **轻量纯正，依赖极简**：核心 CLI 仅依赖 4 个 Python 包（`httpx`、`rich`、`filelock`、`platformdirs`），零 `torch` / ML 运行时绑定。
- **可选离线本地 WebUI（`subja[web]`）**：静态页面随包分发，**零外链 CDN、零前端构建链、无 API Key 输入框**；内置 HTML5 视频实时字幕叠加与**全窗口预览**（`Esc` 退出）、单视频**单一状态绑定**（左栏实时中文徽章 + 进行中硬锁防重复提交 + 已完成重跑二次确认 + 失败/取消卡片 `×` 一键清除）、行内校对与 17 项中文待核对告警、零模型调用改样式复渲染、以及一键清理当前视频或目录的 `.work` 临时缓存。
- **日语口语专门优化**：VAD 静音还原与段首/段尾时间轴钳位防漂移；`tight`（默认紧凑）与 `sentence`（整句合句后按停顿锚点分条）双模式切轴；译文出口自动做 **258 组日/繁异体字转简体**（仅作用于导出视图，不篡改 L3 原始译文缓存）。
- **四层断点缓存 & 纯 Python 导出**：L1（识别/SRT 导入）→ L2（切轴）→ L3（按批次原子落盘翻译，断网或 `Ctrl+C` 可续跑）→ L4（导出）。纯 Python 生成纯中文 `.zh.srt`、双语 `.bilingual.srt` 与 `.ass`（提供 `default` 默认描边与 `cc_box` 半透明底框两套视觉预设），支持任意分辨率自适应及跨平台中文字体回退。

> **适用边界提醒**
> `subja` 专注**人声口语为主的视频**：动画对话、人物访谈、节目解说、游戏剧情/实况等。
> **不适用于重伴奏歌曲或音乐 MV** —— Silero VAD 针对人声说话切分静音与语音段，强烈背景音乐会把歌声当作噪声过滤或导致时间轴大面积漂移。

---

## 硬件配置速查表

按你手头的设备与使用场景选一档即可：

| 档位 | 方案组合 | 最低/推荐硬件参考 | 适用人群 |
| :--- | :--- | :--- | :--- |
| **① 仅导入 SRT** | 已有校对 `.srt` + 云端 OpenAI 兼容 API | 几乎任意办公本 / 轻薄本（无需独立显卡） | 已有官方 CC 或人工时间轴字幕，只想快速精译排版 |
| **② 本地识别 + 云端翻译** | 本地 `whisper-cli` + 云端 OpenAI 兼容 API | 8 GB+ 内存；CPU 可跑，`whisper.cpp` Vulkan 显卡加速更快 | 显卡显存较小，但想用本地快速识别 + 云端高质量翻译 |
| **③ 全本地小模型** | 本地 `whisper-cli` + 本地 7B–14B 量化模型 | 16 GB 内存 + 8–12 GB 显存 | 注重完全离线隐私、显存适中的轻量翻译 |
| **④ 主推全本地旗舰** | 本地 `whisper-cli` + **Qwen4-35B-A3B**（4-bit） | **32 GB 内存 + 16 GB 显存**（搭配高速 NVMe SSD） | 追求离线条件下最佳日语口语与角色语境理解 |

### 重点科普：`Qwen4-35B-A3B` 占磁盘约 36.98 GB，32 GB 内存 + 16 GB 显存能跑吗？

**可以流畅混跑，别被安装包体积吓到。**
`Qwen4-35B-A3B`（4-bit 量化）虽然磁盘体积约 **36.98 GB**，但**磁盘大小不等于运行时内存占用**：
- 模型主体为 35B MoE 架构（推理时每次仅激活约 **3B** 参数），常驻内存/显存的活跃权重约为 **21–23 GB**；
- 其余约 **11.5–13.1 GB** 为大型 N-gram 词表嵌入层，推理引擎按需从 SSD 分页读取，**不需要**整块常驻内存。

**混跑稳妥参数建议**：
1. 启动 Ollama 前务必在服务环境中设置 **`LLAMA_ARG_CACHE_RAM=0`**，关闭内部额外 RAM 缓存争抢；
2. CPU/GPU 混合运行长句模式（`--mode sentence`）时，建议把批大小调到 **`--batch-size 4`～`6`**，避免单批等待过久触发 180 秒超时；
3. 如果想在翻译结束后立刻释放显存给游戏或其他软件，加上 `--unload-after`（WebUI 中勾选「任务结束后卸载模型」）。

> *预告：后续版本将补充 8 GB / 12 GB 低显存小模型的实测表现与调参建议，方便轻量配置按需选用。*

---

## 多端安装与新手上手（Windows 原生优先）

### 1. 必备组件与模型官方来源一览

| 组件 / 模型 | 用途 | 必选情况 | 官方获取入口 |
| :--- | :--- | :--- | :--- |
| **Python 3.11+** | 运行环境 | 必选 | [Python 官网下载](https://www.python.org/downloads/) |
| **`uv`** | 安装管理 `subja`（也可用 `pipx`） | 推荐 | [uv 安装文档](https://docs.astral.sh/uv/getting-started/installation/) |
| **FFmpeg & FFprobe** | 提取音频、压制硬字幕（需含 `libass`） | 必选 | [FFmpeg 官网](https://ffmpeg.org/download.html) · [Windows BtbN 预编译包](https://github.com/BtbN/FFmpeg-Builds/releases) |
| **`whisper-cli`** | 本地日语/英语语音识别 | 本地识别必选（仅导 SRT 可跳过） | [whisper.cpp Releases（含 Windows Vulkan 版）](https://github.com/ggml-org/whisper.cpp/releases) |
| **`ggml-large-v3-turbo.bin`** | Whisper 主语音识别模型 | 本地识别必选 | [Hugging Face 官方模型库](https://huggingface.co/ggerganov/whisper.cpp/tree/main) |
| **`ggml-silero-v6.2.0.bin`** | Silero VAD 静音切分模型 | 本地识别必选 | [Hugging Face VAD 模型库](https://huggingface.co/ggml-org/whisper-vad/tree/main) |
| **Ollama / LM Studio** | 本地大模型推理后端（二选一） | 本地翻译必选 | [Ollama 下载](https://ollama.com/download) · [LM Studio 下载](https://lmstudio.ai/) |
| **Noto Sans CJK SC** | 思源黑体（ASS 预览与压制默认推荐字体） | 推荐安装 | [Noto CJK 官方仓库](https://github.com/notofonts/noto-cjk/tree/main/Sans) |

### 2. 三平台模型自动发现目录（零配置免填路径）

把下载好的 `ggml-large-v3-turbo.bin` 和 `ggml-silero-v6.2.0.bin` 直接放入对应系统的默认目录即可自动识别，并将 `whisper-cli`（Windows 为 `whisper-cli.exe`）、`ffmpeg`、`ffprobe` 所在目录加入系统 `PATH`：

| 操作系统 | 默认自动发现目录 | 说明 |
| :--- | :--- | :--- |
| **Windows** | `%LOCALAPPDATA%\subja\models\` | 单层目录（同时向下兼容旧版双层目录 `%LOCALAPPDATA%\subja\subja\models\`） |
| **Linux** | `~/.local/share/subja/models/` | 若设置了 `$XDG_DATA_HOME`，则为 `$XDG_DATA_HOME/subja/models/` |
| **macOS** | `~/Library/Application Support/subja/models/` | 用户标准应用支持目录 |

> 也可以改用环境变量指定任意位置：`SUBJA_WHISPER_BIN`、`SUBJA_WHISPER_MODEL`、`SUBJA_VAD_MODEL`。
> **重要提醒**：修改系统环境变量或新放入模型文件后，**必须关闭终端并重启 `subja web` 进程**，重新打开「环境体检」才会生效（仅刷新浏览器页面无效）。

---

### 3. Windows 原生安装与双推理路线

> **AMD 显卡 Windows 避坑提示**：如果你使用的是 AMD 显卡（如 RX 9000 系列等），在 Windows 下**不要折腾 WSL2 ROCm 透传**（极易引发驱动重置、超时或花屏）。直接使用原生 Windows 版 **Ollama（Vulkan）** 或 **LM Studio（Vulkan）** 是目前最稳妥、省心的方案。

#### 安装 `subja`（PowerShell）

```powershell
# 安装核心 CLI + 本地 WebUI 工作台（推荐）
uv tool install ".[web]"

# 若仅需命令行 CLI（不装 WebUI 依赖）
uv tool install .

# 安装后先做一次环境自检
subja doctor
```

*(也可直接从仓库源码目录免安装启动：`uv run --extra web subja web --root D:\Videos`)*

#### 路线 A（推荐默认）：原生 Windows Ollama（Vulkan）

1. 安装 [Windows 版 Ollama](https://ollama.com/download)；
2. 在 Windows「系统环境变量」中添加用户变量 `LLAMA_ARG_CACHE_RAM`，值设为 `0`（或在启动前于 PowerShell 执行 `$env:LLAMA_ARG_CACHE_RAM = "0"`），彻底退出托盘图标后重新启动 Ollama；
3. 拉取你要使用的本地翻译模型（以 Qwen4-35B-A3B 为例，若标签不同请以 `ollama list` 为准）：
   ```powershell
   ollama pull qwen4:35b-a3b
   ```
4. 启动 WebUI：
   ```powershell
   subja web --root D:\Videos
   ```
   打开浏览器工作台切换到「翻译任务」，系统会自动探测并回填你本机已安装的第一个 Ollama 模型，选择视频即可直接加入队列。

#### 路线 B（GUI 热门备选）：原生 Windows LM Studio（Vulkan）

1. 安装 [LM Studio](https://lmstudio.ai/)，在设置中确保推理运行时启用 **Vulkan**（适合 AMD/Intel/NVIDIA 通用加速），加载你下载好的本地 GGUF 模型；
2. 切换到 LM Studio 左侧 **Developer（Local Server）** 标签页，点击 **Start Server**（默认监听 `http://127.0.0.1:1234`，API 根地址为 `http://127.0.0.1:1234/v1`）；
3. 启动 `subja web --root D:\Videos`，在「翻译任务」页：
   - **后端**选择 **`OpenAI 兼容`**；
   - **OpenAI 兼容地址**填写 `http://127.0.0.1:1234/v1`；
   - **模型标签**填写 LM Studio 当前加载的模型 ID（本地服务通常无需 API Key，留空即可）；
   - 如用命令行运行，同样只需一条命令：
     ```powershell
     subja run demo.mp4 --backend openai --openai-base-url http://127.0.0.1:1234/v1 --model "你的LMStudio模型ID"
     ```

---

### 4. macOS 与 Linux 快速上手

#### macOS（Homebrew + `uv`）

```bash
# 安装外部媒体与语音识别工具
brew install ffmpeg whisper-cpp

# 下载模型到默认目录（示例目录如下）
mkdir -p ~/Library/Application\ Support/subja/models
# 将 ggml-large-v3-turbo.bin 与 ggml-silero-v6.2.0.bin 放入上述目录

# 从仓库根目录安装含 WebUI 的完整版
uv tool install ".[web]"

# 启动 WebUI
subja web --root ~/Movies
```

#### Linux（`uv` / `pipx`）

```bash
# 确认系统已安装含 libass 的 ffmpeg / ffprobe，以及 whisper-cli（加入 PATH）
# 将 ggml-large-v3-turbo.bin 与 ggml-silero-v6.2.0.bin 放入 ~/.local/share/subja/models/

# 从仓库根目录安装含 WebUI 的完整版（也可使用 pipx install ".[web]"）
uv tool install ".[web]"

# 或直接从源码目录运行（免全局安装）
uv run --extra web subja web --root ./videos
```

---

## 核心功能速览

### 1. 本地 WebUI 工作台流程

运行 `subja web --root <你的视频目录>`（默认仅绑定本机回环 `127.0.0.1:8765`，端口被占用时会自动顺延尝试到 `8784`）：

1. **环境体检**：右上角点击「环境体检」，直观查看 `FFmpeg`、`FFprobe`、`whisper-cli`、双模型、Ollama / OpenAI 兼容服务与中文字体状态（全中文提示与一键复制环境变量模板）。
2. **左栏媒体管理与单视频状态绑定**：
   - 每个视频或字幕条目下方常驻「预览」「加入任务」文字按钮；
   - 每个视频在任意时刻仅呈现 **1 个统一状态**（`排队中` / `翻译中` / `压制中` / `已翻译` / `已压制` / `失败` / `已取消`），左栏与右侧任务队列实时同步；
   - 处理中自动硬锁防重复入队；已完成视频重跑前弹出二次确认；失败或已取消的任务卡片支持点击右上角 `×` 清除记录。
3. **预览、全窗口查看与行内校对**：
   - 支持 HTML5 视频实时叠加预览与**全窗口**放大查看（`Esc` 退出），底部两行状态栏清晰展示进度、视频尺寸、当前条数与字体缩放；
   - 切换「字幕样式（默认描边 / 半透明底框）」与「SRT 导出（单语+双语 / 仅中文 / 仅双语）」立即零模型重排；
   - 右侧支持「仅看待核对」筛选与 17 项中文告警标签，行内直接修改译文并 `Ctrl+S`（macOS 为 `Cmd+S`）保存。
4. **导出、压制硬字幕与清理缓存**：
   - 一键导出最新 `.srt` / `.ass` 成品，或一键烧录硬字幕 `.subja.mp4`；
   - 支持一键清理当前视频临时缓存或清理当前目录全部 `.work` 缓存（始终保留原视频与已导出成品）。

### 2. 六个 CLI 子命令

```bash
subja doctor --json                                         # 检查环境并输出机器可读 JSON
subja run demo.mp4 --model "your-installed-model"           # 一键生成 .zh.srt、.bilingual.srt 与 .ass
subja render demo.mp4 --style cc_box --srt-format bilingual # 零模型重渲染样式与字幕格式
subja burn demo.mp4 --ass demo.ass --out demo_hardsub.mp4   # 独立压制硬字幕 MP4（libx264）
subja clean demo.mp4 --layer l3 --dry-run                   # 预览将清理的缓存层（去掉 --dry-run 确认执行）
subja web --root ./videos                                   # 启动本地浏览器工作台
```

*`subja` 不硬编码任何默认翻译模型名，无论命令行或环境变量 `SUBJA_MODEL` 均需指定本机或服务端实际可用的模型标签（可通过 `ollama list` 查看）。*

### 3. 导入已有 SRT 与云端/兼容接口规范

- **导入已校对的 `.srt`**：仅建议传入**人工精校字幕或官方 CC** 跳过 Whisper 识别；原始机器自动字幕常带时间轴漂移和破碎断句，会直接影响译文质量。
  ```bash
  subja run --from-srt demo.ja.verified.srt --model "your-installed-model"
  # 若同时需关联原视频以便直接压制硬字幕，将视频作为位置参数传入：
  subja run demo.mp4 --from-srt demo.ja.verified.srt --model "your-installed-model" --burn
  ```
- **OpenAI 兼容接口与密钥隔离**：
  - 使用 `--backend openai --openai-base-url <URL> --model <MODEL>` 可对接云端 API、LM Studio、vLLM 或本地代理网关；
  - 若需要认证密钥，**仅从环境变量 `SUBJA_OPENAI_API_KEY`（回退 `OPENAI_API_KEY`）读取**。CLI 全局禁用 `--api-key`，WebUI 无密钥输入框，所有错误日志、诊断信息与缓存元数据均经过自动脱敏处理。
