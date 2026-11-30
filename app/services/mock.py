"""Deterministic mock analysis used when model providers are disabled or unavailable."""

import hashlib
import time

from ..prompts import load_catalog
from ..schemas import ShotAnalysis
from .prompt_text import to_english


class MockScenarioError(RuntimeError):
    """Raised when a configured mock failure scenario is requested."""


def _pick(values: list, seed: int):
    """Select a deterministic list item from a seed."""
    return values[seed % len(values)]


def mock_analysis(
    index: int,
    start_s: float,
    end_s: float,
    transcript: str = "",
    *,
    scenario: str = "success",
    fail_shot: int = 0,
    catalog_path: str = "",
) -> ShotAnalysis:
    """Build a deterministic mock analysis from shot timing and transcript.

    ``MOCK_SCENARIO=fail`` fails every call. ``MOCK_SCENARIO=fail_shot`` fails
    when ``index`` reaches ``MOCK_FAIL_SHOT``. ``slow`` adds a short delay so
    cancellation and SSE behavior can be exercised without a real provider.
    """
    scenario = (scenario or "success").lower().strip()
    # fail：所有镜头都失败；fail_shot：处理到指定镜头序号时失败（用于验证部分失败的处理）
    if scenario == "fail" or (scenario == "fail_shot" and fail_shot and index >= fail_shot):
        raise MockScenarioError(f"Mock 已按配置模拟镜头 {index} 失败")
    if scenario == "slow":
        # 注入 50ms 延迟，用于验证取消与 SSE 流式行为
        time.sleep(0.05)

    catalog = load_catalog(catalog_path)
    transcript = (transcript or "").strip()
    # 用镜头序号+起止时间+台词哈希出种子：同一输入永远得到同一结果（可复现）
    seed_text = f"{index}:{start_s:.2f}:{end_s:.2f}:{transcript}"
    seed = int(hashlib.sha1(seed_text.encode("utf-8")).hexdigest()[:8], 16)
    # 用不同的质数因子派生各维度种子，让字段取值互相错开、避免同步变化
    shot_type = _pick(catalog["shot_types"], seed)
    move = _pick(catalog["camera_moves"], seed // 7)
    palette = _pick(catalog["palettes"], seed // 11)
    origin = _pick(catalog["origins"], seed // 13)
    # 置信度限定在 0.55~0.89 的可信区间
    confidence = round(0.55 + (seed % 35) / 100, 2)
    subject = _pick(catalog["subjects"], seed // 17)
    scene = _pick(catalog["scenes"], seed // 19)
    style = _pick(catalog["styles"], seed // 23)
    # 证据文本明确告知这是模拟结果，不冒充真实模型判断
    evidence = [
        "Mock 模式：未调用视觉模型",
        f"镜头时长 {max(0.0, end_s - start_s):.1f}s，运动强度由模拟规则生成",
    ]
    if transcript:
        evidence.append(f"已纳入台词特征：{transcript[:100]}")
    # 实拍镜头配自然光描述，其余来源配程序化描述，与 origin 保持一致
    lighting = "自然柔光" if origin == "filmed" else "程序化布光"
    # 组装纯英文提示词：中文词表术语先翻译再拼接，避免"远景 of 人物"式混排
    prompt = (
        f"{to_english(style)} {to_english(shot_type)} of {to_english(subject)} "
        f"in {to_english(scene)}, {to_english(move)}, "
        f"{to_english(lighting)}, shallow depth of field, 35mm lens, "
        f"color palette {', '.join(palette)}, 24fps"
    )
    if transcript:
        # 有台词时拼入前 120 字符作为对话语境
        prompt += f", dialogue context: {transcript[:120]}"
    return ShotAnalysis(
        shot_type=shot_type,
        camera_movement=move,
        subject=subject,
        scene=scene,
        visual_style=style,
        lighting=lighting,
        color_palette=palette,
        origin=origin,
        confidence=confidence,
        evidence=evidence,
        prompt=prompt,
        remake_notes=(
            "Mock 结果仅用于流程演示，配置视觉模型后重新分析可获得真实判断。"
        ),
    )