# API_CONTRACT.md — `subja` V0.1 接口契约与参数规范

本文档记录 `subja` V0.1 的内部数据 Schema、`<video>.work/` 四层缓存规范、5 个 CLI 子命令接口与核心参数规范。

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

## 4. 5 个 CLI 子命令完整参数契约（`subja`）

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
| `--model` | `str` | 无硬编码默认（读取 `SUBJA_MODEL`） | 翻译模型名；未传 `--model` 且未设 `SUBJA_MODEL` 时显式报错，并提示先运行 `ollama list` 查看后再指定 |
| `--ollama-url` | `URL` | `SUBJA_OLLAMA_URL`，回退 `http://127.0.0.1:11434` | Ollama 服务地址 |
| `--openai-base-url` | `URL` | `SUBJA_OPENAI_BASE_URL` | OpenAI 兼容端点 Base URL |
| `--batch-size` | `int` (`1..50`) | Ollama 读 `SUBJA_OLLAMA_BATCH_SIZE`，回退 `tight=15` / `sentence=12`。OpenAI 为 `25` | 单批句数 |
| `--reasoning-effort` | `"" \| low \| medium \| high` | `""`（不发送） | OpenAI 兼容推理强度参数 |
| `--unload-after` | `flag` | `False` | 仅 Ollama：完成后发送 `keep_alive=0` 卸载模型 |
| `--glossary` | `Path` | `None` | JSON 术语表（最多 40 条） |
| `--asr-prompt` | `str` | `None` | Whisper 短词表提示（清洗并截断） |
| `--whisper-bin` | `Path` | 自动发现 `whisper-cli` / `SUBJA_WHISPER_BIN` | `whisper-cli` 可执行路径 |
| `--whisper-model` | `Path` | `SUBJA_WHISPER_MODEL` / `platformdirs` | Whisper GGML 模型文件 |
| `--vad-model` | `Path` | `SUBJA_VAD_MODEL` / `platformdirs` | Silero VAD GGML 模型文件 |
| `--threads` | `int`（`>= 1`） | `4` | Whisper 解码线程数 `-t` |
| `--from-srt` | `Path` | `None` | 跳过 ASR，直接导入人工 CC / 已校验 `.srt`；未启用 `--burn` 时不要求视频文件存在 |
| `--srt-format` | `zh \| bilingual \| both` | `both` | 导出 `.srt` 形态 |
| `--style` | `default \| cc_box \| bottom_bar` | `default` | `.ass` 视觉预设 |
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

---

## 5. 核心参数规范

### 5.1 语种与切轴模式（`core/segment.py`）
- **默认语种**：`--language ja`（保留 `en`）。
- **默认切轴模式**：`--mode tight`（保留 `sentence`）。
- **`tight` 模式**：
  - 日语单段切分目标：`target=32`、`soft_max=36`、`minimum=5` 字符，时长 `<= 5500ms`，`lower_balance=0.25`（非 `tight` 为 `0.35`）；停顿封口：`gap >= 1000ms` 必切，`700 <= gap < 1000` 时仅在累计 `> 10000ms` 或 `> 65` 日文字符时切；禁止在片假名连续、汉字+平假名边界拆词，禁止留下孤立日语动词尾缀 `JA_VERB_TAILS`（`<= 6` 字符）；支持相邻短碎片与标点合并（`< 600ms`, `<= 36` 字, `<= 6500ms`）。
  - 英文单段切分目标：`target=52`、`soft_max=66` 字符、`minimum=3` 词，合并上限 `<= 72` 字符 / `<= 6500ms`。
- **`sentence` 模式**：
  - 译前合并上限：**`10000ms` / `65` 日文字符**（`whisper_length(..., True) <= 65`）；句末标点或 `gap >= 800ms` 立即封口；超限回溯自然边界（逗号或 `gap >= 350ms` 且左侧去标点 `>= 6` 字符且右侧非 `JA_VERB_TAILS`）。
  - 译后拆分：参数化 `--max-cue-chars`，默认锁定为 **`26`**，锚点吸附窗口 `±800ms`，单条最小保留时长 `700ms`。

