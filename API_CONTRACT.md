# API_CONTRACT.md — `subja` V0.2.1 接口契约与参数规范

本文档记录 `subja` V0.2.1 的内部数据 Schema、`<video>.work/` 四层缓存、6 个 CLI 子命令、流水线及可选本地 WebUI 的 HTTP 接口。ASS 视觉预设为 `default` 与 `cc_box`。

---

## 1. 全局数据约定

1. **时间戳单位**：统一为非负整数毫秒（`int`，`>= 0`）。所有正式字幕单元必须满足 `0 <= start_ms < end_ms`，且单调不重叠（`prev.end_ms <= curr.start_ms`）。
2. **字符索引与长度单位**：统一为 Python `str` 的 Unicode code point 索引与 `len(text)`（严禁按 UTF-8 字节或 UTF-16 码元切分）。
3. **JSON 序列化与严格解析**：
   - 写入：`encoding="utf-8"`，`ensure_ascii=False`，`allow_nan=False`。
   - 读取：拒绝重复键（`object_pairs_hook` 校验）与 `NaN`/`Infinity`（`parse_constant` 抛错），单文件上限 `32 MiB`。

`schema.loads_strict_json(raw: str | bytes, *, max_bytes: int = MAX_JSON_BYTES, utf8_errors: Literal["strict", "replace"] = "strict") -> Any` 与 `schema.read_json_file(path: Path | str, *, max_bytes: int = MAX_JSON_BYTES, utf8_errors: Literal["strict", "replace"] = "strict") -> Any` 默认拒绝损坏的 UTF-8。Whisper 原生 JSON 读取显式使用 `utf8_errors="replace"` 容忍截断的 UTF-8 字节序列，大小限制与 JSON 结构校验仍然生效。

---

## 2. 三份核心 Dataclass Schema（`src/subja/schema.py`）

### 2.1 `AsrDocument`（L1 输出契约）

用于屏蔽 `whisper-cli` 原生 JSON 与手动 `--from-srt` 导入之间的差异，包含 `segments + spans + timing_quality`。

```python
@dataclass(frozen=True, slots=True)
class VadSpan:
    vad_start_ms: int
    vad_end_ms: int
    orig_start_ms: int
    orig_end_ms: int

@dataclass(frozen=True, slots=True)
class AsrToken:
    text: str
    start_ms: int
    end_ms: int
    token_id: int | None = None

@dataclass(frozen=True, slots=True)
class AsrSegment:
    index: int
    start_ms: int
    end_ms: int
    text: str
    tokens: tuple[AsrToken, ...] = ()

@dataclass(frozen=True, slots=True)
class AsrSpan:
    """经过 VAD 还原与前导拉伸钳位后的最小语音单元/时间跨度。"""
    index: int
    start_ms: int
    end_ms: int
    text: str
    segment_index: int
    source_kind: Literal["token_unit", "segment_fallback", "srt_cue"]

@dataclass(frozen=True, slots=True)
class TimingQuality:
    mode: Literal["token_vad_restored", "token_raw", "segment_only", "imported_srt"]
    has_tokens: bool
    vad_applied: bool
    vad_segments_count: int
    stretched_clamped_count: int

@dataclass(frozen=True, slots=True)
class AsrDocument:
    schema_version: str  # 固定 "subja.asr.v1"
    language: Literal["ja", "en"]
    source_kind: Literal["whisper", "srt_import"]
    duration_ms: int
    timing_quality: TimingQuality
    segments: tuple[AsrSegment, ...]
    spans: tuple[AsrSpan, ...]
    vad_map: tuple[VadSpan, ...] = ()
    provenance: dict[str, Any] = field(default_factory=dict)
```

### 2.2 `SourceUnit`（L2 切轴输出与翻译输入契约）

```python
@dataclass(frozen=True, slots=True)
class PauseAnchor:
    t_ms: int          # 切分候选边界时间（毫秒）
    char_ratio: float  # 在合并句中的累计字符比例 (0.0, 1.0)
    gap_ms: int        # 左右子块原始静音间隔（>= 0）

@dataclass(frozen=True, slots=True)
class SourceUnit:
    id: str                           # 如 "u-000001"
    index: int                        # 0-based 连续序号
    start_ms: int
    end_ms: int
    text: str                         # 译前原文（已做重复折叠保护时不改写 L1）
    language: Literal["ja", "en"]
    mode: Literal["tight", "sentence"]
    anchors: tuple[PauseAnchor, ...] = ()          # sentence 模式子句边界锚点
    source_segment_indices: tuple[int, ...] = ()   # 溯源对应 AsrSegment 索引
```

L2 容器 `source_units.json` 同时保存文档级 `pause_anchors_ms: list[int]`（供译后 `rebalance_chinese_bad_breaks` 吸附紧邻停顿边界）与 `source_digest: str`（SHA-256）。

### 2.3 `TranslatedUnit`（L3 翻译落盘契约）

```python
@dataclass(frozen=True, slots=True)
class TranslatedUnit:
    id: str                  # 与 SourceUnit.id 严格一致
    index: int               # 与 SourceUnit.index 严格一致
    start_ms: int            # 与 SourceUnit.start_ms 严格一致
    end_ms: int              # 与 SourceUnit.end_ms 严格一致
    source_text: str
    text: str                # 原始译文，严禁被繁简转换或换行排版回写覆盖
    anchors: tuple[PauseAnchor, ...] = ()
    retried_stray_en: bool = False
    qc_warnings: tuple[str, ...] = ()
```

---

## 3. `<video>.work/` 四层缓存规范与跨平台 `filelock`

### 3.1 目录布局与锁规范

默认工作目录位于输入文件同级的 `<input>.work/`（视频如 `demo.mp4` -> `demo.mp4.work/`；未启用 `--burn` 且直接输入 `.srt` 或仅传入 `--from-srt` 时为 `<srt>.work/`；亦可通过 `--work-dir` 显式覆盖）。

- **跨平台独占锁**：进入工作目录读写前，使用 `filelock.FileLock(work_dir / ".subja.lock", timeout=0)` 获取独占锁；若锁已被占用，立即明确报错退出，**零 `fcntl` 依赖**。
- `WorkDir.entry_lock() -> Iterator[None]` 是工作目录创建与移除时使用的上下文管理器。`WorkDir.lock(*, entry_locked: bool = False, create: bool = True) -> Iterator[WorkDir]` 默认创建缺失的工作目录。`create=False` 时，目录不存在则抛出 `WorkDirNotFoundError`。`entry_locked=True` 仅供已持有入口锁的调用方使用。
- `WorkDir.prune_stale_translation_batches(*, expected_binding_hash: str, max_batches: int | None = None) -> int` 返回删除的检查点数量。清理不可读取、绑定不匹配的批次，以及指定 `max_batches` 时文件索引大于等于该值的批次。保留同绑定且在范围内的检查点供续翻。
- **原子落盘铁律**：所有 JSON 缓存与字幕导出文件写入同目录下 `<name>.tmp.<pid>` -> `flush()` -> `os.fsync()` -> `os.replace()` 原子替换；目录级状态变更确保幂等与崩溃可恢复。

```text
<video>.work/
├── .subja.lock                    # filelock 跨平台独占锁
├── manifest.json                  # 顶层输入指纹、各层绑定摘要与最近运行状态
├── l1_asr/
│   ├── media.json                 # video_sha256, duration_ms, width, height, audio_sha256
│   ├── audio.wav                  # 16kHz / 1ch / pcm_s16le
│   ├── whisper.native.json        # whisper-cli -ojf 原始输出（或 imported.srt）
│   ├── whisper.log                # 含 vad_segment_info 的原始日志
│   └── asr_doc.json               # AsrDocument (subja.asr.v1)
├── l2_segment/
│   └── source_units.json          # list[SourceUnit] + pause_anchors_ms + binding_hash
├── l3_translate/
│   ├── batches/
│   │   ├── batch_0000.json        # 单批原子落盘（.tmp + os.replace()），支持断点续翻
│   │   └── ...
│   ├── translated.json            # 全量汇总提交的 list[TranslatedUnit] + binding_hash
│   ├── qc.json                    # 译文结构校验与语义告警汇总
│   └── usage.json                 # Token 用量、重试与折半统计（不含任何密钥）
└── l4_render/
    ├── render_manifest.json       # 样式参数、缩放系数、字体回退与导出产物校验
    ├── <stem>.zh.srt
    ├── <stem>.bilingual.srt
    └── <stem>.ass
```

