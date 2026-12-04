# ASR（语音转写）供应商接入设计

- 状态：**阶段 2 已实施**（2026-12-04，代码与测试落地，待配置 key 启用）；阶段 1 本就零代码，见 §3
- 结论先行：分两阶段。阶段 1 接 SiliconFlow SenseVoiceSmall，**零代码、纯配置**即可让台词转写上线；阶段 2 接阿里云百炼 filetrans 获得**句级时间戳**，支撑时间轴字幕对齐。
- 阶段 2 实现落点：`app/services/asr.py`（`dashscope` 别名改走 filetrans 适配器 + 进程内短时音频令牌注册表）、`GET /asr-audio/{token}`（公开回调路由，复用 Range 文件响应）、`security.py` 公开白名单、新配置 `ASR_PUBLIC_BASE_URL`；测试 `tests/test_asr.py`（13 例，含毫秒→秒映射、失败降级、免 Basic 认证回调）。

## 1. 现状：代码侧已就绪，缺的只是供应商

| 已有能力 | 位置 |
|---|---|
| OpenAI 兼容转写客户端：multipart POST `{ASR_BASE_URL}/audio/transcriptions`，`response_format=verbose_json`，解析 `segments[].start/end/text` | `app/services/asr.py` |
| 响应无 segments 时回退整段字幕（0~全片）；请求失败静默返回 `[]`，不阻塞主流程 | `app/services/asr.py` |
| 配置项齐全：`ASR_PROVIDER / ASR_API_KEY / ASR_BASE_URL / ASR_MODEL`，key 缺省回落 `LLM_API_KEY` | `app/config.py:65-68` |
| 模型配置入口已回显 ASR 状态（provider/model/enabled） | `app/api/routes.py:128-131` |
| 转写结果进时间轴对齐（`_align_transcripts`）与 LLM 分析上下文 | `app/services/timeline.py`、`pipeline.py` |

一个需要修正的遗留问题：`asr.py` 的 provider 别名表里有 `dashscope`，但经查证（见下）DashScope **并不提供** `/audio/transcriptions` 端点——该别名目前名不副实。**已随阶段 2 实施修复**：`dashscope` 现在路由到 filetrans 适配器。

## 2. 候选供应商核实结论（2026-12-04，官方文档）

| 供应商 / 模型 | 端点形态 | 时间戳 | 服务器直连 | 结论 |
|---|---|---|---|---|
| **SiliconFlow `FunAudioLLM/SenseVoiceSmall`** | OpenAI 兼容 `POST /v1/audio/transcriptions`（multipart） | ❌ 整段文本（走现有整段回退） | ✅ 国内 | **阶段 1 首选，零代码** |
| **百炼 `qwen3-asr-flash-filetrans`** | DashScope 异步任务（提交 `file_url` → 轮询 → 下载结果 JSON） | ✅ 句级 + 可选字级（毫秒） | ✅ 国内 | **阶段 2 目标态**，需适配器 + 音频临时公网 URL |
| 百炼 `qwen3-asr-flash` | OpenAI 兼容但走 `/chat/completions` + `input_audio`（base64），**不是** transcriptions 端点 | ❌ 官方明示兼容模式不返回时间戳 | ✅ 国内 | 备选轻量路径（同步、短音频 ≤5 分钟、输入 ≤10MB） |
| OpenAI `whisper-1` / Groq `whisper-large-v3` | 标准 transcriptions + verbose_json | ✅ | ❌ 跨境，腾讯云直连不稳 | 不推荐（需给容器配代理，复杂度不值） |
| 本地 faster-whisper | 进程内 | ✅ | — | ❌ 4GB 服务器跑不动，镜像膨胀数 GB |

百炼音频 token 折算约 **25 token/秒**（计费与限速按官方页为准）；filetrans 结果 JSON 里 `transcripts[].sentences[]` 直接给出 `begin_time/end_time`（毫秒）+ `text`，与现有 segments 解析结构几乎一一对应。

## 3. 阶段 1：SiliconFlow（零代码验证闭环）

只改服务器 `~/video-reverse-studio/.env`，重建应用容器：

```ini
ASR_PROVIDER=openai-compatible
ASR_BASE_URL=https://api.siliconflow.cn/v1
ASR_MODEL=FunAudioLLM/SenseVoiceSmall
ASR_API_KEY=sk-xxx        # siliconflow 控制台申请
```

- 产物：整段台词文本 → 进 LLM 分析上下文 + 整段字幕（`asr.py` 现有回退路径）。
- 验证点：上传一个含人声的视频，时间轴面板 `asr_status=ok`、字幕文本正确；不配 key 时 `asr_status=skipped` 且功能不回归（现有测试已覆盖）。
- 已知取舍：SenseVoiceSmall 不产时间戳，无法逐镜对齐——这正是阶段 2 的动机。
- 音频体积：现有 wav（16kHz 单声道 ≈1.9MB/分钟）在 SiliconFlow 上限内；若后续换 5 分钟长音频 + base64 类接口，需先用 ffmpeg 压成低码率 mp3/m4a。

## 4. 阶段 2：百炼 filetrans（句级时间戳 → 时间轴对齐）

改动集中在 `app/services/asr.py` 新增一个适配器（估计 ≤100 行 + 单测）：

1. **音频临时公网 URL**：filetrans 只接受 `file_url`。服务器本身有公网入口（`IP:9004`），给音频产物加一个带随机 token 的公开下载路由（思路同现有 `/share/` 签名分享：`/audio/{id}?token=...`，转写完成即失效）。备选：上传 OSS（多一项依赖，暂不引入）。
2. **提交-轮询**：POST `…/api/v1/services/audio/asr/transcription`（`X-DashScope-Async: enable`）拿 `task_id` → 轮询 `GET …/api/v1/tasks/{task_id}` → 下载 `transcription_url`（24 小时有效）。
3. **映射**：`sentences[].begin_time/end_time`（毫秒→秒）+ `text` → 现有 `[{start,end,text}]` 结构，时间轴对齐逻辑零改动。
4. **别名修复**：`asr_provider=dashscope` 改路由到此适配器。
5. 配置：`ASR_PROVIDER=dashscope`、`ASR_MODEL=qwen3-asr-flash-filetrans`、`ASR_API_KEY`（百炼 key）、base_url 走 `{WorkspaceId}.cn-beijing.maas.aliyuncs.com/api/v1`（官方推荐新域名，亦兼容 `dashscope.aliyuncs.com`）。

轻量替代（若暂不做公网 URL）：`qwen3-asr-flash` 同步 chat 适配器（读本地音频 → base64 data URI → `/chat/completions`），同样 ≤50 行，但无时间戳，收益与阶段 1 同级，仅质量更好。

## 5. 边界与风险

- **失败非阻塞**：任何供应商异常都静默降级为无字幕（现状保持），`asr_status` 可观测。
- **费用**：SenseVoiceSmall 费率低；百炼按音频秒计费。可选增强：`cost.py` 目前只提示「ASR 未含在估算内」（`cost.py:148-149`），可按 25 token/秒 × 音频时长补一项估算。
- **隐私**：音频送第三方云，与现有「视频关键帧送 LLM」同级，不新增等级。

## 6. 参考

- 阿里云百炼 Qwen-ASR API 参考：<https://help.aliyun.com/zh/model-studio/qwen-asr-api-reference>
- SiliconFlow Create Audio Transcriptions：<https://siliconflow.readme.io/reference/createaudiotranscriptions>
