# agent-voice-design

把 **Qwen3-TTS 12Hz-1.7B-VoiceDesign**（通过 [CrispASR](https://github.com/CrispStrobe/CrispASR) 的 CPU 推理后端）封装成独立的 Docker Compose HTTP 服务：**输入一段自然语言的音色描述 + 文本，输出一段语音**。

主要用途：用文字「设计」一个音色，合成 3–10 秒的参考音频；再把这条参考音频交给已有的 **VoxCPM-0.5B 服务（8092）** 做克隆和正式旁白合成。

默认端口：**8093**（宿主机 `VOICE_DESIGN_PORT` 可改）。

---

## 它是什么 / 不是什么

| 问题 | 结论 |
|---|---|
| 这个模型本身支持 TTS 吗？ | **支持**。VoiceDesign 就是 Qwen3-TTS 家族的 TTS 模型之一，直接「文本 → 语音」，音色由 `instruct` 文字描述决定（性别、年龄、音色质感、语速、情绪、口音/用途等）。 |
| 它支持参考音频克隆吗？ | **不支持**。克隆参考说话人在 `Qwen3-TTS-12Hz-1.7B-Base`（3 秒克隆）和 `-CustomVoice`（9 个预置音色）上；VoiceDesign 的 prefill 只用 `instruct` 描述，不接 speaker 帧（传 `--voice` 会被 consent gate 拦下）。本服务也不提供克隆入口。 |
| 和 VoxCPM-0.5B 哪个质量好？ | **VoiceDesign / Qwen3-TTS 1.7B 家族整体更好**：24 kHz、10 语言、Seed-TTS-eval / InstructTTSEval 等公开基准优于 VoxCPM-0.5B（后者 0.5B、16 kHz、仅中英）。但 **CPU 上慢约 9 倍**（RTF ≈ 34 vs ≈ 4）。没有 VoiceDesign 与 VoxCPM-0.5B 的正面对比基准，结论来自家族级基准 + 规格。 |
| 所以两个服务是互补的吗？ | **是，最佳实践是分工**：8093 VoiceDesign 负责「设计音色 → 产出参考样本」（一次，慢但值得）；8092 VoxCPM 负责「克隆该样本 → 快速批量合成正式旁白」（按字幕对速、长文本）。这正好对应 Qwen3-TTS 官方 README 的 *Voice Design then Clone* 工作流。 |
| 每次都会是同一个音色吗？ | 同一 `instruct` + `text` + `seed` 结果可复现；换 `seed` 等于同一描述下的不同候选（可用来「抽卡」试音）。要长期固定音色，请保存生成的 wav + 原文作为克隆参考。 |

---

## 目录结构

```
/workspace/agent-voice-design
├── docker-compose.yml          # 服务定义（container_name: agent-voice-design，端口 8093）
├── Dockerfile                  # python:3.11-slim + ffmpeg + CrispASR v0.8.61
├── .env.example                # 环境变量模板（复制为 .env 使用）
├── requirements.txt            # fastapi / uvicorn / pydantic
├── app/
│   └── server.py               # FastAPI 服务：/health /info /design /tts /v1/audio/speech
├── scripts/
│   ├── download-models.sh      # 下载两个 GGUF 模型到 ./models
│   └── voice_design.py         # 纯标准库 CLI 客户端
└── models/
    ├── qwen3-tts-12hz-1.7b-voicedesign-q8_0.gguf   # 2.0 GB，已放置
    └── qwen3-tts-tokenizer-12hz.gguf               # 342 MB，已放置
```

---

## 快速开始

```bash
cd /workspace/agent-voice-design

# 可选：按需修改端口 / API Key / 线程数
cp .env.example .env

docker compose up -d --build
curl -s http://127.0.0.1:8093/health | python3 -m json.tool
```

- 模型已放在 `./models/`（2.4 GB）。若丢失或换机器：`./scripts/download-models.sh`（从 HuggingFace 下载，带断点续传）。
- 构建镜像时会从 GitHub Releases 下载 CrispASR v0.8.61 单文件二进制（46 MB）并安装 `ffmpeg`；需要构建环境能访问 GitHub / PyPI / Debian 源。
- 首次请求要把 2.4 GB 模型读进内存/页缓存（冷盘约 10–30 秒）；服务**每个请求起一个子进程**，请求结束后进程退出、内存释放。

### 宿主机上需要先准备的东西

- Docker 与 Docker Compose v2（`docker compose version`）。
- `./models/` 下两个文件存在（见上）。
- 8093 端口空闲（`ss -ltnp | grep 8093`）。

---

## 资源与性能（16 vCPU 实测）

| 项目 | 实测 / 估算 |
|---|---|
| 模型磁盘 | 2.0 GB + 342 MB |
| 进程内存 | 峰值 RSS ≈ 1.28 GB（内存紧张时 mmap 权重可回收）；内存充足时权重全部驻留约 3.0–3.2 GB |
| KV cache | 448 MiB（f16）；`CRISPASR_KV_QUANT=q8_0` → ~224 MB，`q4_0` → ~112 MB |
| 速度（16 线程） | RTF ≈ 34：5.84 秒中文音频 ≈ 198 秒；1.92 秒 ≈ 67 秒。线程少会更慢 |
| 输出 | 24 kHz 单声道 16-bit WAV（或转 mp3） |
| 并发 | **单并发串行**（进程内排队锁），`/health` 的 `busy` / `waiting` 可看队列 |

建议：`VOICE_DESIGN_THREADS` 设为容器可用核数；设计阶段用短预览句（10–40 字，约 3–10 秒音频）即可，正式长旁白交给 VoxCPM。

---

## API

Base URL：`http://127.0.0.1:8093`（默认无鉴权；设置 `VOICE_DESIGN_API_KEY` 后，客户端需带 `X-API-Key: <key>` 或 `Authorization: Bearer <key>`；`/health`、`/info` 始终公开）。

### GET /health

- `200`：`{"status":"ok", "busy":false, "waiting":0, "threads":16, "auth_required":false, "ffmpeg":true, ...}`
- `503`：模型或二进制缺失，`missing` 字段列出缺失路径（Compose healthcheck 依赖此接口）。

### GET /info

静态信息：支持语言、默认预览文本、`max_text_chars`、`max_speed`、默认 seed、能力声明（`voice_design: true`, `reference_audio_cloning: false`, `preset_voices: false`）。

### POST /design — 音色设计 + TTS

请求体（JSON）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `instruct` | string，必填 | 音色描述（自然语言，中英文均可，≤ 600 字符）。例：`一位三十岁左右的女性配音员，声音温和清亮，语速适中，适合科普旁白。` |
| `text` | string，可选 | 要朗读的文本，≤ 300 字符。**省略**则合成内置预览句（zh：`你好，我是你的新声音。希望这个声音能陪你讲好每一个故事。`；en：`Hello, this is my new voice. I hope it can help tell your story.`） |
| `language` | string，可选 | `zh` / `en` / `ja` / `ko` / `de` / `fr` / `ru` / `pt` / `es` / `it` / `auto`；省略跟随服务默认（默认 auto，可设 `VOICE_DESIGN_DEFAULT_LANG`）。建议显式传。 |
| `seed` | int，可选 | 默认 `42`。同 `instruct` + `text` + `seed` 可复现；换 seed 试听同一描述下的其他候选音色。 |
| `speed` | float，可选 | `0.5`–`2.0`，合成后用 ffmpeg `atempo` 变速（音高不变）；默认原速。 |
| `format` | `wav` \| `mp3` | 默认 `wav`。 |
| `as_json` | bool | 默认 `false`：直接返回音频字节；`true`：返回 JSON（`audio_b64` + 元数据）。 |

返回：

- `as_json=false`：`Content-Type: audio/wav` 或 `audio/mpeg`，响应头带
  `X-Voice-Design-Seed`、`X-Voice-Design-Duration-S`、`X-Voice-Design-Sample-Rate`、`X-Voice-Design-Elapsed-S`、`X-Voice-Design-Language`、`X-Voice-Design-Text-B64`（朗读文本的 base64，方便保存为 VoxCPM 的参考文本）。
- `as_json=true`：`{"service","model","backend","format","sample_rate","channels","duration_s","seed","language","instruct","text","speed","elapsed_s","audio_b64"}`

```bash
# 中文参考音频（wav）
curl -sS -X POST http://127.0.0.1:8093/design \
  -H 'Content-Type: application/json' \
  -d '{"instruct":"一位三十岁左右的女性配音员，声音温和清亮，语速适中，适合科普旁白。","text":"光是沿着直线传播的。当它遇到不透明的物体时，会在后面留下影子。","language":"zh","seed":42}' \
  -o ref.wav

# 不写 text：用内置预览句试音（换 seed 抽不同候选）
curl -sS -X POST http://127.0.0.1:8093/design \
  -H 'Content-Type: application/json' \
  -d '{"instruct":"A warm, calm male narrator in his 30s, clear and steady pace.","language":"en","seed":7}' \
  -o preview.wav

# 要元数据 + mp3
curl -sS -X POST http://127.0.0.1:8093/design \
  -H 'Content-Type: application/json' \
  -d '{"instruct":"...","text":"...","format":"mp3","as_json":true}'
```

### POST /tts

字段同 `/design`，但 `text` 必填（明确的「文本 + 音色描述 → 语音」）。

### POST /v1/audio/speech（OpenAI 兼容）

```bash
curl -sS -X POST http://127.0.0.1:8093/v1/audio/speech \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen3-tts-voicedesign","input":"Hello world.","instructions":"A bright, cheerful young female voice.","language":"en","response_format":"wav"}' \
  -o out.wav
```

- `input` = 文本；`instructions` **必填**（= instruct 音色描述）；`voice` 被忽略（VoiceDesign 无预置音色）。
- `response_format` 支持 `wav` / `mp3`。
- 也接受 `seed` / `speed` / `language` 扩展字段。

### 错误码

| 状态码 | 含义 |
|---|---|
| `400` | 参数问题：语言不支持、`text`/`instruct` 为空或超长、`instructions` 缺失、不支持的 `response_format` |
| `401` | API Key 缺失或错误（仅在设置 `VOICE_DESIGN_API_KEY` 时） |
| `422` | 请求体 schema 校验失败（例如 `/tts` 缺 `text`） |
| `500` | crispasr 或 ffmpeg 失败（`detail` 含 stderr 尾部） |
| `503` | 服务未就绪：二进制或模型文件缺失 |
| `504` | 合成超时（默认 1800 秒，`VOICE_DESIGN_TIMEOUT` 可调） |

---

## 客户端脚本

`scripts/voice_design.py`（仅标准库，无需安装依赖）：

```bash
cd /workspace/agent-voice-design
python3 scripts/voice_design.py \
  -i "一位三十岁左右的女性配音员，声音温和清亮，语速适中，适合科普旁白。" \
  -t "光是沿着直线传播的。当它遇到不透明的物体时，会在后面留下影子。" \
  -l zh --seed 42 -o ref.wav
# stdout 输出 JSON 元数据（含 text / seed / duration_s / elapsed_s），音频写到 ref.wav

# 环境变量可覆盖 VOICE_DESIGN_URL / VOICE_DESIGN_API_KEY；也支持 --text-file
```

---

## 与 VoxCPM 服务配合（推荐用法）

职责划分：

- **8093 VoiceDesign**：设计音色，产出 3–10 秒干净参考音频 + 逐字原文。
- **8092 VoxCPM-0.5B**：用参考音频克隆音色，快速合成正式旁白（支持 `prompt_b64` 直接传参考，或存到 voices 目录）。

步骤：

1. **试音**：同一段 `instruct` 换几个 `seed`（如 1、2、3）各生成一条，挑最合适的。
2. **固化参考**：保存选中的 wav 及朗读文本（`X-Voice-Design-Text-B64` 解码，或 JSON 里的 `text`）。VoxCPM 对 3–10 秒的参考音频效果最好；内置中文预览句合成出来约 5–6 秒，正合适。
3. **VoxCPM 合成正式文稿**（`prompt_b64` + `prompt_text` 直接引用，无需改服务端配置）：

```bash
python3 - <<'PY'
import base64, json, os, urllib.request, pathlib
ref = pathlib.Path("ref.wav").read_bytes()
ref_text = pathlib.Path("ref.txt").read_text(encoding="utf-8").strip()
body = {
    "text": "今天我们来讲讲影子的秘密。光沿着直线传播，遇到不透明的物体，就会在身后投下一片黑暗。",
    "prompt_b64": base64.b64encode(ref).decode(),
    "prompt_text": ref_text,
    "speed": 1.0,
    "format": "wav",
}
req = urllib.request.Request(
    "http://192.168.1.58:8092/tts",
    data=json.dumps(body).encode(),
    headers={
        "Content-Type": "application/json",
        # VoxCPM 服务的 key（按需改）；默认见 ~/.config/voxcpm-tts/config.json
        "X-API-Key": os.environ.get("VOXCPM_API_KEY", "ohmytts"),
    },
    method="POST",
)
audio = urllib.request.urlopen(req, timeout=600).read()
pathlib.Path("narration.wav").write_bytes(audio)
PY
```

也可以把参考样本放到 VoxCPM 的 voices 目录（`<name>.wav` + `<name>.txt`）作为常驻音色。

---

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `VOICE_DESIGN_PORT` | `8093` | 宿主机映射端口 |
| `VOICE_DESIGN_API_KEY` | 空 | 非空则启用鉴权（`X-API-Key` 或 `Authorization: Bearer`） |
| `VOICE_DESIGN_MODELS_DIR` | `./models` | 宿主机模型目录，容器内只读挂到 `/models` |
| `VOICE_DESIGN_THREADS` | `16` | CrispASR 线程数 |
| `VOICE_DESIGN_TIMEOUT` | `1800` | 单次合成超时（秒） |
| `VOICE_DESIGN_MAX_TEXT_CHARS` | `300` | 单次文本上限（字符） |
| `VOICE_DESIGN_DEFAULT_LANG` | 空（auto） | 请求未传 `language` 时的默认语言 |
| `VOICE_DESIGN_DEFAULT_SEED` | `42` | 请求未传 `seed` 时的默认 seed |
| `CRISPASR_KV_QUANT` | 空（f16） | 可选 `q8_0` / `q4_0`，降低 KV cache 内存 |
| `VOICE_DESIGN_MODEL` | `/models/qwen3-tts-12hz-1.7b-voicedesign-q8_0.gguf` | 容器内模型路径（一般不用改） |
| `VOICE_DESIGN_CODEC` | `/models/qwen3-tts-tokenizer-12hz.gguf` | 容器内 codec 模型路径（一般不用改） |
| `CRISPASR_VERSION` | `v0.8.61` | 构建时下载的 CrispASR 版本 |

---

## 安全 / 合规

- 默认**不鉴权**，只建议监听本机或可信内网；暴露到网络前请设置 `VOICE_DESIGN_API_KEY`。
- 默认**保留** CrispASR 的 AI 生成标记：WAV 内嵌 C2PA provenance 元数据（`ffprobe` 可见 `encoder: CrispASR (AI-generated audio)`）和音频水印。本服务**不提供** `--no-watermark` / `--no-spoken-disclaimer` / `--no-c2pa` 开关（上游要求显式 `--accept-marking-responsibility`）。
- 转成 mp3 时容器级 C2PA 元数据可能丢失（ffmpeg 重编码），音频水印仍在；需要完整溯源信息请用 `wav`。
- 模型许可：Qwen3-TTS 为 Apache-2.0；CrispASR 为 MIT；GGUF 转换版来自 HuggingFace `cstr/qwen3-tts-1.7b-voicedesign-GGUF`、`cstr/qwen3-tts-tokenizer-12hz-GGUF`。

---

## 资料来源

- Qwen3-TTS：<https://github.com/QwenLM/Qwen3-TTS> · <https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign>
- GGUF：<https://huggingface.co/cstr/qwen3-tts-1.7b-voicedesign-GGUF> · <https://huggingface.co/cstr/qwen3-tts-tokenizer-12hz-GGUF>
- CrispASR：<https://github.com/CrispStrobe/CrispASR>（v0.8.61）
