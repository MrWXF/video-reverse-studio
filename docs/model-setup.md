# 模型配置指引（从 Mock 切换到真实模型）

ReelReverse 默认以 **Mock 模式**运行：不调用任何外部模型，分析结果与提示词由确定性规则生成，仅用于验证流程。要获得真实分析能力，按下文配置环境变量后**重启服务**即可，无需改代码。

## 一、当前配置状态怎么看

- 页面顶部的状态胶囊（"Mock 演示模式" / "服务在线"）即为当前模式，点击可打开配置面板。
- 接口：`GET /api/settings/model` 返回三类提供方的配置状态（只含布尔与名称，不泄露密钥）和本指引的结构化版本。
- `GET /healthz` 亦含 `analysis_mode` 字段。

## 二、启用真实文本 / 视觉分析（核心）

编辑仓库根目录的 `.env`（参考 `.env.example`）：

```dotenv
# 任何 OpenAI 兼容网关均可：OpenAI / DeepSeek / 通义 / 私有网关
LLM_PROVIDER=openai
LLM_API_KEY=sk-你的密钥
LLM_BASE_URL=https://api.deepseek.com/v1   # 直连 OpenAI 官方时可留空
LLM_MODEL=gpt-4o-mini                       # 文本模型：提示词生成
VISION_MODEL=gpt-4o                          # 可选；视觉模型：上传视频的逐镜画面分析
```

要点：

1. `LLM_BASE_URL` 使用自定义网关时**必须带 `/v1`**。
2. `VISION_MODEL` 留空时视觉分析复用 `LLM_MODEL`（需模型本身支持图像输入）。
3. 改完 `.env` 后重启服务；前端详情页 / 提示词页横幅会从 "Mock 模式" 消失。
4. 已用 Mock 分析过的项目：详情页右上「更多 → 重新分析」即可用真实模型重跑，**无需删除重传**；提示词方案同理用「重新生成方案」。

## 三、可选：语音转写（台词分析）

```dotenv
ASR_PROVIDER=openai                          # none 表示关闭
ASR_API_KEY=sk-你的密钥
ASR_BASE_URL=https://api.openai.com/v1      # OpenAI 兼容的 /audio/transcriptions
ASR_MODEL=whisper-1
```

## 四、可选：成本估算单价

```dotenv
LLM_INPUT_PRICE_PER_MILLION=0.15    # 每百万输入 token 价格
LLM_OUTPUT_PRICE_PER_MILLION=0.6
COST_CURRENCY=USD
```

配置后上传前的估价卡与分析后的用量面板会显示金额；未配置时只显示 token 数。

## 五、视频生成平台（暂未开放）

当前 `VIDEO_PROVIDER=mock`：点击「生成视频」会由本地 ffmpeg 渲染占位视频，用于验证「提示词 → 任务 → 成片」的完整链路，**不代表真实模型效果**。Veo / 可灵 / Runway 等真实平台的适配器完成 API 验证后开放，届时仅需修改 `VIDEO_PROVIDER` / `VIDEO_API_KEY` 等变量，前端无需改动。

## 六、安全提醒

- 所有密钥只存在于服务端 `.env`，前端与接口响应永远不会回传密钥内容（只有 `api_key_set: true/false`）。
- `.env` 已被 gitignore，请勿提交到仓库。
- 对外部署时务必配置 `APP_PASSWORD` 并启用 HTTPS（默认 fail-closed）。