### 3.2 缓存失效与复用矩阵

| 层级 | 绑定键（Binding Key） | 复用规则 |
| --- | --- | --- |
| L1 (`l1_asr`) | `video_sha256`（或 `srt_sha256`）、`language`、`whisper` 模型与解码参数、`vad_model`、`asr_prompt_sha256` | 匹配即跳过音频提取与 Whisper ASR；`--force-asr` 强制重跑 L1 及下游 |
| L2 (`l2_segment`) | `asr_doc_sha256`、`language`、`mode`（`tight`/`sentence`） | 切换 `--mode` 自动重算 L2 并触发 L3，无需重跑 L1 ASR |
| L3 (`l3_translate`) | `source_digest`、`backend`、`model`、`batch_size`、`reasoning_effort`、`glossary_sha256`、`prompt_version` | 匹配即直接复用 `translated.json`；未提交时从 `batches/batch_XXXX.json` 续跑；`--force-translate` 强制重跑 L3 |
| L4 (`l4_render`) | `translated_sha256`、`srt_format`、`style`、`margin_v`、`font`、`max_cue_chars`、`resolution` | `subja render` 或修改样式/断行参数仅重跑 L4，零模型调用 |

---

## 4. 6 个 CLI 子命令完整参数契约（`subja`）

全局禁止通过命令行参数传入 API Key（如 `--api-key`）；OpenAI 兼容密钥仅从环境变量 `SUBJA_OPENAI_API_KEY`（回退 `OPENAI_API_KEY`）读取。

`-v` / `--verbose` 可置于子命令之前或之后，默认关闭。`-h` / `--help` 可查看全局或子命令帮助。

### 4.1 `subja run [INPUT]`
端到端执行 ASR（或导入已校验 SRT）-> 切轴 -> 翻译 -> 中文后处理 -> 导出 `.srt`/`.ass`（可选 `--burn`）。

| 参数 | 类型 / 可选值 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `INPUT` | `Path`（位置参数） | 省略时须提供 `--from-srt` | 输入视频或人工已校对的 `.srt`。`--burn` 要求输入为含有效视频流的现有视频 |
| `-l, --language` | `ja \| en` | `ja` | 源视频语音语种 |
| `--mode` | `tight \| sentence` | `tight` | 切轴与译后分句模式 |
| `--backend` | `ollama \| openai` | `ollama` | 翻译后端（Ollama 原生或 OpenAI 兼容） |
| `--model` | `str` | 无硬编码默认（读取 `SUBJA_MODEL`） | 翻译模型名。两者均未设置时抛出 `ConfigError`。Ollama 的错误提示给出 `--model qwen4:35b-a3b` 和 `SUBJA_MODEL=qwen4:35b-a3b` 作为示例，并建议运行 `ollama list` 查看本地已安装的标签 |
| `--ollama-url` | `URL` | `SUBJA_OLLAMA_URL`，回退 `http://127.0.0.1:11434` | Ollama 服务地址 |
| `--openai-base-url` | `URL` | `SUBJA_OPENAI_BASE_URL` | OpenAI 兼容端点 Base URL |
| `--batch-size` | `int` (`1..50`) | Ollama 读 `SUBJA_OLLAMA_BATCH_SIZE`，回退 `tight=15` / `sentence=12`。OpenAI 为 `25` | 单批句数 |
| `--reasoning-effort` | `"" \| low \| medium \| high` | `""`（不发送） | OpenAI 兼容推理强度参数 |
| `--unload-after` | `flag` | `False` | 仅 Ollama：完成后发送 `keep_alive=0` 卸载模型 |
| `--glossary` | `Path` | `None` | JSON 术语表（最多 40 条） |
| `--asr-prompt` | `str` | `None` | Whisper 短词表提示（清洗并截断） |
| `--whisper-bin` | `Path` | `SUBJA_WHISPER_BIN`，回退到 `PATH` 中的 `whisper-cli` | `whisper-cli` 可执行路径 |
| `--whisper-model` | `Path` | `SUBJA_WHISPER_MODEL` / `platformdirs` | Whisper GGML 模型文件 |
| `--vad-model` | `Path` | `SUBJA_VAD_MODEL` / `platformdirs` | Silero VAD GGML 模型文件 |
| `--threads` | `int`（`>= 1`） | `4` | Whisper 解码线程数 `-t` |
| `--from-srt` | `Path` | `None` | 跳过 ASR，直接导入人工 CC / 已校验 `.srt`；未启用 `--burn` 时不要求视频文件存在 |
| `--srt-format` | `zh \| bilingual \| both` | `both` | 导出 `.srt` 形态 |
| `--style` | `default \| cc_box` | `default` | `.ass` 视觉预设 |
| `--margin-v` | `int` (`0..300`) | 按分辨率从 `50` 缩放 | `.ass` 底部边距 |
| `--font` | `str` | 自动按 OS 回退 | 指定字幕字体名 |
| `--max-cue-chars` | `int`（`>= 1`） | `sentence` 为 `26`，`tight` 为 `40` | 译后单条字幕字符上限 |
| `--resolution` | `str` (`WxH`) | 视频实测；纯 `.srt` 输入默认 `1920x1080` | 覆写 `.ass` 导出分辨率基准（如 `1920x1080`、`1280x720`） |
| `--out-dir` | `Path` | 输入文件同级目录 | 最终 `.srt`/`.ass`/`.mp4` 输出目录 |
| `--work-dir` | `Path` | `<input>.work`，无位置参数时为 `<srt>.work` | 四层缓存工作目录 |
| `--burn` | `flag` | `False` | 导出后立即执行硬字幕压制 |
| `--force-asr` | `flag` | `False` | 强制重跑 L1（级联失效 L2/L3/L4） |
| `--force-translate` | `flag` | `False` | 强制重跑 L3（级联失效 L4） |
| `-v, --verbose` | `flag` | `False` | 输出详细阶段日志 |

### 4.2 `subja render <INPUT_OR_WORKDIR>`
从已提交的 L3 缓存生成 L4，零 ASR 与翻译调用。L2 缓存有效且与 L3 匹配时复用切轴模式与停顿锚点，否则按 `tight` 排版。
- 支持 §4.1 中的 `--srt-format`、`--style`、`--margin-v`、`--font`、`--max-cue-chars`、`--resolution <WxH>`、`--out-dir`、`--work-dir`。未指定分辨率时使用缓存中的视频尺寸，缺失则回退 `1920x1080`。

### 4.3 `subja burn <VIDEO>`
独立硬字幕压制命令，使用 CPU `libx264`。显式指定字幕和输出的用法为 `subja burn VIDEO --ass ASS --out OUT`。

| 参数 | 类型 / 可选值 | 默认值 |
| --- | --- | --- |
| `VIDEO` | `Path`（位置参数） | 必填 |
| `--ass` | `Path` | 工作目录的 `l4_render/<stem>.ass`，回退视频同级的 `<stem>.ass` |
| `--work-dir` | `Path` | 视频同级的 `<video>.work` |
| `--out` | `Path` | 视频同级的 `<stem>.subja.mp4` |
| `--crf` | `int`（`0..51`） | `23` |
| `--preset` | `str` | `veryfast` |
| `--threads` | `int`（`>= 0`） | `0` |
| `--audio-codec` | `str` | `aac` |

### 4.4 `subja doctor`
本地运行环境与依赖健康检查（零模型推理消耗）。
- 检查 `ffmpeg` 的 `subtitles` 滤镜、`ffprobe`、`whisper-cli`、GGML/VAD 模型路径、Ollama 与 OpenAI 兼容端点连通性及 CJK 字体。诊断仅报告所用密钥环境变量的存在性。`cache_ram_disabled` 读取当前 `subja` 进程的 `LLAMA_ARG_CACHE_RAM`。
- 支持 §4.1 中的 `--ollama-url`、`--openai-base-url`、`--whisper-bin`。`--json` 输出机器可读诊断，默认显示表格。

