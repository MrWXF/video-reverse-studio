# 生产部署日志

## 2026-12-04 发布：commit 809e73d（release/2026-12 首发）

| 项目 | 内容 |
|------|------|
| 部署 commit | `809e73d`（ASR 阶段2落地：百炼 filetrans 句级时间戳转写 + 音频回调路由；另有 APT_MIRROR 构建参数、发布卫生清理） |
| 发布分支 | `release/2026-12`（自 809e73d 切出） |
| 部署方式 | DEPLOY.md §2 日常更新（tar → scp → build → 删容器 → up -d） |
| 镜像 | `video-reverse-studio:latest` = `56ebd9a58614` |
| 结果 | ✅ 成功 |

### 本次亮点

1. **APT_MIRROR 构建参数首次生效**：apt 层 `Fetched 135 MB in 12s (11.3 MB/s)`——与 11-30 同样的 135MB 依赖从 28 分钟仍未完成（30-60KB/s）变为 12 秒，服务器手改 sed 的临时方案彻底退役。
2. **ASR filetrans 代码上线（未启用）**：服务器 `.env` 未配 `ASR_*`，`ASR_PROVIDER` 仍为 none；待申请百炼 key 后设置 `ASR_PROVIDER=dashscope` + `ASR_API_KEY` + `ASR_PUBLIC_BASE_URL=http://49.234.13.105:9004` 并重建容器即可启用。
3. 发布卫生清理生效：包体积 7.0MB → 616K（移除 debug.log/docker/ 等遗留）。

### 过程记录

- 前端无改动（`git diff efa6693..HEAD -- web/ app/static/` 为空）→ 跳过 npm build，产物仍为 `index-B7xOf90e.js`。
- tar 排除清单按 DEPLOY.md（另排除 `.claude/.agents/.pytest_cache/.ruff_cache`）；泄漏扫描干净；md5 本地/服务器一致（`6cd0e215…`）。
- GitHub 推送中途双向中断（直连 reset、Clash 节点无响应），稍后恢复，`main` 与 `release/2026-12` 最终均推送成功。
- 重建前无 `<hash>_` 残留容器；db 容器 Up 5 days 未动；`docker image prune` 回收 232.6MB。

### 验证结果

- 服务器 healthz：`status:ok`、`database:ok`（PG）、`llm_enabled:true + live`、`auth_enabled:true`；`docker ps`：app `Up (healthy)`、db `Up 5 days (healthy)`。
- 本机 9004：healthz ok；**新路由 `GET /asr-audio/bogus` 返回 404（非 401）**——路由与公开白名单已在生产生效；`/app` SPA（带 Basic 认证）200。

## 2026-11-30 → 2026-12-01 发布：commit efa6693

| 项目 | 内容 |
|------|------|
| 部署 commit | `efa6693`（P0/P1 用户视角需求落地：模型配置入口、提示词质量、生成闭环、时间轴前置） |
| 部署方式 | DEPLOY.md §2 日常更新发布流程（本地 tar 打包 → scp → 服务器 build → 删容器 → up -d） |
| PostgreSQL 迁移（§2.5） | **未重复执行**——2026-11-29 已完成：服务器 `.env` 已含 `VRS_PG_PASSWORD` 与 `DATABASE_URL`，`video-reverse-studio-db` 容器 healthy 运行 35 小时，数据已在 PG |
| 镜像 | `video-reverse-studio:latest` = `aa9e03d29b7a` |
| 结果 | ✅ 成功 |

### 打包与传输

- 前端产物确认随 commit 提交（`app/static/react/` 构建于 2026-11-29 19:53，`web/src` 无更新文件）→ 跳过本地 npm build。
- tar 排除清单按 DEPLOY.md，另额外排除本地未跟踪的 `run_claude_deploy.bat/.ps1`、`claude_task.log`。
- 包 7.0MB，`vrs.tar.gz` md5 本地/服务器一致：`70b28511e9f5db2260b354b7ff9ef5bd`。
- 服务器 `docker-compose.yml` 覆盖前 diff 仅多一行注释（PG18 挂载说明），无配置漂移。
- 解压后清理上一版前端资产（`index-PGaP4eEK.js` 等），容器内产物指纹确认：`index-B7xOf90e.js`。

### 构建过程与遇到的问题

1. **apt 层下载极慢（本次主要问题）**：`deb.debian.org` 从腾讯云访问仅 ~30-60KB/s，135MB 的 ffmpeg 依赖下载 28 分钟仍未过半（Get:88/215）。处理：终止该次构建，在**服务器构建用 Dockerfile** 的 apt 层前临时加入 `sed -i 's/deb.debian.org/mirrors.cloud.tencent.com/g' /etc/apt/sources.list.d/debian.sources` 切换腾讯云内网镜像（同一官方源的镜像，包内容一致），构建约 5 分钟完成。该改动仅在服务器工作副本，仓库 Dockerfile 未动；下次发布 tar 解压会覆盖回原版，届时若仍慢可重复同样操作（或考虑给仓库 Dockerfile 加镜像 ARG）。
2. 杀掉 docker-compose build 后残留孤儿 `docker build` 客户端进程（pid 3256439），已 kill 确认清理，避免与重建并发竞争。
3. 第一次重启构建因 ssh 会话默认在家目录找不到 docker-compose.yml 而立即失败，cd 到 `~/video-reverse-studio` 后重启正常。
4. 本机→服务器 SSH 长会话易被 reset、后台任务有 10 分钟硬上限：改用「远程侧限时等待循环 + 短轮询」完成监视。

### 容器重建（compose v1 坑位规范执行）

- 重建前检查：无 `<hash>_` 残留容器。
- `docker rm -f video-reverse-studio` → `docker-compose up -d` 全新创建（db 显示 `up-to-date`，未动）。
- `docker image prune -f` 回收 232.8MB 悬空层。
- 宿主机 enstud 全栈（nginx/mysql/redis/nacos/微服务）全程 Up，未受影响；Docker 守护进程未升级/重启。

### 验证结果

**服务器 healthz**（`curl 127.0.0.1:8900/healthz`，应用启动约 5 秒即 healthy）：

```json
{"status":"ok","llm_provider":"openai","llm_enabled":true,"analysis_mode":"live","auth_enabled":false,"insecure_no_auth":true,"database":"ok","ffmpeg":true,"ffprobe":true,"api_version":"v1","max_upload_mb":500,"active_jobs":0,"active_jobs_by_kind":{},"queue":{}}
```

- `database: ok`（PostgreSQL）、`llm_enabled: true` + `analysis_mode: live`（生产网关配置未被本地 mock 覆盖，.env 排除生效）。
- `docker ps`：`video-reverse-studio Up (healthy)`、`video-reverse-studio-db Up 35 hours (healthy)`。
- 本机访问 `http://49.234.13.105:9004`：healthz 同样返回 ok；`/app`（SPA 路由）返回新产物 `index-B7xOf90e.js` / `index-v3FPeC2a.css`；新 JS 资产 HTTP 200（261772 字节，与本地一致）。
- 本次新增端点 `GET /api/settings/model` → HTTP 200（P0-a 模型配置入口已生效）。

### 回滚方式

镜像回滚无旧 tag，可按 DEPLOY.md §2.5 回退说明或回退 `.env` 中 `DATABASE_URL`/`VRS_PG_PASSWORD` 重启回 SQLite；代码级回滚需回退 tar 重新走 §2 流程。
