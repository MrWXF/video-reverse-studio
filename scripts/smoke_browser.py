"""浏览器冒烟测试（Playwright）：P0 改动的端到端验证。

覆盖用户走查报告的关键路径（React 前端 /app）：
1. Mock 状态胶囊 → 模型配置面板（P0-a）；
2. 提示词工作台生成方案 → 动作/主体来自简报、无占位词、中文无混排（P0-b）；
3. 「生成视频」→ 任务进度 → 完成后内联可播放（P0-c）；
4. 上传分析 → 详情页镜头切分引导 CTA + 时间轴默认展开（P1）；
5. 全程 console/pageerror 必须为 0。

用法：.venv/Scripts/python.exe scripts/smoke_browser.py
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PORT = 8907
BASE_URL = f"http://127.0.0.1:{PORT}"

CHECKS: list[tuple[str, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, "PASS" if ok else "FAIL"))
    mark = "✓" if ok else "✗"
    print(f"  {mark} {name}" + (f" —— {detail}" if detail and not ok else ""))


def main() -> int:
    workspace = Path(tempfile.mkdtemp(prefix="vrs-smoke-"))
    env = {
        **os.environ,
        "DATA_DIR": str(workspace / "data"),
        "DATABASE_URL": f"sqlite:///{(workspace / 'smoke.db').as_posix()}",
        "ALLOW_INSECURE_NO_AUTH": "true",
        "LLM_PROVIDER": "mock",
        "LLM_API_KEY": "",
        "MOCK_SCENARIO": "success",
        # 冒烟环境收紧重试等待，失败更快暴露
        "RETRY_BASE_DELAY_S": "0.2",
        "RETRY_MAX_DELAY_S": "1",
    }
    server = subprocess.Popen(
        [
            str(Path(sys.executable)),
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(PORT),
            "--log-level",
            "warning",
        ],
        cwd=PROJECT_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    # 关键：Windows 下管道缓冲区约 4KB，若不持续排水，服务端日志写满管道后
    # 会阻塞事件循环，表现为浏览器侧所有请求挂起（曾在 8907/8908 复现）。
    # 用常驻线程逐行读取，既排水又保留尾部日志供失败时输出。
    server_log: deque[str] = deque(maxlen=400)

    def _drain(stream) -> None:
        for line in iter(stream.readline, ""):
            server_log.append(line.rstrip("\n"))

    threading.Thread(target=_drain, args=(server.stdout,), daemon=True).start()
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 960})
            errors: list[str] = []
            page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
            page.on("pageerror", lambda exc: errors.append(str(exc)))

            def dump_on_error(context: str) -> None:
                shot = workspace / f"fail-{context}.png"
                try:
                    page.screenshot(path=str(shot))
                    print(f"  [debug] 截图：{shot}")
                except Exception:
                    pass

            # 等服务就绪
            for _ in range(60):
                try:
                    page.goto(f"{BASE_URL}/app", wait_until="domcontentloaded", timeout=3000)
                    break
                except Exception:
                    time.sleep(0.5)
            page.wait_for_selector(".rr-rail", timeout=15000)
            print("[1] 模型配置入口（P0-a）")
            pill = page.locator(".rr-status-pill")
            # 冒烟环境显式允许无认证时，胶囊优先显示「本地开发模式」；两种都代表非真实模型
            pill_text = pill.inner_text()
            check(
                "状态胶囊显示当前模式（Mock/本地开发）",
                "Mock 演示模式" in pill_text or "本地开发模式" in pill_text,
                pill_text,
            )
            pill.click()
            page.wait_for_selector(".rr-model-dialog", timeout=5000)
            dialog_text = page.locator(".rr-model-dialog").inner_text()
            check("配置面板展示 Mock 提示", "Mock 演示模式" in dialog_text)
            check("配置面板给出 .env 指引", "LLM_PROVIDER" in dialog_text and ".env" in dialog_text)
            check(
                "配置面板说明改后可重新分析",
                "重新分析" in dialog_text,
            )
            page.keyboard.press("Escape")
            page.wait_for_selector(".rr-model-dialog", state="detached", timeout=5000)

            print("[2] 提示词质量（P0-b）")
            page.goto(f"{BASE_URL}/app/generate", wait_until="domcontentloaded")
            page.wait_for_selector("#brief-idea", timeout=10000)
            idea = (
                "为一家精品咖啡品牌拍摄 15 秒产品广告，突出咖啡豆研磨、"
                "手冲和成品的质感，画面克制高级，最后落在品牌标识上"
            )
            page.fill("#brief-idea", idea)
            page.click("button.rr-summary-generate")
            try:
                page.wait_for_selector(".rr-plan-card .rr-prompt-shot-item", timeout=30000)
            except Exception:
                dump_on_error("plan")
                print("  [debug] 方案区文本：", page.locator(".rr-results-zone").inner_text()[:600])
                raise
            # 等生成完成（状态徽章变为非运行态）
            for _ in range(40):
                if "正在生成" not in page.locator(".rr-plan-card").inner_text():
                    break
                page.wait_for_timeout(500)
            shot_text = page.locator(".rr-prompt-shot-item").first.inner_text()
            check("动作来自简报子句", "咖啡豆研磨" in shot_text or "手冲" in shot_text)
            check("无占位词", "purposeful action" not in shot_text and "the product or protagonist" not in shot_text)
            notice = page.locator(".execution-notice").first.inner_text() if page.locator(".execution-notice").count() else ""
            check("Mock 横幅带配置按钮", "配置模型" in notice)

            print("[3] 生成视频闭环（P0-c）")
            gen_btn = page.get_by_role("button", name="生成视频")
            check("生成视频按钮可用", gen_btn.is_enabled())
            provider_notice = page.locator(".execution-notice").all_inner_texts()
            check(
                "渠道说明可见（本地 Mock）",
                any("Mock 渠道" in text for text in provider_notice),
                str(provider_notice),
            )
            gen_btn.click()
            page.wait_for_selector(".rr-generation-job", timeout=15000)
            for _ in range(90):
                job = page.locator(".rr-generation-job").first
                if 'data-status="succeeded"' in (job.get_attribute("data-status") or ""):
                    break
                page.wait_for_timeout(1000)
            job_status = page.locator(".rr-generation-job").first.get_attribute("data-status")
            check("生成任务到达 succeeded", job_status == "succeeded", f"status={job_status}")
            check("结果提供内联视频预览", page.locator(".rr-generation-result video").count() >= 1)

            print("[4] 上传分析与镜头切分引导（P1）")
            page.goto(f"{BASE_URL}/app/reverse", wait_until="domcontentloaded")
            page.wait_for_selector("#upload-video-input", timeout=10000)
            with page.expect_file_chooser() as fc_info:
                page.click("#upload-video-input")
            fc_info.value.set_files(str(PROJECT_ROOT / "data" / "samples" / "demo.mp4"))
            page.fill("input[placeholder*='项目']", "冒烟测试项目") if page.locator(
                "input[placeholder*='项目']"
            ).count() else None
            submit = page.get_by_role("button", name="开始分析")
            if not submit.count():
                submit = page.locator("button").filter(has_text="分析")
            submit.first.click()
            # 跳转详情页并等待分析完成
            page.wait_for_selector(".rr-project-detail", timeout=20000)
            for _ in range(120):
                if page.locator(".rr-timeline-cta").count():
                    break
                page.wait_for_timeout(1000)
            check("切分检查引导 CTA 出现", page.locator(".rr-timeline-cta").count() == 1)
            check(
                "时间轴编辑区默认展开",
                page.locator(".rr-timeline-fold").first.get_attribute("open") is not None,
            )
            page.click(".rr-timeline-cta .rr-btn")
            page.wait_for_timeout(600)
            check(
                "CTA 跳转时间轴",
                page.evaluate("() => { const el = document.getElementById('timeline'); const r = el.getBoundingClientRect(); return r.top >= 0 && r.top < window.innerHeight * 0.6; }"),
            )
            # 完成后详情页镜头提示词应为纯英文（mock 分析）
            prompt_text = page.locator(".rr-prompt-block p").first.inner_text() if page.locator(
                ".rr-prompt-block p"
            ).count() else ""
            check(
                "逆向分析 Prompt 无中文混排",
                bool(prompt_text) and not any("一" <= ch <= "鿿" for ch in prompt_text),
                prompt_text[:80],
            )

            check("全程 0 console/pageerror", not errors, "; ".join(errors[:3]))
            browser.close()
    except Exception as exc:  # noqa: BLE001 —— 冒烟脚本需要把异常转成失败报告
        check(f"脚本执行中断：{type(exc).__name__}", False, str(exc)[:300])
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
        # 有失败项时附上服务端日志尾部，方便定位
        if any(status == "FAIL" for _, status in CHECKS):
            time.sleep(0.3)  # 留出最后一波日志落盘
            tail = "\n".join(list(server_log)[-40:])
            if tail:
                print("---- 服务端日志尾部 ----")
                print(tail)

    failed = [name for name, status in CHECKS if status == "FAIL"]
    print(f"\n冒烟结果：{len(CHECKS) - len(failed)}/{len(CHECKS)} 通过")
    if failed:
        print("失败项：")
        for name in failed:
            print(f"  - {name}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