### 4.5 `subja clean <INPUT_OR_WORKDIR>`
在 `filelock` 保护下安全清理工作目录缓存。
- `--layer {l1,l2,l3,l4,all}` 默认 `l4`。选定层及下游层一并清理。`--layer all` 保留顶层 manifest 和锁，`--all` 则移除整个工作目录。
- `--work-dir` 覆盖工作目录，默认按输入路径推断。`--dry-run` 预览待删路径，`--yes` 跳过交互确认。`--all`、`--dry-run`、`--yes` 默认关闭。

### 4.6 `subja web`

启动本地工作台。仅在派发此子命令时检查 FastAPI、Uvicorn 并导入 `subja.web.server`。所需模块无法导入时，退出码为 `1`，并提示使用包含 Web 服务器的版本及安装 `[web]` 可选依赖，例如 `uv tool install ".[web]"`。

| 参数 | 类型 | 默认值与行为 |
| --- | --- | --- |
| `--host` | `str` | `127.0.0.1`（回环）。显式传入的地址交给绑定逻辑及 Uvicorn（参见 §9.3）。 |
| `--port` | `int`（`1..65535`） | 省略时从 `8765` 开始，在地址占用时逐个试到 `8784`，使用第一个可绑定的端口。显式指定时仅尝试该端口。端口全部占用或遇到其他绑定错误时退出码为 `1`。 |
| `--root` | `Path` | 当前工作目录。解析后的路径必须是已存在的目录。 |
| `--no-open` | `flag` | 默认尝试自动打开浏览器。设定后仅启动服务。 |

---

## 5. 核心参数规范

### 5.1 语种与切轴模式（`core/segment.py`）
- **默认语种**：`--language ja`（保留 `en`）。
- **默认切轴模式**：`--mode tight`（保留 `sentence`）。
- **`tight` 模式**：
  - 日语单段切分目标：`target=32`、`soft_max=36`、`minimum=5` 字符，时长 `<= 5500ms`，`lower_balance=0.25`（非 `tight` 为 `0.35`）；当仅因时长超限触发切分且 `pacing == "tight"` 且时长 `> TIGHT_HARD_MAX_MS`（`7000ms`）时，允许无句末/700ms 停顿回退切分；
  - 停顿封口：`gap >= 1000ms` 必切，`700 <= gap < 1000` 时仅在累计 `> 10000ms` 或 `> 65` 日文字符时切；禁止在片假名连续、汉字+平假名边界拆词，禁止留下孤立日语动词尾缀 `JA_VERB_TAILS`（`<= 6` 字符）或极短粘连尾词（`_is_tiny_tail_unit`：`<= 2` 日文字符且 `< 300ms`）；
  - 相邻碎片与标点合并：紧致间隔上限 `TIGHT_SEGMENT_SEAL_GAP_MS = 350ms`（结合 `vad_map` 原始最大静音间隔 `_max_vad_silence_gap` 判断）、非末尾封口省略号（`_ends_ellipsis`）不越界粘连；日语总长 `<= 36` 字（英文 `<= 72` 字），合并时长上限 `TIGHT_MAX_MERGE_MS = 6500ms`（动词尾缀合并硬上限 `TIGHT_HARD_MAX_MS = 7000ms`）。
  - 英文单段切分目标：`target=52`、`soft_max=66` 字符、`minimum=3` 词，合并上限 `<= 72` 字符 / `<= 6500ms`。
- **`sentence` 模式**：
  - 译前合并上限：**`10000ms` / `65` 日文字符**（`whisper_length(..., True) <= 65`）；句末标点或 `gap >= 800ms` 立即封口；超限回溯自然边界（逗号或 `gap >= 350ms` 且左侧去标点 `>= 6` 字符且右侧非 `JA_VERB_TAILS`）。
  - 译后拆分：参数化 `--max-cue-chars`，默认锁定为 **`26`**，锚点吸附窗口 `±800ms`，单条最小保留时长 `700ms`。

### 5.2 音频提取与 Whisper 解码（`adapters/media.py` & `core/timeline.py`）
- **音频提取**：`ffmpeg -nostdin -v error -protocol_whitelist file,pipe -i <video> -map 0:a:0 -vn -af aresample=async=1:first_pts=0 -ac 1 -ar 16000 -c:a pcm_s16le`（超时 `300s`）。
- **Whisper 解码参数**：
  - `ja`：`['-t', str(threads), '-ml', '0', '-ojf', '--vad', '-vm', <silero_vad_model>]`
  - `en`：`['-t', str(threads), '-ml', '60', '-sow', '-ojf', '--vad', '-vm', <silero_vad_model>]`
  - 命令由适配器组装，固定使用上述时间戳和 VAD 参数。
  - **ASR Prompt 清洗**：去 URL，压缩控制字符与空白，`ja` 上限 `80` 字符、`en` 上限 `120` 字符，去除首尾标点。
- **全局时间轴还原、静音防放大与首尾钳位**：
  - 必须解析 `whisper.log` 中的 `vad_segment_info: orig_start: ..., orig_end: ..., vad_start: ..., vad_end: ...` 构建 `vad_map`；
  - 调用 `restore_whisper_times`（内部启用 `clamp_silence_gap=True`）将拼接 VAD 空间内的 token 时间戳还原回全局原片毫秒时间轴（`raw_overflow > 150` 且减小溢出，或 `mapped_distance + 150 < raw_distance`）：当原始静音缝 `orig_gap >= 600ms` 且 `0 < vad_gap < orig_gap` 时，仅允许从静音缝两端各向内夹紧不超过 `orig_gap // 2`（防止跨长静音边界被比例线性放大）；公开函数 `remap_vad_timestamp()` 保持默认线性语义；
  - 段首/段尾 VAD 对齐与前导拉伸钳位：若检测到段首少数 token 越过前段静音漂移到更早时间（`_snap_vad_lead`，计入 `stretched_clamped_count`）则收拢回实际 `vad_map` 起始段；若段尾溢出最近重叠 VAD 段（`_clamp_vad_tail`）则钳回 `orig_end`；对连续前导拉伸单元（`dur > 800 * char_len` 且满足 `dur > 2500 and len(units) > 1` 或 `char_len <= 4 and dur > 1500`）压缩为 `max(400, 300 * char_len)`；对极短塌缩段（`_repair_collapsed_runs`）按可见字宽比例重分配，并在 `build_asr_document` 对 `<= 20ms`（含 1ms 瞬闪段）在不超过下一段/`vad_map` 边界/总时长的前提下扩展至最多 `250ms`；
  - 幻觉过滤（`amara.org`、`subtitles/transcribed/captioned by`、`字幕作成/字幕提供`、连续重复致谢及高频循环串）与前后 `±80ms` 安全 padding（严禁越过段边界或发生时间重叠）。

### 5.3 Ollama 原生翻译客户端（`adapters/ollama.py` & `core/translator.py`）
- **模型选择规则（无硬编码默认模型名）**。优先使用 `--model`，其次读取 `SUBJA_MODEL`。两者均未设置时抛出 `ConfigError`，Ollama 的错误提示给出 `--model qwen4:35b-a3b` 和 `SUBJA_MODEL=qwen4:35b-a3b` 作为示例，并建议先运行 `ollama list` 查看本地已安装的标签。
- **请求端点与固定负载**：`POST /api/chat`（`timeout=180s`）：
  - `stream=False`、`think=False`、`format="json"`、`keep_alive="5m"`；
  - `options`: `temperature=0.1`、`num_ctx=8192`（**严禁降为 `4096`，工程底线 `6144`**）、`num_predict=4096`。
- **批次与上下文**：
  - 批大小：`tight` 默认 **`15` 句/批**，`sentence` 默认 **`12` 句/批**（环境变量 `SUBJA_OLLAMA_BATCH_SIZE` 夹紧至 `1..50`，CLI 的 `--batch-size` 拒绝超出该范围的值）；
  - 滑动上下文：`context_previous` 取前 **`3` 句** `{source_text, translated_text}`；
  - 术语表：上限 **`40` 条**（`src<=64`, `dst<=64`, `note<=40`，拦截 `MODEL_CONTROL_TOKENS`）；
  - 译前对 `text` 执行 `collapse_repeats()`，返回后防御性剥离 `<think>...</think>` 与 Markdown JSON 围栏。