### 5.2 音频提取与 Whisper 解码（`adapters/media.py` & `core/timeline.py`）
- **音频提取**：`ffmpeg -nostdin -v error -protocol_whitelist file,pipe -i <video> -map 0:a:0 -vn -af aresample=async=1:first_pts=0 -ac 1 -ar 16000 -c:a pcm_s16le`（超时 `300s`）。
- **Whisper 解码参数**：
  - `ja`：`['-t', str(threads), '-ml', '0', '-ojf', '--vad', '-vm', <silero_vad_model>]`
  - `en`：`['-t', str(threads), '-ml', '60', '-sow', '-ojf', '--vad', '-vm', <silero_vad_model>]`
  - **严禁默认传 `-dtw`**（若配置中出现 `-dtw` 直接报错拦截）。
  - **ASR Prompt 清洗**：去 URL，压缩控制字符与空白，`ja` 上限 `80` 字符、`en` 上限 `120` 字符，去除首尾标点。
- **全局时间轴还原与前导拉伸钳位**：
  - 必须解析 `whisper.log` 中的 `vad_segment_info: orig_start: ..., orig_end: ..., vad_start: ..., vad_end: ...` 构建 `vad_map`；
  - 调用 `restore_whisper_times` / `remap_vad_timestamp`（`raw_overflow > 150` 且减小溢出，或 `mapped_distance + 150 < raw_distance`）将拼接 VAD 空间内的 token 时间戳还原回全局原片毫秒时间轴；
  - 前导拉伸钳位：若连续前导单元满足 `dur > 800 * char_len` 且（`dur > 2500 and len(units) > 1` 或 `char_len <= 4 and dur > 1500`），压缩为 `max(400, 300 * char_len)` 并向锚点末尾紧凑回推；
  - 幻觉过滤（`amara.org`、`subtitles/transcribed/captioned by`、`字幕作成/字幕提供`、连续重复致谢及高频循环串）与前后 `±80ms` 安全 padding（严禁越过段边界或发生时间重叠）。

### 5.3 Ollama 原生翻译客户端（`adapters/ollama.py` & `core/translator.py`）
- **模型选择规则（无硬编码默认模型名）**：禁止在代码或配置中硬编码具体 Ollama 模型名（如私有别名）；当未传 `--model` 且环境变量 `SUBJA_MODEL` 未设置时，立即报错退出，提示用户先执行 `ollama list` 查看本地可用模型后通过 `--model <name>` 或 `SUBJA_MODEL` 指定。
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
  - 白名单：`STANDARD_ACRONYMS`（97 个常见游戏/影视/IT 缩写）`∪` 当前句 `source_text` 中的英文单词 `∪` 术语表 `src`/`dst` 中的英文单词；
  - 正则 `ENGLISH_WORD = r'(?<![A-Za-z0-9])[A-Za-z]{3,}(?![A-Za-z0-9])'` 命中白名单外英文即视为漏词；
  - **净重译**：仅抽取命中索引对应的原文条目（**不携带上一轮错误译稿**），以 `temperature=0.05` 单独重译一次；仅当新译文的漏词数量严格小于初稿时才采纳替换。
