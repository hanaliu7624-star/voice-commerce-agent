# Voice Commerce Agent

开源电商语音客服 Agent。中文、云 API、本地 SQLite 模拟业务。文字核（意图路由 / RAG / Tools）与网页对话框、LiveKit console 共用同一套 `CommerceAgent`。

## 原则

- RAG 负责规则，Tool 负责事实
- 模型不得编造 Tool 未返回的业务数据
- 用户只能查询自己的订单
- 每次回答写入 `traces/` JSON，可追溯 intent → 检索/工具 → 答案
- 语音壳只做 ASR/TTS，不改写业务答案

## ASR / TTS 是什么（白话）

这两件事只负责**声音和文字互转**，不负责查订单：

| 名词 | 人话 |
|---|---|
| **ASR / STT** | 把麦克风录音听写成文字（本项目用云端 `whisper-1`） |
| **TTS** | 把客服文字念成可播放的声音（本项目云端 `tts-1`，无可用渠道时自动改用免费的 `edge-tts`） |

网页路径：浏览器录音 → 上传到本机 FastAPI → Whisper 听写 → `CommerceAgent.ask` → TTS → 浏览器播放。  
麦克风需要 **localhost** 或 **HTTPS**（浏览器安全策略）；局域网 HTTP 可能不给麦，可改用文字。

## 准备

```bash
cd /path/to/voice-commerce-agent
python -m venv .venv
source .venv/bin/activate   # Windows: .\.venv\Scripts\activate
pip install -e ".[dev,web]"
# 若要用 LiveKit 本机 console，再装: pip install -e ".[voice]"
cp .env.example .env        # Windows: copy .env.example .env
```

在 `.env` 填入云 API Key。文字用 `LLM_MODEL` / `EMBEDDING_MODEL`；语音复用 `LLM_BASE_URL` / `LLM_API_KEY`，并配置 `STT_MODEL=whisper-1` / `TTS_MODEL=tts-1`。

## 网页对话框（推荐体验）

```bash
python scripts/generate_data.py --seed 42
python -m voice_commerce.cli --rebuild-index
python -m voice_commerce.web
```