- **重试与折半**：
  - HTTP `429` / `5xx`、网络请求错误、JSON 或索引校验失败时，单批最多尝试 **3 次**（重试前等待 `0.25s`、`0.5s`）；
  - HTTP `500`、超时或非法 JSON 耗尽 3 次后，若 `len(batch) > 1` **递归折半**直至单条 `1`。
- **漏词校验与净重译（`ja` 源语）**：
  - 白名单：`STANDARD_ACRONYMS`（97 个常见影视/娱乐/科技与 IT 缩写）`∪` 当前句 `source_text` 中的英文单词 `∪` 术语表 `src`/`dst` 中的英文单词；
  - 正则 `ENGLISH_WORD = r'(?<![A-Za-z0-9])[A-Za-z]{3,}(?![A-Za-z0-9])'` 命中白名单外英文即视为漏词；
  - **净重译**：仅抽取命中索引对应的原文条目（**不携带上一轮错误译稿**），以 `temperature=0.05` 单独重译一次；仅当新译文的漏词数量严格小于初稿时才采纳替换。
- **可选卸载**：用户显式开启 `--unload-after` 且取消事件未置位时，在 `finally` 中向 `POST /api/generate` 发送 `{"model": model, "keep_alive": 0}`（`timeout=30s`）。

### 5.4 OpenAI 兼容翻译客户端（`adapters/openai_compat.py`）
适用于云端 API、LM Studio、vLLM 或其他 OpenAI 兼容本地网关/代理服务（`POST /chat/completions`，`timeout=120s`）：
- **默认参数**：默认 **`25` 句/批**（夹紧 `1..50`）、`temperature=0.2`、`response_format={"type": "json_object"}`、可选 `reasoning_effort`（`"" | "low" | "medium" | "high"`，空串不发送）。
- **折半与兼容剥离**：
  - `CLOUD_MAX_SPLIT_DEPTH = 2`（HTTP `500`、请求超时或响应格式无效时，重试耗尽后最多递归折半 2 层，产生最多 4 个末级分片）；
  - 遇到 HTTP `400` / `422` 时，在当前批次的请求副本中剥离一个兼容性字段并重试。按 `reasoning_effort`、`response_format` 的顺序查找仍在负载中且命中错误体关键词的字段，无匹配时删除仍在负载中的首个候选字段。后续批次继续使用原请求模板。
- **JSON 解析**：支持 `allow_list=True`（兼容返回对象 `{"translations": [...]}` 或裸数组 `[...]`）。
- **密钥隔离**：API Key 仅读环境变量，请求头走 `Authorization: Bearer <key>`，所有错误与返回值经 `redact_secrets()` 脱敏。

### 5.5 中文后处理与排版（`core/typeset.py`）
- **日/繁异体字归一化**：完整内置 **258 组** `CJK_VARIANT_TO_SIMPLIFIED` 映射（如 `鎧->铠`、`剣->剑`、`竜->龙`、`撃->击` 等），**仅作用于导出视图**，绝不修改 L3 `translated.json`。
- **坏断行修复 `rebalance_chinese_bad_breaks` 精确窗口与安全护栏**：
  - 外层准入：`REBALANCE_MAX_GAP_MS = 250`（仅当相邻间隔 `gap < 250ms` 且两侧非空时触发跨条修复）；
  - 最大边界偏移约束：`REBALANCE_MAX_SHIFT_MS = 1000`（所有 4 个修复阶段的新切分点 `midpoint` 距原中点及左右原始端点的偏移均不得超过 `1000ms`，防止跨长句大幅推轴）；
  - 合并窗口总时长 `duration = t1 - t0 >= 900ms`，切分点 `midpoint` 钳位 `[t0 + 450, t1 - 450]`；
  - **前移（Forward shift）**：句末标点（`。！？!?`）后残留可见字符 `<= 6`（且不含内部停顿标点或句末语气词 `_ZH_MODAL_ENDINGS`），或逗号/顿号/分号/冒号后残留 `<= 5` 字符且匹配 `ZH_FORWARD_TAILS`（左侧去标点 `>= 4` 字符，且不跨成对定界符）；
  - **短语启发式切分（Phrase cuts）**：仅当左句未以 `_ZH_ALL_SENTENCE_END` 结束，按 5 类规则（标点引导词 `ZH_PUNCTUATED_LEAD_INS`、口语空格引导词 `ZH_SPOKEN_LEAD_INS`、代词主谓边界、数字+量词 `ZH_NUMBER_UNITS`、程度副词/的/得边界）切分，并强制校验左侧去标点 `>= 4`、右侧去标点 `>= 2` 及 `_balanced_chinese_delimiters()` 成对括号平衡；
  - **后拉（Backward pull）**：左句非 `_ZH_ALL_SENTENCE_END`/分号/冒号/左括号时，向右句首句末标点拉取 `<= 5` 个可见字符（右余部去标点 `>= 2` 字符，且括号在 `head` 内闭合）；
  - **依赖尾/悬空虚词兜底修复**：满足 `chinese_dependent_tail(right)`（`<= 6` 字符）或 `left.endswith(ZH_DANGLING_WORDS)`；优先按停顿评分重选合法切分点，并向 `pause_anchors` 在 **`±600ms`**（且距估计点 `±600ms`、保留 `min 500ms` 若 `duration >= 1000ms`）吸附；无合法切点且总长 `<= 9` 字（或 `<= max_cue_chars` 且 `duration <= 6500ms`）时合并为单条。
- **两行均衡折行**：
  - 单行 **`<= 20` 字**，最多 **`2` 行**；
  - `_wrap_balanced_two_lines` 按优先级分级：Tier 0（句末标点 `。！？`） > Tier 1（`；，、——`） > Tier 2（`：`） > **Tier 3（口语空格优先折行，要求两侧去标点 `>= 4` 且邻接 `ZH_PAUSE_NEIGHBOR` 中文/标点字符）** > Tier 4（合法虚词/连词边界）；全程保护成对定界符 `《「『“（(` 与连字符/特定词组。

### 5.6 纯 Python `.srt` 与 `.ass` 导出（`core/render.py`）
- **`.srt` 导出**：支持 `zh`（仅译文）、`bilingual`（中文在上 / 原文在下）、`both`（同时导出 `.zh.srt` 与 `.bilingual.srt`）；`-->` 替换为 `→`；使用纯 Python SRT 解析器校验 `zh` 视图每条不超过 `2` 行，零 `pysubs2`。
- **`.ass` 2 套视觉预设**（1080p `1920x1080` 基准）：
  - 基准参数：`size=82`、`bold=-1`、`outline=4.5`、`shadow=2.5`、`alignment=2`、`margin_l=60`、`margin_r=60`、`margin_v=50`。
  - `default`：`BorderStyle=1`、`Outline=4.5`、`Shadow=2.5`、`OutlineColour=&H00000000`、`BackColour=&H00000000`。
  - `cc_box`：`BorderStyle=3`、`Outline=10`、**`Shadow=0`**、`OutlineColour=&H26000000`、`BackColour=&H26000000`。
- **分辨率等比缩放与跨平台字体回退**：
  - 缩放系数：`scale = min(width / 1920, height / 1080)`（兼顾 16:9 横屏、720p/4K 与竖屏视频），`size`、`outline`、`shadow`、`margin_l/r/v` 按比例缩放，放开 4K 下 `size > 100` 的校验上限（允许 `8..320`）。
  - 跨平台字体回退与真实探测：优先匹配 `Noto Sans CJK SC` / `Source Han Sans SC`（系数 `1.0`）；Linux 回退 `WenQuanYi Micro Hei`、macOS 回退 `PingFang SC` / `Hiragino Sans GB`、Windows 回退 `Microsoft YaHei` / `SimHei` / `DengXian`。优先调用 `fc-list` 探测已安装字族；若无 `fc-list`，Windows 回退扫描注册表（`HKLM`/`HKCU\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts`）与系统/用户 `Fonts` 目录中的字体文件名，macOS 回退扫描 `/System/Library/Fonts`、`/Library/Fonts`、`~/Library/Fonts`。回退至系统黑体时，自动将渲染字号乘以 **`0.78~0.85`**（默认 `0.82`）补偿视觉字宽。