- **可选卸载**：仅当用户显式开启 `--unload-after` 时，在 `finally` 中向 `POST /api/generate` 发送 `{"model": model, "keep_alive": 0}`（`timeout=30s`）。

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
  - 外层准入：相邻间隔 `gap < 800ms`，两侧非空；
  - 合并窗口总时长 `duration = t1 - t0 >= 900ms`，切分点 `midpoint` 钳位 `[t0 + 450, t1 - 450]`；
  - **前移（Forward shift）**：句末标点后残留可见字符 `<= 20`，或逗号/顿号/分号/冒号后残留 `<= 5` 字符且匹配 `ZH_FORWARD_TAILS`（左侧去标点 `>= 4` 字符，且不跨成对定界符）；
  - **短语启发式切分（Phrase cuts）**：仅当 `gap < 600ms` 且左句未以 `ZH_SENTENCE_END` 结束，按 5 类规则（标点引导词 `ZH_PUNCTUATED_LEAD_INS`、口语空格引导词 `ZH_SPOKEN_LEAD_INS`、代词主谓边界、数字+量词 `ZH_NUMBER_UNITS`、程度副词/的/得边界）切分，并强制校验左侧去标点 `>= 4`、右侧去标点 `>= 2` 及 `_balanced_chinese_delimiters()` 成对括号平衡；
  - **后拉（Backward pull）**：左句非句末/分号/冒号/左括号时，向右句首句末标点拉取 `<= 5` 个可见字符（右余部去标点 `>= 2` 字符，且括号在 `head` 内闭合）；
  - **依赖尾/悬空虚词兜底修复**：`gap < 600ms` 且满足 `chinese_dependent_tail(right)`（`<= 6` 字符）或 `left.endswith(ZH_DANGLING_WORDS)`；优先按停顿评分重选合法切分点，并向 `pause_anchors` 在 **`±600ms`**（且距估计点 `±600ms`、保留 `min 500ms` 若 `duration >= 1000ms`）吸附；无合法切点且总长 `<= 9` 字（或 `<= max_cue_chars` 且 `duration <= 6500ms`）时合并为单条。
- **两行均衡折行**：
  - 单行 **`<= 20` 字**，最多 **`2` 行**；
  - `_wrap_balanced_two_lines` 按优先级分级：Tier 0（句末标点 `。！？`） > Tier 1（`；，、——`） > Tier 2（`：`） > **Tier 3（口语空格优先折行，要求两侧去标点 `>= 4` 且邻接 `ZH_PAUSE_NEIGHBOR` 中文/标点字符）** > Tier 4（合法虚词/连词边界）；全程保护成对定界符 `《「『“（(` 与连字符/特定词组。

### 5.6 纯 Python `.srt` 与 `.ass` 导出（`core/render.py`）
- **`.srt` 导出**：支持 `zh`（仅译文）、`bilingual`（中文在上 / 原文在下）、`both`（同时导出 `.zh.srt` 与 `.bilingual.srt`）；`-->` 替换为 `→`；使用纯 Python SRT 解析器校验 `zh` 视图每条不超过 `2` 行，零 `pysubs2`。
- **`.ass` 3 套视觉预设**（1080p `1920x1080` 基准）：
  - 基准参数：`size=82`、`bold=-1`、`outline=4.5`、`shadow=2.5`、`alignment=2`、`margin_l=60`、`margin_r=60`、`margin_v=50`。
  - `default`：`BorderStyle=1`、`Outline=4.5`、`Shadow=2.5`、`OutlineColour=&H00000000`、`BackColour=&H00000000`。
  - `cc_box`：`BorderStyle=3`、`Outline=10`、**`Shadow=0`**、`OutlineColour=&H26000000`、`BackColour=&H26000000`。
  - `bottom_bar`：`BorderStyle=1`、`Outline=4.5`、`Shadow=2.5`。每条字幕生成 **Layer 0** `Bar` 半透明黑底（`\1c&H000000&\1a&H26&`，基准 `y_top=830`）与 **Layer 1** `Default` 正文。导出时校验 `ffprobe -show_packets` 包数等于 `2 * len(rows)`。若缺少 `ffprobe`，导出时发出警告并记录 `ass_packet_check="SKIPPED"`。
