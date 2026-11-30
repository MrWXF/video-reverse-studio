# AI 变更总结（2026-11-29）

针对 `docs/user_requirements.md` 用户走查报告的 P0×3 + P1×1 自主修复。
基线 141 个 pytest 用例 → 本次新增 26 个，**167 全部通过**；Playwright 冒烟 **16/16 通过（连跑两轮稳定）**，全程 0 console/pageerror。

---

## P0-a 模型/API Key 配置入口 + 重新分析

**问题**：Mock 状态胶囊只读不可点，用户不知道怎么接入真实模型，改完配置还得删项目重传才能重新分析。

| 文件 | 改动 |
| --- | --- |
| `app/api/routes.py` | 新增 `GET /api/settings/model`：返回当前模式（mock/live）、LLM/ASR/视频生成各能力开关（布尔值，**绝不回传密钥明文**）、计费单价、`.env` 逐步接入指引（变量名+示例+说明） |
| `web/src/components/ModelSettingsDialog.tsx` | 新增配置弹窗：状态总览表（文本/视觉模型、语音转写、视频生成、费用）、按目标分组的 `.env` 变量指引、指向 `docs/model-setup.md` |
| `web/src/components/AppLayout.tsx` | 顶栏状态胶囊变为可点击按钮，打开弹窗 |
| `web/src/features/reverse/ProjectDetail.tsx` | Mock 横幅加「配置模型」入口；「更多」菜单为已完成项目新增**重新分析**（复用既有 reanalyze 接口，无需删掉重传） |
| `web/src/api/types.ts` / `endpoints.ts` / `store/uiStore.ts` | 配套类型、请求函数、弹窗开合状态 |
| `docs/model-setup.md` | 新增中文接入手册：在哪看状态、如何启用真实 LLM/视觉/ASR、安全提醒（密钥只进 `.env`，改完重启服务） |

## P0-b 提示词质量：语言纯净、去占位词、四模型差异化

**问题**：输出出现「广告质感 远景 of 人物 in 自然户外」中英混排；`the product or protagonist` / `a clear, purposeful action` 占位词；四种目标模型只是换个结尾。

| 文件 | 改动 |
| --- | --- |
| `app/services/prompt_text.py`（新增，核心） | ① `TERM_EN` 词典：catalog 全量中文术语→英文；② `idea_clauses` 简报子句切分；③ `derive_subject_text`/`derive_action_texts` 从简报推导主体与逐镜头动作（主体子句剥离「为 X 拍摄」包装；动作不足时按「开场引出/细节展开/情绪推进/收尾定格」补阶段前缀，且主体子句不重复用作动作）；④ `compose_shot_prompt` 按目标模型选句法模板；⑤ `is_cjk_text` 中英判定，语言不符时产出警告 |
| 模板差异化 | veo=流畅自然语句（"the camera performs a slow push-in"）；kling=字段式（中文「主体：…画面：…镜头：…」/英文 "Subject: … Scene: …"）；runway=指令式（"slow push-in: …" / 「镜头指令：…」）；pika=精简关键词串；generic=完整结构化 |
| `app/services/mock.py` | Mock 逆向分析的 shot prompt 改为经 `to_english` 的**纯英文**输出（修复中英混排的直接来源） |
| `app/services/prompt_generation.py` | LLM 路径与 Mock 路径共用上述组装函数；主体/动作兜底来自简报推导而非占位词；中文简报+英文语言时自动附加「无法翻译」警告 |
| `app/prompts/video_prompt_generation.md` | 提示词重写为 10 条硬规则：语言字段一致、禁占位词、按模型句法产出 |

## P0-c 「生成视频」闭环

**问题**：点完生成视频没有任何反馈，用户不知道任务死活。

| 文件 | 改动 |
| --- | --- |
| `web/src/features/generate/GeneratePage.tsx` | ① `generationStepLabel()` 把 `shot-2-3-of-4` 译成「正在生成第 2/4 个镜头（镜头 3）」；② ProviderNotice 明确降级说明（Mock 渠道=ffmpeg 渲染本地占位视频，不代表真实模型效果；渠道不可用时给出原因）；③ 任务卡片支持**取消**；④ 完成的结果直接内联 `<video controls>` 可播；⑤ 提交成功后自动滚动到任务历史区；⑥ 未就绪时生成按钮禁用并说明原因 |
| 配套 | `cancelGenerationJob` 接口、`.rr-generation-job-actions`/`.rr-generation-result video` 等样式 |

## P1 镜头切分编辑前置（性价比最高项）

**问题**：时间轴编辑折叠在 `<details>` 里，用户走查时完全没发现。

| 文件 | 改动 |
| --- | --- |
| `web/src/features/reverse/ProjectDetail.tsx` | 分析完成后：① 时间轴 `<details>` **自动展开一次**（仅首次，不干扰手动收起）；② 新增 `.rr-timeline-cta` 引导卡「建议花 30 秒检查一遍镜头切分」+「去检查切分」按钮，点击平滑滚动并高亮时间轴；③ `styles/studio-simple.css` 配套虚线强调边样式 |

---

## 测试

| 套件 | 结果 |
| --- | --- |
| `tests/test_prompt_text.py`（新增 22 个） | 子句切分/主体动作推导/中英纯净度/禁占位词/四模型句法差异（含中文模板）全通过 |
| `tests/test_settings_routes.py`（新增 4 个） | Mock 模式报告、接入指引变量齐全、live 配置正确反映、密钥明文绝不泄露 |
| 全量 pytest | **167 passed**（基线 141，零回归） |
| `scripts/smoke_browser.py`（新增） | **16/16 通过 ×2 轮**：隔离环境（临时 SQLite+Mock）起真实 uvicorn + Chromium 走完 模型配置→生成方案→生成视频→上传分析→时间轴引导 全链路，并断言 0 console 错误 |

### 冒烟脚本踩坑记录（对后续维护有用）

Windows 下 `subprocess.PIPE` 缓冲约 4KB：若不持续排水，服务端日志写满管道后会**阻塞事件循环**，浏览器侧表现为所有请求挂起（曾两次复现「提交后无响应」）。已用常驻线程逐行排水并保留尾部日志供失败输出，脚本内有注释说明。

## 前端构建

`web/src` 全部改动已经 `npm run build`（tsc --noEmit + vite build）编译进 `app/static/react/`（新 hash：`index-B7xOf90e.js` / `index-v3FPeC2a.css`），后端直接伺服，无需额外步骤。