### 5.7 独立硬字幕压制 `burn`（`adapters/media.py`）
- 预检 `ffmpeg -hide_banner -filters` 必须包含 `subtitles` 滤镜；
- 默认命令参数：`-c:v libx264 -preset veryfast -crf 23 -threads 0 -pix_fmt yuv420p -c:a aac -movflags +faststart`；
- 压制到 `.part.mp4` 后校验：文件非空、`abs(output_duration - input_duration) < 0.3s`、完整 `ffmpeg -xerror -f null -` 解码通过后，执行 `os.replace()` 落盘。

---

## 6. 纯函数内核公开接口（`src/subja/core/`）

> 本节定义 `src/subja/core/` 纯函数内核模块的公开接口。内核仅允许导入标准库与 `subja.schema` 中的纯数据类（`AsrDocument` / `SourceUnit` / `PauseAnchor` 等），严禁导入 `httpx` / `subprocess` / `filelock` / `platformdirs`，不读取 `os.environ`，不执行任何文件读写（`whisper.log` / `whisper.native.json` 内容由外壳读入后以 `str` / `dict` 传入）。

### 6.1 `core/timeline.py`
- 内部单元类型：`Unit = tuple[str, int, int]`（`text, start_ms, end_ms`）；`VadTuple = tuple[int, int, int, int]`（`vad_start, vad_end, orig_start, orig_end`，毫秒）。
- `parse_whisper_vad_map(log_text: str) -> list[VadTuple]`：解析 `vad_segment_info`，秒 -> `round(x*1000)`，要求 `vad_start < vad_end` 且 `orig_start <= orig_end`，按元组排序。
- `vad_tuples_to_spans(vad_map) -> tuple[VadSpan, ...]`：转换为 `schema.VadSpan`，丢弃 `orig_start == orig_end` 或在 vad / orig 任一时间轴上与前一项重叠的条目。
- `remap_vad_timestamp(ms, vad_map) -> int`、`restore_whisper_times(tokens, seg_start, seg_end, vad_map)`：将 VAD 空间时间戳还原回全局原片时间轴（`restore_whisper_times` 内部开启静音缝防放大钳位 `clamp_silence_gap=True`）；`vad_map is None`（无 VAD 日志）才启用线性比例回拉分支，`vad_map == []` 视为已知无 VAD。
- `whisper_units(segment, japanese, seg_start, seg_end, vad_map=None) -> list[Unit]`：含 UTF-8 断字恢复、VAD 首尾对齐（`_snap_vad_lead` / `_clamp_vad_tail`）、前导拉伸钳位与极短塌缩修复；`whisper_units_with_stats(...)` 额外返回被钳位单元数。
- `build_asr_document(native_payload: Mapping, language, *, vad_map=None, duration_ms=None, provenance=None) -> AsrDocument`：仅保留至少产生一个单元的 Whisper 段并重新编号为连续 0-based；对时间戳做单调化（`start = max(start, prev_end)`，`end = max(end, start + 1)`），并对 `<= 20ms` 的极短段在无碰撞前提下扩至最多 `250ms`。`TimingQuality.mode`：无 token -> `segment_only`；有 token 且任一段实际发生 VAD 还原 -> `token_vad_restored`；否则 `token_raw`。`spans[*].source_kind`：有 token 的段为 `token_unit`，无 token 回退整段为 `segment_fallback`。

### 6.2 `core/segment.py`
- `Cue = tuple[str, int, int]`；公开输出 `SpeechCue(text, start_ms, end_ms, source_segment_indices)`（冻结 dataclass）。
- `is_punctuation_only(text)`、`strip_punctuation(text)`、`filter_whisper_hallucinations(cues) -> list[Cue]`、`split_whisper_span`、`merge_whisper_fragments`、`whisper_groups`、`whisper_pause_seals`。
- `regroup_whisper_transcription(doc: AsrDocument, pacing: Literal["tight", "sentence"] = "tight") -> list[SpeechCue]`：基于 `doc.spans` / `doc.segments` 与 `doc.vad_map` 重组（`±80ms` padding 以所在 Whisper 段边界为上限）。`pacing="tight"` 且 `ja` 时启用 `lower_balance=0.25`、`TIGHT_SEGMENT_SEAL_GAP_MS = 350`、`TIGHT_MAX_MERGE_MS = 6500`、`TIGHT_HARD_MAX_MS = 7000`、`700~1000ms` 条件封口与 `JA_VERB_TAILS`/短尾词防碎尾；其余情形采用通用非 tight 分段参数。
- `build_sentence_segments(cues, language) -> tuple[tuple[SourceUnit, ...], tuple[int, ...]]`：`sentence` 合句（`<=10000ms` 且 `<=65` 字、句末或 `gap >= 800ms` 封口、自然边界回溯），锚点 `PauseAnchor(t_ms=(left.end+right.start)//2, char_ratio, gap_ms)`；第二项为全文档去重升序的 `pause_anchors_ms`。
- `build_tight_source_units(cues, language)` 返回同型结果（无锚点，`pause_anchors_ms=()`）；`segment_asr_document(doc, mode)` 为统一入口（`mode` 同时作为 `pacing`）。`SourceUnit.id = f"u-{index + 1:06d}"`。

### 6.3 `core/glossary.py`
- `MODEL_CONTROL_TOKENS`、`MAX_GLOSSARY_ENTRIES = 40`、`GLOSSARY_LIMITS = {"src": 64, "dst": 64, "note": 40}`。
- `sanitize_asr_prompt(text, language) -> str | None`、`normalize_glossary(raw, *, max_entries=40, strict=False) -> list[dict]`（默认对 `src` 去重并忽略超出上限的合法条目；`strict=True` 时超限抛错）、`format_glossary_section(glossary, heading) -> str`；校验失败抛 `GlossaryError(ValueError)`。

### 6.4 `core/translator.py`
- `PROMPT_VERSIONS = {"ja": "v5", "en": "v3"}`、`collapse_repeats(text)`、`prepare_translation_items(texts, start=0)`、`build_system_prompt(language, glossary)`、`build_retry_system_prompt(glossary)`、`build_batch_messages(system, source_texts, translated_texts, batch)`（`context_previous` 取前 3 句，按下标对齐）。
- `strip_think_blocks`、`strip_json_fence`、`parse_batch_translations(content, indices, *, allow_list=False) -> dict[int, str]`（严格 1:1 index；失败抛 `TranslationParseError(ValueError)`）。
- `ENGLISH_WORD`、`STANDARD_ACRONYMS`（97 词）、`find_stray_english_words(source_items, translated_map, glossary)`。
- `numeric_tokens(text)`、`normalize_numbers(text, *, title_numerals=())`（汉字两位数 -> 阿拉伯数字、`AAA -> 3A`；特定作品名的罗马数字改写不硬编码，由调用方按需通过 `title_numerals` 传入标题前缀）。
- `translation_qc(sources, translations, duration_ms, language, rules=QcRules()) -> QcReport`；`QcIssue(id, code, range)`；`QcReport.status ∈ {"PASS", "PASS_WITH_WARNINGS", "NEEDS_ATTENTION"}`。非阻断代码：`SOURCE_CONTINUATION`、`ASR_LONG_GAP_OR_STRETCH`（相邻间隔 `> 8000ms` 或单条时长 `> 10000ms`，`range` 为 `MM:SS-MM:SS`）。`QcRules` 默认值含 `min_translation_ratio=0.2`。