- **分辨率等比缩放与跨平台字体回退**：
  - 缩放系数：`scale = min(width / 1920, height / 1080)`（兼顾 16:9 横屏、720p/4K 与竖屏视频），`size`、`outline`、`shadow`、`margin_l/r/v`、`y_top`（`round(height * 830 / 1080)`）按比例缩放，放开 4K 下 `size > 100` 的校验上限（允许 `8..320`）。
  - 跨平台字体回退：优先匹配 `Noto Sans CJK SC` / `Source Han Sans SC`（系数 `1.0`）；Linux 回退 `WenQuanYi Micro Hei`、macOS 回退 `PingFang SC` / `Hiragino Sans GB`、Windows 回退 `Microsoft YaHei` / `SimHei`；当回退至系统黑体（`Microsoft YaHei`、`PingFang SC`、`SimHei`、`Hiragino Sans GB` 等字形偏大字体）时，自动将渲染字号乘以 **`0.78~0.85`**（默认 `0.82`）补偿视觉字宽。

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
- `remap_vad_timestamp(ms, vad_map) -> int`、`restore_whisper_times(tokens, seg_start, seg_end, vad_map)`：将 VAD 空间时间戳还原回全局原片时间轴；`vad_map is None`（无 VAD 日志）才启用线性比例回拉分支，`vad_map == []` 视为已知无 VAD。
- `whisper_units(segment, japanese, seg_start, seg_end, vad_map=None) -> list[Unit]`：含 UTF-8 断字恢复与前导拉伸钳位；`whisper_units_with_stats(...)` 额外返回被钳位单元数。
- `build_asr_document(native_payload: Mapping, language, *, vad_map=None, duration_ms=None, provenance=None) -> AsrDocument`：仅保留至少产生一个单元的 Whisper 段并重新编号为连续 0-based；对时间戳做单调化（`start = max(start, prev_end)`，`end = max(end, start + 1)`）。`TimingQuality.mode`：无 token -> `segment_only`；有 token 且任一段实际发生 VAD 还原 -> `token_vad_restored`；否则 `token_raw`。`spans[*].source_kind`：有 token 的段为 `token_unit`，无 token 回退整段为 `segment_fallback`。

### 6.2 `core/segment.py`
- `Cue = tuple[str, int, int]`；公开输出 `SpeechCue(text, start_ms, end_ms, source_segment_indices)`（冻结 dataclass）。
- `is_punctuation_only(text)`、`strip_punctuation(text)`、`filter_whisper_hallucinations(cues) -> list[Cue]`、`split_whisper_span`、`merge_whisper_fragments`、`whisper_groups`、`whisper_pause_seals`。
- `regroup_whisper_transcription(doc: AsrDocument, pacing: Literal["tight", "sentence"] = "tight") -> list[SpeechCue]`：基于 `doc.spans` / `doc.segments` 重组（`±80ms` padding 以所在 Whisper 段边界为上限）。`pacing="tight"` 且 `ja` 时启用 `lower_balance=0.25`、`700~1000ms` 条件封口与 `JA_VERB_TAILS` 防碎尾；其余情形采用通用非 tight 分段参数。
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
- 两行均衡折行与坏断行修复：`_wrap_balanced_two_lines(text, max_chars=20)`、`wrap_chinese_cue`、`rebalance_chinese_bad_breaks(rows, pause_anchors=None, *, max_cue_chars=None, max_chars_per_line=20, max_lines=2)`（前移、5 类短语切分含 `ZH_HEAD_BOUNDARY`、后拉、依赖尾/悬空虚词兜底与 `±600ms` 锚点吸附，`duration >= 900ms` 与 `[t0+450, t1-450]` 安全护栏）。
- 译后分条：`split_sentence_translation_rows(rows, anchors_by_id=None, *, max_chars_per_line=20, max_lines=2, max_cue_chars=26)`（默认 `max_cue_chars=26`，支持覆写，`±800ms` 停顿吸附，单条最小 `700ms`）；`split_long_subtitle_rows(rows, *, max_chars_per_line=20, max_lines=2, min_chunk_ms=100, max_cue_chars=None)`；统一入口 `typeset_translated_units(units, *, mode="tight", pause_anchors_ms=None, max_cue_chars=None, max_chars_per_line=20, max_lines=2) -> list[DisplayCue]`。