浏览器打开 [http://127.0.0.1:7860](http://127.0.0.1:7860)：

- 打字发送，或**按住「按住说话」**录音、松开发送
- 回复会自动语音播报（可勾选「静音播报」）
- 气泡下方显示 `intent` / `trace`，可对照 `traces/` 目录

同一 WiFi 下同事可访问 `http://你的电脑局域网IP:7860`（本机防火墙需放行 7860）。  
**这是 Demo，不要无防护裸奔公网。** 若要临时给外网朋友试：本机先启动网页，再用 [ngrok](https://ngrok.com/) 等工具把 7860 映射成 HTTPS 链接（麦克风在 HTTPS 下可用）。

## 异常处理与兜底

语音链路的失败点比文字多，所以每个环节都定义了「失败之后怎么办」，而不是让页面一直转圈。

播报不走回答接口：文字先返回，前端再单独请求 `POST /api/tts` 取音频（10s 超时），
所以网关 TTS 再慢也不会拖住回答；取不到就立刻换浏览器本地语音。服务启动时会探测一次
TTS 是否可用，不可用则直接进入冷却期（`TTS_RETRY_COOLDOWN_S`），避免第一轮对话白等。

播报按 `TTS_PROVIDER_ORDER` 分层降级，**默认 `cloud,edge`**：

| 层 | 方案 | 说明 |
|---|---|---|
| 1 | 云端 `tts-1` → `TTS_FALLBACK_MODELS` | 需要网关有可用 TTS 渠道；整条链共享 `TTS_CLOUD_BUDGET_S`（默认 8s）总预算，不会每个模型各卡一次超时 |
| 2 | `edge-tts`（微软 Edge 在线语音） | 免费、无需 Key，音色 `TTS_EDGE_VOICE`（默认 `zh-CN-XiaoxiaoNeural`），中文自然度高于浏览器内置语音 |
| 3 | 浏览器 `speechSynthesis` | 前两层都拿不到音频时由前端兜底，保证「文字之外至少有声音」 |

云端全挂后进入冷却期，期间请求直接走第 2 层，因此网关没有 TTS 渠道时首播也在 2 秒左右，
而不是等二十多秒再失败。实测：首播 2.0s / 30.5KB，二次 1.2s / 14.4KB。

| 异常 | 触发条件 | 处理方式 |
|---|---|---|
| **采集中断** | 麦克风轨道 `ended` / `mute`（设备被拔、权限被收回）、`MediaRecorder.onerror` | 废弃本次录音，提示「录音被中断，请重试」，不提交半截音频 |
| **全程静音** | `AudioContext` 实时 dBFS 低于阈值 `-50`，或有效语音短于 600ms | 不上传、不浪费一次 ASR 调用，直接提示「没听到说话声，请靠近麦克风」 |
| **说完自动结束** | 检测到语音后又静音超过 2.5s | 自动停止并发送，用户不必一直按着 |
| **录音超时** | 单次录音超过 30s | 到点自动结束并发送，避免几分钟音频上传失败 |
| **授权/设备异常** | `getUserMedia` 抛 `NotAllowedError` / 设备被占用 | 分别给「去开权限」和「设备被占用」两种提示，并保留文字入口 |
| **识别失败** | ASR 返回 5xx 或网络错误 | 自动重试 1 次（退避 800ms），仍失败给「重试 / 改用文字」按钮 |
| **识别超时** | 超过 `STT_TIMEOUT_S`（默认 30s） | 返回 504，前端提示可重试，不阻塞会话 |
| **没听清** | ASR 返回空串（静音/噪声） | 返回 400「没听清，请再说一遍」，**不会**把空结果当问题送进意图路由 |
| **音频过大** | 超过 `MAX_AUDIO_BYTES`（默认 10MB） | 返回 413，前端提示控制时长 |
| **请求超时** | 前端 `AbortController`（会话 15s / 对话 75s / 语音 90s） | 中断请求并提示超时，可直接重试 |
| **会话过期** | 服务重启后 `session_id` 失效（404） | 自动重建会话并重放本次问题，用户无感 |
| **播报被打断** | 新提问、开始打字、按住说话、点「停止播报」 | 立即停止当前播报（barge-in），不叠加两条语音 |
| **TTS 不可用** | 云端与 `edge-tts` 都拿不到音频（`/api/tts` 返回 503）、或浏览器拦截自动播放 | 前端降级**浏览器本地语音**播报，文字始终保留；服务端进入冷却期，后续请求 0 延迟直接返回 503 |
| **文字兜底** | 任意语音环节失败 | 输入框全程可用，错误气泡带「改用文字」按钮，一键回落到打字 |

所有降级都在前端可见（状态栏文案 + 气泡按钮），不做静默失败。

## 文字 CLI

```bash
python -m voice_commerce.cli --customer CUS10001
python -m voice_commerce.cli --query "我的最新订单在哪里？"
```

评测：`python eval/run_eval.py`  
单元测试：`pytest -q`

## 语音（LiveKit console，可选）

```bash
pip install -e ".[voice]"
python -m voice_commerce.voice_agent --smoke --query "我的最新订单在哪里？"
python -m voice_commerce.voice_agent console
python -m voice_commerce.voice_agent console --text
```

## 演示账号

用户 `CUS10001` 张三，固定订单：

| 订单 | 场景 |
|---|---|
| ORD10001 | 已发货，物流 DELAYED |
| ORD10002 | 最新单，支付 FAILED |
| ORD10003 | 已签收，退款 PROCESSING |
| ORD10004 | 已取消（问送达时间必须拒绝给 ETA） |
| ORD10005 | 历史已完成订单 |

CLI 里输入 `/trace` 查看上一轮追溯，`/quit` 退出。