### 6.5 `core/typeset.py`
- `DisplayCue(id: str, start_ms: int, end_ms: int, text: str, source_text: str = "")`（冻结 dataclass，导出视图对象，绝不改写输入 `TranslatedUnit`）。
- `CJK_VARIANT_TO_SIMPLIFIED`（258 组 `str.maketrans` 映射表）与 `normalize_cjk_variant_chars(text: str) -> str`。
- 避头尾布局：`layout_units(text: str) -> list[str]`、`layout_wrap(text: str, limit: int) -> list[str] | None`。
- 成对定界符与切分：`chinese_dependent_tail`、`_paired_protected_indices`、`_balanced_chinese_delimiters`、`chinese_split_points`。
- 两行均衡折行与坏断行修复：`_wrap_balanced_two_lines(text, max_chars=20)`、`wrap_chinese_cue`、`rebalance_chinese_bad_breaks(rows, pause_anchors=None, *, max_cue_chars=None, max_chars_per_line=20, max_lines=2)`（`REBALANCE_MAX_GAP_MS = 250`、`REBALANCE_MAX_SHIFT_MS = 1000`，含前移 `<= 6`/`<= 5` 字符、5 类短语切分含 `ZH_HEAD_BOUNDARY`、后拉、依赖尾/悬空虚词兜底与 `±600ms` 锚点吸附，`duration >= 900ms` 与 `[t0+450, t1-450]` 安全护栏）。
- 译后分条：`split_sentence_translation_rows(rows, anchors_by_id=None, *, max_chars_per_line=20, max_lines=2, max_cue_chars=26)`（默认 `max_cue_chars=26`，支持覆写，`±800ms` 停顿吸附，单条最小 `700ms`）；`split_long_subtitle_rows(rows, *, max_chars_per_line=20, max_lines=2, min_chunk_ms=100, max_cue_chars=None)`；统一入口 `typeset_translated_units(units, *, mode="tight", pause_anchors_ms=None, max_cue_chars=None, max_chars_per_line=20, max_lines=2) -> list[DisplayCue]`。

### 6.6 `core/render.py`
- `RenderError(ValueError)`、`AssStyle`、`RenderedAss(content: str, event_count: int, style: AssStyle)`、`ParsedSrtCue(index: int, start_ms: int, end_ms: int, text: str)`。
- 字体与样式：`parse_resolution(resolution: str) -> tuple[int, int]`、`select_font(preferred=None, *, available_fonts=None, platform="linux") -> str`、`font_size_factor(font_name: str, *, system_gothic_scale=0.82) -> float`（`0.78..0.85`）、`resolve_ass_style(preset="default", *, width=1920, height=1080, margin_v=None, font=None, available_fonts=None, platform="linux", system_gothic_scale=0.82) -> AssStyle`（缩放系数 `min(width/1920, height/1080)`，4K 字号上限 `8..320`）。
- 纯 Python `.srt`（零 `pysubs2`）：`format_srt_timestamp`、`parse_srt_timestamp`、`render_srt(cues, *, fmt="zh")`（`-->` 转 `→`，`bilingual` 为中文在上 / 原文在下）、`render_srt_bundle(cues, *, srt_format="both") -> dict[str, str]`、`parse_srt(content: str) -> list[ParsedSrtCue]`、`validate_srt_line_counts(srt_text: str, *, max_lines=2) -> list[dict[str, Any]]`。
- 纯 Python `.ass`：`format_ass_timestamp`、`escape_ass_text`、`render_ass(cues, style: AssStyle) -> RenderedAss`（每条字幕始终生成一个 Layer 0、样式为 `Default` 的事件，`event_count == len(cues)`）。

---

## 7. 外部适配层公开接口