### 6.6 `core/render.py`
- `RenderError(ValueError)`、`AssStyle`、`RenderedAss(content: str, event_count: int, style: AssStyle)`、`ParsedSrtCue(index: int, start_ms: int, end_ms: int, text: str)`。
- 字体与样式：`parse_resolution(resolution: str) -> tuple[int, int]`、`select_font(preferred=None, *, available_fonts=None, platform="linux") -> str`、`font_size_factor(font_name: str, *, system_gothic_scale=0.82) -> float`（`0.78..0.85`）、`resolve_ass_style(preset="default", *, width=1920, height=1080, margin_v=None, font=None, available_fonts=None, platform="linux", system_gothic_scale=0.82, bar_y_top=None, bar_alpha="&H26&") -> AssStyle`（缩放系数 `min(width/1920, height/1080)`，4K 字号上限 `8..320`，`bottom_bar` `y_top = round(height * 830 / 1080)`）。
- 纯 Python `.srt`（零 `pysubs2`）：`format_srt_timestamp`、`parse_srt_timestamp`、`render_srt(cues, *, fmt="zh")`（`-->` 转 `→`，`bilingual` 为中文在上 / 原文在下）、`render_srt_bundle(cues, *, srt_format="both") -> dict[str, str]`、`parse_srt(content: str) -> list[ParsedSrtCue]`、`validate_srt_line_counts(srt_text: str, *, max_lines=2) -> list[dict[str, Any]]`。
- 纯 Python `.ass`：`format_ass_timestamp`、`escape_ass_text`、`render_ass(cues, style: AssStyle) -> RenderedAss`（`bottom_bar` 输出 Layer 0 `Bar` + Layer 1 `Default`，`event_count == 2 * len(cues)`）。

---

## 7. 外部适配层公开接口

- `config` 提供 `resolve_model(model=None, *, backend="ollama")`、`resolve_ollama_url(url=None)`、`resolve_openai_base_url(url=None)` 与 `get_openai_api_key()`。显式值优先于环境变量，OpenAI 兼容本地服务可在无密钥时调用。Base URL 支持 HTTP(S) 和可选路径前缀。统一用 `redact_secrets(text, secrets=())` 屏蔽 Bearer 凭据、`sk-…` 与显式及已配置的密钥。
- `resolve_executable(name, override=None)`、`resolve_whisper_bin(override=None)`、`resolve_whisper_model(override=None)` 与 `resolve_vad_model(override=None)` 返回可用路径，未命中时抛出 `ConfigError`。模型自动探测 `platformdirs` 的用户数据及缓存目录下的 `models/`，使用 `ggml-large-v3-turbo.bin` 和 `ggml-silero-v6.2.0.bin`。 `detect_cjk_font(preferred=None)` 返回 `(font_name, scale)`。
- `media.probe_media(path, *, ffprobe="ffprobe") -> MediaInfo` 返回 `duration_ms`、`width`、`height` 与 `audio_tracks`（索引、编码、声道、采样率与语言），纯音频分辨率为 `0 × 0`。 `extract_audio_wav(source, output, *, ffmpeg="ffmpeg") -> Path`、`check_subtitles_filter(*, ffmpeg="ffmpeg") -> bool`、`burn_subtitles(source, subtitles, output, *, ffmpeg="ffmpeg", ffprobe="ffprobe", crf=23, preset="veryfast", threads=0, audio_codec="aac") -> Path` 与 `count_ass_packets(path, *, ffprobe="ffprobe") -> int` 处理本地文件。压制支持无音轨视频。进程及校验失败抛出 `MediaError`。
- `whisper.run_whisper_asr(audio, work_dir, *, language="ja", whisper_bin=None, whisper_model=None, vad_model=None, threads=4, prompt=None, duration_ms=None) -> AsrDocument` 接受 `WorkDir` 或工作目录路径，采集 L1 原生 JSON 与日志，由调用方提交标准 ASR 缓存。 `import_from_srt(path, *, language="ja", duration_ms=None) -> AsrDocument` 保留原 cue 时间，拒绝重叠或乱序，使用 `imported_srt`。适配器失败抛出 `WhisperError`。
- 两个翻译模块均提供 `translate(sources, *, model=None, base_url=None, batch_size=None, glossary=None, work_dir=None, binding_hash=None, transport=None) -> tuple[TranslatedUnit, ...]`。语种与模式取自 `SourceUnit`，可注入 HTTPX transport。Ollama 另接收 `num_ctx=8192`（最低 6144）、`unload_after=False`，OpenAI 另接收 `reasoning_effort=""`。一次常规请求最多三次尝试，净重译仅尝试一次并按漏词减少量决定是否采纳。
- 持久化翻译时须同时提供 `WorkDir` 和 L3 binding hash。调用方持有 `WorkDir.lock()` 并负责最终提交 `translated.json`。适配器校验批次范围及源条目对齐，复用对应缓存，每个原始批次完成后原子落盘。OpenAI 使用 `usage.json` 记录本次调用的请求、重试、拆批次数及 Token 汇总，含失败前已发生的请求。翻译请求或缓存处理失败抛出脱敏后的 `TranslationError`。