- `config` 提供 `resolve_model(model=None, *, backend="ollama")`、`resolve_ollama_url(url=None)`、`resolve_openai_base_url(url=None)` 与 `get_openai_api_key()`。显式值优先于环境变量，OpenAI 兼容本地服务可在无密钥时调用。Base URL 支持 HTTP(S) 和可选路径前缀。统一用 `redact_secrets(text, secrets=())` 屏蔽 Bearer 凭据、`sk-…` 与显式及已配置的密钥。
- `resolve_executable(name, override=None)`、`resolve_whisper_bin(override=None)`、`resolve_whisper_model(override=None)` 与 `resolve_vad_model(override=None)` 返回可用路径，未命中时抛出 `ConfigError`。默认自动探测优先使用 `platformdirs.user_data_dir("subja", appauthor=False)` / `user_cache_dir("subja", appauthor=False)` 下的单层 `models/`（如 Windows `%LOCALAPPDATA%\subja\models\`），在 Windows 上继续兼容回退旧双层目录（`appauthor="subja"`）；使用 `ggml-large-v3-turbo.bin` 和 `ggml-silero-v6.2.0.bin`。`detect_cjk_font(preferred=None)` 返回 `(font_name, scale)`。
- `media.probe_media(path, *, ffprobe="ffprobe") -> MediaInfo` 返回 `duration_ms`、`width`、`height` 与 `audio_tracks`（索引、编码、声道、采样率与语言），纯音频分辨率为 `0 × 0`。 `extract_audio_wav(source, output, *, ffmpeg="ffmpeg", cancel_event=None) -> Path`、`check_subtitles_filter(*, ffmpeg="ffmpeg") -> bool`、`burn_subtitles(source, subtitles, output, *, ffmpeg="ffmpeg", ffprobe="ffprobe", crf=23, preset="veryfast", threads=0, audio_codec="aac", cancel_event=None) -> Path` 处理本地文件。压制支持无音轨视频。进程及校验失败抛出 `MediaError`。
- `whisper.run_whisper_asr(audio, work_dir, *, language="ja", whisper_bin=None, whisper_model=None, vad_model=None, threads=4, prompt=None, duration_ms=None, cancel_event=None) -> AsrDocument` 接受 `WorkDir` 或工作目录路径，采集 L1 原生 JSON 与日志，由调用方提交标准 ASR 缓存。 `import_from_srt(path, *, language="ja", duration_ms=None) -> AsrDocument` 保留原 cue 时间，拒绝重叠或乱序，使用 `imported_srt`。适配器失败抛出 `WhisperError`。
- 两个翻译模块均提供 `translate(sources, *, model=None, base_url=None, batch_size=None, glossary=None, work_dir=None, binding_hash=None, transport=None, on_batch_progress=None, cancel_event=None) -> tuple[TranslatedUnit, ...]`。语种与模式取自 `SourceUnit`，可注入 HTTPX transport。Ollama 另接收 `num_ctx=8192`（最低 6144）、`unload_after=False`，OpenAI 另接收 `reasoning_effort=""`。一次常规请求最多三次尝试，净重译仅尝试一次并按漏词减少量决定是否采纳。
- 持久化翻译时须同时提供 `WorkDir` 和 L3 binding hash。调用方持有 `WorkDir.lock()` 并负责最终提交 `translated.json`。适配器校验批次范围及源条目对齐，复用对应缓存，每个原始批次完成后原子落盘。OpenAI 使用 `usage.json` 记录本次调用的请求、重试、拆批次数及 Token 汇总，含失败前已发生的请求。翻译请求或缓存处理失败抛出脱敏后的 `TranslationError`。

- `on_batch_progress: Callable[[int, int, bool, str], None] | None` 在每个原始批次完成或从缓存恢复后收到 `(completed, total, cache_hit, message)`。计数按原始批次统计，折半子请求不单独计数。
- 适配器的 `cancel_event` 为可选的 `threading.Event`。翻译在请求、重试等待及批次边界检查，取消时抛出 `TranslationCancelledError(TranslationError)`。已发出的同步 HTTP 请求仍受原请求的超时约束，已落盘批次可供续跑。
- 提取音频、压制及 Whisper 识别传入取消事件时，子进程以最多 `0.1s` 的等待间隔轮询。取消时尝试终止进程，等待最多 `2s` 后强制结束并回收。各适配器清理本次暂存目录。媒体操作抛出 `MediaCancelledError(MediaError)`，识别抛出 `WhisperCancelledError(WhisperError)`。公开的 `probe_media()` 与 `check_subtitles_filter()` 签名无取消参数，压制内部的探测和校验会收到取消事件。

---

## 8. 流水线与命令入口

- `ProgressEvent(stage: str, current: int, total: int, cache_hit: bool = False, message: str = "")` 是冻结的 dataclass。`on_progress: Callable[[ProgressEvent], None] | None` 接收阶段 `l1_asr`、`l2_segment`、`l3_translate`、`l4_render` 或 `burn` 的事件。L3 按原始批次计数，提取音频、执行 Whisper 和压制的开始事件使用 `0/0`。消息经过脱敏。`run_pipeline()` 的字符串回调 `progress` 仍可用。
- `run_pipeline()`、`render_pipeline()` 和 `burn_pipeline()` 接受可选 `cancel_event: threading.Event | None`。流水线在阶段边界检查取消，并将适配器取消转换成 `PipelineCancelledError(PipelineError)`。执行中的 `run_pipeline()` 中断后将 manifest 标记为 `incomplete`。已提交的缓存层和批次仍可按原绑定复用。
- `pipeline.preview_render_pipeline(input_path: str | Path, *, work_dir=None, srt_format="both", style="default", margin_v=None, font=None, max_cue_chars=None, resolution=None) -> dict[str, Any]` 在现有工作目录锁下读取已提交的 L3、匹配的 L2 和 QC，在内存中按导出规则排版，零模型调用和零字幕导出。返回 `units`（原始 L3 条目）、`rows`（`id`、`start_ms`、`end_ms`、`zh_text`、`source_text`、`lines`、`max_line_chars`、映射到 L3 的 `source_indices`）、`stats`（`cue_count`、`max_line_chars`、`two_line_ratio`、`three_line_count`）、`resolution`、`style`、`srt_format`、`mode`、`max_cue_chars`、`font` 和可空的 `qc`。
- `pipeline.update_translations_pipeline(input_path: str | Path, edits: Mapping[int, str], *, work_dir=None) -> dict[str, Any]` 在入口锁和工作目录锁内按现有零基索引替换非空白译文。保留条数、ID、时间轴、原文、锚点、L3 绑定及源摘要。原子写入译文、更新 L3 manifest 条目，并重算译文 QC，合并原有 `ASR_*` 告警。后续写入失败时恢复原译文及已更新的 manifest。返回 `unit_count`、`updated_count` 和 `qc`。更新导出成品可另行调用 `render_pipeline()`。
- `pipeline.run_pipeline(input_path: str | Path | None = None, *, language="ja", mode="tight", backend="ollama", model=None, ollama_url=None, openai_base_url=None, batch_size=None, reasoning_effort="", unload_after=False, glossary=None, asr_prompt=None, whisper_bin=None, whisper_model=None, vad_model=None, threads=4, from_srt=None, srt_format="both", style="default", margin_v=None, font=None, max_cue_chars=None, resolution=None, out_dir=None, work_dir=None, burn=False, force_asr=False, force_translate=False, progress: Callable[[str], None] | None = None, on_progress=None, cancel_event=None) -> PipelineResult` 执行 §4.1。结果包含 `work_dir`、`outputs`、`reused_layers` 和可选 `burned_video`。指定视频路径并通过 `--from-srt` 导入时，沿用该视频的工作目录。视频不存在时仍可导出字幕。SRT 导入的 ASR 缓存与视频分辨率独立绑定，顶层 manifest 记录导入路径以防复渲染覆盖原字幕。Whisper 文件标识使用实际路径、大小与修改时间。
- `pipeline.render_pipeline(input_path: str | Path, *, work_dir=None, srt_format="both", style="default", margin_v=None, font=None, max_cue_chars=None, resolution=None, out_dir=None, on_progress=None, cancel_event=None) -> PipelineResult` 执行 §4.2。直接指定工作目录时，输出名与默认输出位置取自顶层 manifest 的输入路径，缺失时从工作目录名去掉 `.work` 推断。复渲染要求顶层 manifest 中的 L3 绑定与完整、有效的译文缓存匹配。
- `pipeline.burn_pipeline(video: str | Path, *, ass=None, work_dir=None, out=None, crf=23, preset="veryfast", threads=0, audio_codec="aac", on_progress=None, cancel_event=None) -> Path` 执行 §4.3，编码参数转交 `media.burn_subtitles()`。
- `pipeline.run_doctor(*, ollama_url=None, openai_base_url=None, whisper_bin=None) -> dict` 通过 Ollama `/api/tags` 与 OpenAI 兼容 `/models` 检查连通性，并报告环境变量是否存在。
- `pipeline.clean_work_dir(input_path: str | Path, *, work_dir=None, layer="l4", all=False, dry_run=False, yes=False, confirm: Callable[[list[Path]], bool] | None = None) -> list[Path]` 从选定层级清理至 L4。`layer="all"` 保留顶层 manifest 和锁，`all=True` 移除工作目录。清理前校验目录和 manifest，拒绝符号链接，整目录清理还会拒绝含无关文件的目录。删除前须提供 `yes=True` 或通过确认回调。`dry_run=True` 返回计划路径。工作目录外的成品保留。工作目录旁的 `.<work-dir-name>.subja.lock` 序列化进入工作目录和整目录清理，以便安全删除内部锁。
- `cli.build_parser() -> argparse.ArgumentParser` 和 `cli.main(argv: list[str] | None = None) -> int` 暴露 §4 命令。成功返回 0，业务失败返回 1，参数错误返回 2，中断返回 130。非交互删除须使用 `--yes`。
- 两个后端的 `usage.json` 统计本次翻译调用的请求、重试、拆批和可用 Token 信息。重新执行命中 L3 时保留已有报告。
- `config.available_cjk_fonts() -> list[str]` 返回匹配跨平台回退列表的已安装字体。`config.detect_cjk_font(preferred=None, *, available_fonts=None)` 可接受已探测的字体列表，供 `doctor` 同时报告已安装的候选字体、实际采用的字体和缩放系数。

---

## 9. `subja.web` 本地 WebUI API 与安全契约

`create_app(*, root, host="127.0.0.1", port=8765, static_dir=None, job_manager=None, ollama_transport=None) -> FastAPI` 创建应用。`root` 必须是已存在的目录。应用生命周期管理任务队列，静态资源默认来自随包分发的 `subja/web/static/`。

### 9.1 路由、请求与状态码

表中列出各路由的业务状态码。所有 `/api/*` 路由还会统一拒绝不合规的请求头（`403`）和凭据查询参数（`422`）。请求验证失败返回 `422`，方法不匹配返回 `405`，未预期的服务端异常返回 `500`。业务错误包含脱敏的 `detail`，请求校验错误仅保留 `type`、`loc`、`msg`。

| 方法与路由 | 参数或请求体 | 响应 |
| --- | --- | --- |
| `GET /` | 无 | `200`，工作台 HTML。首页资源缺失或不安全时返回最小 HTML 页面。 |
| `GET /static/{asset_path:path}` | 静态资源相对路径 | `200`，HTML、CSS、JS 或 SVG，并带 `Cache-Control: no-cache` 与 `X-Content-Type-Options: nosniff`。不安全路径或悬空链接 `403`，资源缺失或类型不支持 `404`。范围请求由 Starlette 文件响应处理（`206`、`400`、`416`）。 |
| `GET /api/health` | 无 | `200`，`{status, version, root_name}`。 |
| `GET /api/doctor` | 可选查询参数 `ollama_url`、`openai_base_url` | `200`，脱敏诊断及后端连通性。OpenAI 端点覆写不合规 `400`。 |
| `GET /api/ollama/models` | 可选查询参数 `ollama_url` | `200`，`{reachable, models, recommended, configured_model, error}`。探测失败以 `reachable: false` 表示。URL 配置非法 `400`。 |
| `GET /api/files` | 查询参数 `path=""`，空值代表根目录 | `200`，`{path, entries}`，包含目录、工作目录、支持的视频及 SRT/ASS/JSON 文件。`video` 与 `srt` 条目额外返回只读 `disk_stage`（`"none" \| "translated" \| "burned"`）。目标非目录 `400`，路径不安全 `403`，目标缺失 `404`。 |
| `POST /api/files/clean-caches` | `CleanDirectoryCachesRequest` | `200`，`{path, dry_run, work_dirs, total_count, total_files, total_bytes, deleted, skipped_locked}`。仅清理目标目录下一级合法 `.work` 目录并跳过锁占用目录；真实删除后自动清除被删目录对应的终态任务卡。未确认删除或非目录 `400`，路径不安全 `403`，目标缺失 `404`。 |
| `GET /api/workspace` | 必填查询参数 `path` | `200`，`{target_path, work_dir, exists, manifest, layers, qc, usage, outputs, media_id, media_url}`。接受视频、SRT 或 `.work` 目录，工作目录缺失时可返回 `exists: false`。目标类型或缓存无效 `400`，路径不安全 `403`，目标缺失 `404`。 |
| `POST /api/workspace/preview` | `PreviewRequest` | `200`，流水线预览结果。L3 或选项无效 `400`，路径不安全 `403`，目标缺失 `404`，工作目录锁占用 `409`。 |
| `PATCH /api/workspace/translations` | `UpdateTranslationsRequest` | `200`，`{unit_count, updated_count, qc}`。L3 无效或索引越界 `400`，路径不安全 `403`，目标缺失 `404`，工作目录锁占用 `409`。 |
| `POST /api/workspace/render` | `RenderRequest` | `200`，`{work_dir, outputs, reused_layers, burned_video}`，路径相对工作区。L3 或选项无效 `400`，路径不安全 `403`，目标缺失 `404`，工作目录锁占用 `409`。 |
| `POST /api/workspace/clean` | `CleanRequest` | `200`，`{paths, dry_run}`。真实清理成功后同步清除对应目标的终态任务记录（不影响进行中任务）。未确认删除、工作目录或缓存无效 `400`，路径不安全 `403`，输入目标缺失 `404`，工作目录锁占用 `409`。 |
| `GET /api/media/{media_id}` | 媒体 ID，可选 `Range` 请求头 | `200` 全文件流或 `206` 单段字节流。路径重新检查失败 `403`，未知或已失效 ID `404`，无效或不可满足的范围 `416`。 |
| `GET /api/jobs` | 无 | `200`，任务快照列表，最新提交的任务在前（按规范化目标单槽去重）。 |
| `POST /api/jobs/run` | `RunJobRequest` | `202`，排队快照。若同一规范化目标已有 `queued`/`running` 任务（`run` 或 `burn`），返回 `409 Conflict`；若仅有旧终态记录则原子覆盖。提交时输入或配置无效 `400`，路径不安全 `403`，文件缺失 `404`。 |
| `POST /api/jobs/burn` | `BurnJobRequest` | `202`，排队快照。若同一规范化目标已有 `queued`/`running` 任务（`run` 或 `burn`），返回 `409 Conflict`；若仅有旧终态记录则原子覆盖。提交时输入无效 `400`，路径不安全 `403`，文件缺失 `404`。 |
| `GET /api/jobs/{job_id}` | 任务 ID | `200`，任务快照。未知 ID `404`。 |
| `POST /api/jobs/{job_id}/cancel` | 任务 ID，空请求体或空 JSON 对象 | `200`，当前任务快照。未知 ID `404`。 |
| `DELETE /api/jobs/{job_id}` | 任务 ID | `200`，`{deleted: true, job_id, target}`。仅允许清除终态（`completed`/`failed`/`cancelled`）记录；进行中返回 `409 Conflict`，未知 ID `404`，跨站写入 `403`。 |
| `GET /api/jobs/{job_id}/events` | 任务 ID | `200`，`text/event-stream`。未知 ID `404`。 |

### 9.2 JSON 请求模型

所有请求模型均使用 Pydantic `extra="forbid"`，没有凭据字段。未给出默认值的可选字段默认为 `null`。数值和布尔参数采用严格整数及布尔类型。

- **通用渲染参数**包括 `srt_format=both`（`zh / bilingual / both`）、`style=default`（`default / cc_box`）、`margin_v`（`0..300`）、`font`、`max_cue_chars`（`>=1`）和 `resolution`（受支持的 `WxH`）。省略可选值时使用 CLI 对应的渲染默认逻辑。
- **`RunJobRequest`** 接受通用渲染参数，至少提供一个非空白的 `input_path` 或 `from_srt`。其他字段为 `language=ja`、`mode=tight`、`backend=ollama`、`model`、`ollama_url`、`openai_base_url`、`batch_size`（`1..50`）、`reasoning_effort=""`、`unload_after=false`、`glossary_path`（`.json` 文件）、`asr_prompt`、`threads=4`（`>=1`）、`out_dir`、`burn=false`、`force_asr=false`、`force_translate=false`。翻译选项与 CLI 同义。
- **`BurnJobRequest`** 要求非空白 `video_path`，另有可选 `ass_path`、`out_path` 和编码参数 `crf=23`（`0..51`）、`preset=veryfast`、`threads=0`（`>=0`）、`audio_codec=aac`。省略字幕或输出路径时采用 CLI 的推断规则。
- **`PreviewRequest`** 与 **`RenderRequest`** 需要非空白 `target_path`，接受通用渲染参数。`RenderRequest` 另接受 `out_dir`。
- **`UpdateTranslationsRequest`** 需要非空白 `target_path` 和非空 `edits` 对象。键是零基 L3 条目索引，用十进制字符串表示，转换为整数后须唯一。值为非空白译文。
- **`CleanRequest`** 需要非空白 `target_path`，另有 `layer=l4`（`l1 / l2 / l3 / l4 / all`）、`all=false`、`dry_run=true`、`confirm=false`。实际删除须同时传入 `dry_run=false` 和 `confirm=true`。
- **`CleanDirectoryCachesRequest`** 接受 `path=""`（默认根目录）、`dry_run=false`、`confirm=false`。非试跑删除须传入 `confirm=true`。
- **`CancelRequest`** 没有可设置的字段。

### 9.3 本地绑定、路径与凭据

- CLI 默认绑定 `127.0.0.1`。显式 `--host` 可改变监听范围。`/api/*` 要求恰有一个 `Host` 头，主机名须为 `127.0.0.1`、`localhost`、`::1` 或显式配置的非通配主机。对 `POST / PUT / PATCH / DELETE` 同时拒绝 `Sec-Fetch-Site: cross-site`，存在 `Origin` 时须为单一的 `http://<allowed-host>[:port]`。主机名与 Origin 检查均不比较端口。拒绝时返回 `403`。
- `PathJail` 仅接受工作区相对路径，拒绝绝对路径、Windows 盘符、`..` 路径分量和 NUL 字符。解析链接时逐段检查越界，写入前也检查相关缓存、暂存路径和输出目标。静态资源受独立资源目录限制，另检查残余 URL 编码。工作区摘要、输出路径与错误信息避免暴露宿主机绝对路径。
- `MediaRegistry` 在查询工作区时为获准视频注册进程内不透明 ID。视频流每次重新检查路径，只接受已注册 ID。`Accept-Ranges: bytes` 表示支持单一开放、闭合或后缀范围。`206` 带 `Content-Range: bytes start-end/size` 和对应的 `Content-Length`，`416` 带 `Content-Range: bytes */size`。
- 查询参数名 `api_key`、`openai_api_key`、`token` 及等价大小写、连字符写法会被拒绝。密钥仅从服务进程的 `SUBJA_OPENAI_API_KEY` 或 `OPENAI_API_KEY` 读取。配置密钥后，OpenAI 兼容的显式端点覆写必须与环境配置解析出的端点一致。

### 9.4 串行任务与 SSE

- `JobManager` 在单个后台线程按提交顺序运行 `run` 和 `burn` 任务，并以 `normalize_target()` 规范化后的相对 POSIX 路径为单槽主键（`run` 与 `burn` 共用同一视频槽位）：进行中（`queued`/`running`）拒绝同目标重复入队并抛出 `JobConflictError`（`409`），已有旧终态记录（`completed`/`failed`/`cancelled`）时在新任务提交锁内原子覆盖；`delete_job()` 仅允许移除终态记录；`clear_terminal_targets()` 在清理缓存后清除对应终态槽位而不影响进行中任务。快照包括 `job_id`、`kind`、`status`、`target`、`created_at`、`started_at`、`finished_at`、`stage`、`current`、`total`、`cache_hit`、`message`、`result` 和 `error`。状态为 `queued`、`running`、`completed`、`failed` 或 `cancelled`。排队任务立即取消。取消运行中任务会设置事件，流水线收到取消后更新终态。取消已终结的任务返回现有快照。
- SSE 帧包含 `event: progress` 或 `event: done` 和 `data: <JSON 任务快照>`，以空行结束。连接建立时重放该任务最近最多 128 条事件，随后发送实时事件。排队、开始及阶段更新发送 `progress`，终态发送 `done` 并结束事件流。连接携带 `Cache-Control: no-cache` 与 `X-Accel-Buffering: no`。