---

## 8. 流水线与命令入口

- `pipeline.run_pipeline(input_path: str | Path | None = None, *, language="ja", mode="tight", backend="ollama", model=None, ollama_url=None, openai_base_url=None, batch_size=None, reasoning_effort="", unload_after=False, glossary=None, asr_prompt=None, whisper_bin=None, whisper_model=None, vad_model=None, threads=4, from_srt=None, srt_format="both", style="default", margin_v=None, font=None, max_cue_chars=None, resolution=None, out_dir=None, work_dir=None, burn=False, force_asr=False, force_translate=False, progress: Callable[[str], None] | None = None) -> PipelineResult` 执行 §4.1。结果包含 `work_dir`、`outputs`、`reused_layers` 和可选 `burned_video`。指定视频路径并通过 `--from-srt` 导入时，沿用该视频的工作目录。视频不存在时仍可导出字幕。SRT 导入的 ASR 缓存与视频分辨率独立绑定，顶层 manifest 记录导入路径以防复渲染覆盖原字幕。Whisper 文件标识使用实际路径、大小与修改时间。
- `pipeline.render_pipeline(input_path: str | Path, *, work_dir=None, srt_format="both", style="default", margin_v=None, font=None, max_cue_chars=None, resolution=None, out_dir=None) -> PipelineResult` 执行 §4.2。直接指定工作目录时，输出名与默认输出位置取自顶层 manifest 的输入路径。复渲染要求顶层 manifest 中的 L3 绑定与完整、有效的译文缓存匹配。
- `pipeline.burn_pipeline(video: str | Path, *, ass=None, work_dir=None, out=None, crf=23, preset="veryfast", threads=0, audio_codec="aac", verify_ass_packets=True) -> Path` 执行 §4.3，编码参数转交 `media.burn_subtitles()`。默认对含 `Bar` 对话事件的 ASS 校验包数，校验通过后才开始压制。
- `pipeline.run_doctor(*, ollama_url=None, openai_base_url=None, whisper_bin=None) -> dict` 通过 Ollama `/api/tags` 与 OpenAI 兼容 `/models` 检查连通性，并报告环境变量是否存在。
- `pipeline.clean_work_dir(input_path: str | Path, *, work_dir=None, layer="l4", all=False, dry_run=False, yes=False, confirm: Callable[[list[Path]], bool] | None = None) -> list[Path]` 从选定层级清理至 L4。`layer="all"` 保留顶层 manifest 和锁，`all=True` 移除工作目录。清理前校验目录和 manifest，拒绝符号链接，整目录清理还会拒绝含无关文件的目录。删除前须提供 `yes=True` 或通过确认回调。`dry_run=True` 返回计划路径。工作目录外的成品保留。工作目录旁的 `.<work-dir-name>.subja.lock` 序列化进入工作目录和整目录清理，以便安全删除内部锁。
- `cli.build_parser() -> argparse.ArgumentParser` 和 `cli.main(argv: list[str] | None = None) -> int` 暴露 §4 命令。成功返回 0，业务失败返回 1，参数错误返回 2，中断返回 130。非交互删除须使用 `--yes`。
- 两个后端的 `usage.json` 统计本次翻译调用的请求、重试、拆批和可用 Token 信息。重新执行命中 L3 时保留已有报告。
- `config.available_cjk_fonts() -> list[str]` 返回匹配跨平台回退列表的已安装字体。`config.detect_cjk_font(preferred=None, *, available_fonts=None)` 可接受已探测的字体列表，供 `doctor` 同时报告已安装的候选字体、实际采用的字体和缩放系数。
