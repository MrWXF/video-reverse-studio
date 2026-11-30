"""Prompt-plan generation, normalization, persistence, and single-shot regeneration."""

import hashlib
import json
import logging
import time
import uuid
from datetime import datetime, timezone

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.output_parsers import JsonOutputParser
from sqlalchemy.orm import Session

from ..config import Settings, get_settings
from ..db import SessionLocal
from ..models import PromptProject
from ..observability import request_id_ctx
from ..prompts import load_catalog, load_prompt
from ..schemas import PromptBrief, PromptPlan, PromptShot, ReferenceContext
from . import capacity
from .llm import LLMGateway
from .mock import MockScenarioError
from .model_profiles import get_model_profile, validate_prompt_plan
from .prompt_text import (
    compose_shot_prompt,
    derive_action_texts,
    derive_subject_text,
    is_cjk_text,
)
from .prompt_versions import create_prompt_version
from .redaction import redact_exception
from .reference import compact_reference
from .retry import RetryableServiceError, is_retryable_exception, retry_call

logger = logging.getLogger(__name__)

_LOCKABLE_FIELDS = {
    "shot_type",
    "camera_movement",
    "subject",
    "action",
    "scene",
    "lighting",
    "color_palette",
    "prompt",
    "negative_prompt",
    "transition",
    "remake_notes",
}


def _update_project(
    db: Session,
    project: PromptProject,
    *,
    status: str | None = None,
    step: str | None = None,
    progress: float | None = None,
    error: str | None = None,
) -> None:
    """Update worker-visible project fields, clamp progress, and commit immediately."""
    # 仅覆盖调用方显式传入的字段，未传的保持原值
    if status is not None:
        project.status = status
    if step is not None:
        project.step = step
    if progress is not None:
        project.progress = max(0.0, min(1.0, progress))
    if error is not None:
        project.error = error
    project.updated_at = datetime.now(timezone.utc)
    db.commit()


def run_prompt_generation(
    project_id: str,
    request_id: str | None = None,
    *,
    reserved: bool = False,
) -> None:
    """Generate and persist a prompt plan with bounded concurrency and retries."""
    settings = get_settings()
    trace_id = request_id or f"prompt-{project_id}"
    # 把 trace_id 写入日志上下文，后续日志自动带上该标识
    token = request_id_ctx.set(trace_id)
    # 外层已预留并发槽位则直接复用，否则需自行抢占
    slot_held = reserved or capacity.is_reserved("prompt")
    if not slot_held:
        slot_held = capacity.acquire_job(settings.max_active_jobs, kind="prompt")
        if not slot_held:
            # 抢不到槽位：开独立会话把项目标记为失败并提示系统繁忙
            with SessionLocal() as db:
                project = db.get(PromptProject, project_id)
                if project is not None:
                    project.status = "failed"
                    project.step = "failed"
                    project.error = "系统繁忙，当前同时生成任务已达上限，请稍后重试"
                    project.updated_at = datetime.now(timezone.utc)
                    db.commit()
            request_id_ctx.reset(token)
            return
    try:
        with SessionLocal() as db:
            project = db.get(PromptProject, project_id)
            if project is None:
                logger.error("prompt project missing: %s", project_id)
                return
            # 重读最新状态，识别任务启动前用户已发起的取消
            db.refresh(project)
            if project.status == "cancelled":
                return
            # 从项目 JSON 快照还原简报与参考项目上下文（参考可能为空）
            brief = PromptBrief.model_validate(project.brief_json or {})
            reference = (
                ReferenceContext.model_validate(project.reference_snapshot_json)
                if project.reference_snapshot_json
                else None
            )
            _update_project(db, project, status="running", step="planning", progress=0.15)
            gateway = LLMGateway(settings)

            # 单次尝试：先生成候选方案，再规范化清洗；供重试框架反复调用
            def generate_attempt() -> tuple[PromptPlan, list[str]]:
                """Generate and normalize one candidate plan for a retry attempt."""
                candidate, attempt_notes = generate_prompt_plan(
                    brief, gateway, reference
                )
                # 生成阶段占主要耗时，进入校验时进度直接推进到 0.85
                _update_project(db, project, step="validating", progress=0.85)
                candidate = normalize_prompt_plan(
                    candidate,
                    brief,
                    reference=reference,
                    catalog_path=settings.prompt_catalog_file,
                )
                return candidate, attempt_notes

            # 重试回调：回滚清除会话脏状态，把脱敏后的失败原因落库供 UI 展示
            def on_retry(attempt: int, exc: BaseException, delay: float) -> None:
                """Persist retry state so the UI can show transient failures."""
                db.rollback()
                logger.warning(
                    "retrying prompt generation project=%s attempt=%s delay=%.2fs",
                    project_id,
                    attempt,
                    delay,
                )
                project.step = "retrying"
                project.progress = 0.1
                project.error = redact_exception(exc, settings, limit=500)
                project.updated_at = datetime.now(timezone.utc)
                db.commit()

            try:
                plan, notes = retry_call(
                    generate_attempt,
                    attempts=settings.retry_max_attempts,
                    base_delay=settings.retry_base_delay_s,
                    max_delay=settings.retry_max_delay_s,
                    on_retry=on_retry,
                )
                # 把本次尝试的说明（Mock / 降级）并入方案警告
                plan.warnings.extend(notes)

                # 最终落库前再确认一次没有被取消
                db.refresh(project)
                if project.status == "cancelled":
                    return

                project.title = plan.title or project.title
                project.plan_json = plan.model_dump(mode="json")
                # 汇总 LLM 用量与执行元数据，附 trace_id 便于排查
                project.metrics = {
                    **gateway.stats(),
                    **gateway.execution_metadata(),
                    "request_id": trace_id,
                }
                # 为本次生成结果创建版本快照
                create_prompt_version(db, project, "generate")
                _update_project(
                    db,
                    project,
                    status="done",
                    step="done",
                    progress=1.0,
                    error="",
                )
            except Exception as exc:
                logger.exception("prompt generation failed for project %s", project_id)
                db.rollback()
                # 失败路径：回滚后把脱敏错误写入项目状态并提交
                project.status = "failed"
                project.step = "failed"
                project.error = redact_exception(exc, settings)
                project.updated_at = datetime.now(timezone.utc)
                db.commit()
    finally:
        # 只释放自己抢占的槽位（外部预留的不动），并恢复日志上下文
        if slot_held and not capacity.is_owned("prompt"):
            capacity.release_job("prompt")
        request_id_ctx.reset(token)


def generate_prompt_plan(
    brief: PromptBrief,
    gateway: LLMGateway,
    reference: ReferenceContext | None = None,
) -> tuple[PromptPlan, list[str]]:
    """Generate one candidate plan, falling back from structured output to JSON.

    Disabled or unconfigured models return a deterministic mock plan. Retryable
    provider failures are wrapped so the caller can apply bounded retries.
    """
    # LLM 总开关关闭：返回确定性 Mock 方案，不调用任何模型
    if not gateway.enabled:
        return mock_prompt_plan(
            brief,
            reference,
            scenario=gateway.settings.mock_scenario,
            catalog_path=gateway.settings.prompt_catalog_file,
        ), ["Mock 模式：未调用文本模型"]

    llm = gateway.chat_model()
    # 未配置文本模型：同样降级为 Mock 方案
    if llm is None:
        return mock_prompt_plan(
            brief,
            reference,
            scenario=gateway.settings.mock_scenario,
            catalog_path=gateway.settings.prompt_catalog_file,
        ), ["未配置文本模型，已使用 Mock 方案"]

    # 组装消息：系统提示词 + 简报/参考序列化文本
    messages = [
        SystemMessage(content=load_prompt("video_prompt_generation")),
        HumanMessage(content=_brief_text(brief, reference)),
    ]

    # 首选结构化输出（schema 约束），include_raw 便于统计 token 用量
    try:
        structured = llm.with_structured_output(PromptPlan, include_raw=True)
        result = structured.invoke(messages)
        raw = result.get("raw") if isinstance(result, dict) else None
        parsed = result.get("parsed") if isinstance(result, dict) else None
        if raw is not None:
            gateway.record_usage(raw)
        if parsed is not None:
            return parsed, ["结构化模型输出"]
        # parsed 为空说明 schema 解析失败，抛错触发降级
        raise ValueError("结构化输出解析失败")
    except Exception as exc:
        logger.warning("structured prompt plan failed: %s", exc)
        gateway.record_degradation("结构化提示词输出失败，改用 JSON 解析")

    # 降级路径：退回通用 JSON 解析器再试一次
    try:
        chain = llm | JsonOutputParser()
        data = chain.invoke(messages)
        return PromptPlan.model_validate(data), ["结构化输出失败，已使用 JSON 解析降级"]
    except Exception as exc:
        logger.error("prompt plan generation failed: %s", exc)
        # 可重试的 provider 异常包装后上抛，交由外层做有界重试；其余直接失败
        if is_retryable_exception(exc):
            raise RetryableServiceError(
                redact_exception(exc, gateway.settings, limit=500)
            ) from exc
        raise RuntimeError(f"提示词生成失败：{str(exc)[:500]}") from exc


def _brief_text(brief: PromptBrief, reference: ReferenceContext | None = None) -> str:
    """Serialize the brief and reference-inheritance rules into model instructions."""
    # 简报整体序列化为 JSON，作为用户消息主体
    payload = json.dumps(brief.model_dump(mode="json"), ensure_ascii=False, indent=2)
    text = (
        "请根据以下创意简报生成视频提示词方案。"
        "严格按 schema 输出，不要输出 Markdown 代码块。\n\n"
        f"{payload}"
    )
    # 附带参考项目上下文，并说明三种继承模式各自的约束
    if reference is not None:
        reference_payload = json.dumps(
            compact_reference(reference), ensure_ascii=False, indent=2
        )
        text += (
            "\n\n以下是从参考项目提取的可迁移上下文。请严格按 reference_mode 继承：\n"
            "- style：只继承色调、光线、质感、景别与运镜偏好和节奏，不复制原主体与情节。\n"
            "- structure：继承镜头数量、时长结构、景别顺序与运镜，主体和场景必须根据新创意重写。\n"
            "- full：逐镜参考构图、光线和镜头语言，但替换主体、动作和场景，避免直接复制原片。\n"
            f"{reference_payload}"
        )
    return text


def normalize_prompt_plan(
    plan: PromptPlan,
    brief: PromptBrief,
    *,
    generated_at: datetime | None = None,
    reference: ReferenceContext | None = None,
    catalog_path: str = "",
) -> PromptPlan:
    """Normalize model output into a complete, time-aligned prompt plan."""
    catalog = load_catalog(catalog_path)
    # 模型可能乱序返回，先按 index 排序；一个镜头都没有则直接失败
    shots = sorted(plan.shots, key=lambda item: item.index)
    if not shots:
        raise RuntimeError("模型未返回任何镜头")

    warnings = list(plan.warnings)
    # 全局风格兜底链：模型输出 > 简报风格 > 参考项目风格 > 默认值
    global_style = (
        plan.global_style.strip()
        or brief.style
        or _reference_style(reference)
        or "cinematic natural style"
    )
    # 超出目标镜头数则截断；数量不符统一记入警告
    if len(shots) > brief.shot_count:
        shots = shots[: brief.shot_count]
        warnings.append(f"镜头数超过目标，已截断为 {brief.shot_count} 个")
    if len(shots) != brief.shot_count:
        warnings.append(
            f"目标为 {brief.shot_count} 个镜头，模型返回 {len(shots)} 个"
        )

    # 逐镜估算时长：优先 duration 字段，其次起止差，兜底均分；下限 0.1s
    durations = []
    fallback_duration = brief.duration_s / len(shots)
    for shot in shots:
        duration = shot.duration or (shot.end_s - shot.start_s)
        durations.append(max(0.1, duration or fallback_duration))

    # 按比例整体缩放，让总时长精确等于简报目标
    total = sum(durations)
    scale = brief.duration_s / total if total > 0 else 1.0
    cursor = 0.0
    normalized_shots: list[PromptShot] = []

    # 逐镜重写时间轴并补齐缺省字段
    for index, (shot, raw_duration) in enumerate(
        zip(shots, durations, strict=False), start=1
    ):
        duration = round(raw_duration * scale, 3)
        # 最后一个镜头吸收取整误差，保证精确收尾在简报总时长上
        if index == len(shots):
            duration = round(brief.duration_s - cursor, 3)
        duration = max(0.1, duration)
        shot.index = index
        shot.start_s = round(cursor, 3)
        shot.end_s = round(cursor + duration, 3)
        shot.duration = duration
        cursor = shot.end_s
        # 缺省字段兜底：空 prompt 现场合成，其余字段给保守默认值
        shot.prompt = shot.prompt.strip() or _compose_prompt(shot, brief, global_style)
        shot.negative_prompt = shot.negative_prompt or brief.negative_prompt
        shot.shot_type = shot.shot_type or "中景"
        shot.camera_movement = shot.camera_movement or "固定"
        # 转场按镜头序号从词表轮换取值，避免千篇一律
        shot.transition = shot.transition or catalog["transitions"][
            (index - 1) % len(catalog["transitions"])
        ]
        shot.locked_fields = _clean_locked_fields(shot.locked_fields)
        # structure/full 模式：按位置循环对齐参考镜头并回填来源索引
        if reference is not None and reference.mode in {"structure", "full"}:
            source_shots = reference.recipe.shots
            if source_shots and not shot.source_shot_index:
                shot.source_shot_index = source_shots[(index - 1) % len(source_shots)].index
        normalized_shots.append(shot)

    # 标题/摘要缺省时从简报内容生成
    plan.title = plan.title.strip() or brief.title.strip() or brief.idea[:40]
    plan.summary = plan.summary.strip() or (
        f"围绕“{brief.idea[:80]}”生成 {len(normalized_shots)} 个可执行镜头。"
    )
    plan.target_model = brief.target_model
    plan.language = brief.language
    plan.duration_s = brief.duration_s
    plan.aspect_ratio = brief.aspect_ratio
    plan.global_style = global_style
    plan.shots = normalized_shots
    # 同步简报级元数据与目标模型画像，合并原警告与结构校验结果
    plan.target_profile = get_model_profile(brief.target_model)
    plan.warnings = [*warnings, *validate_prompt_plan(plan, brief.duration_s)]
    plan.generated_at = generated_at or datetime.now(timezone.utc)
    return plan


def _compose_prompt(
    shot: PromptShot,
    brief: PromptBrief,
    global_style: str = "",
) -> str:
    """Compose a baseline prompt when the model omitted or cleared the shot prompt.

    语言跟随简报（zh 全中文 / en 全英文），句法按目标模型差异化，
    主体与动作从简报内容派生，禁止占位词。
    """
    return compose_shot_prompt(shot, brief, global_style)


def mock_prompt_plan(
    brief: PromptBrief,
    reference: ReferenceContext | None = None,
    *,
    scenario: str = "success",
    catalog_path: str = "",
) -> PromptPlan:
    """Build a deterministic catalog-based plan for demos, tests, and provider outages."""
    scenario = (scenario or "success").lower().strip()
    # fail 场景直接抛错，slow 场景短暂停顿模拟耗时
    if scenario == "fail":
        raise MockScenarioError("Mock 已按配置模拟提示词生成失败")
    if scenario == "slow":
        time.sleep(0.05)
    catalog = load_catalog(catalog_path)
    # 用创意文本哈希做种子：同一输入得到可复现的 Mock 方案
    seed = int(hashlib.sha1(brief.idea.encode("utf-8")).hexdigest()[:8], 16)
    count = brief.shot_count
    step = brief.duration_s / count
    shots: list[PromptShot] = []
    reference_shots = reference.recipe.shots if reference else []
    reference_palette = [
        color
        for shot in reference_shots
        for color in shot.color_palette
    ]
    global_style = (
        brief.style or _reference_style(reference) or "cinematic natural style"
    )
    entity_subject = _entity_subject(brief)
    entity_scene = _entity_scene(brief)
    # 各镜头动作从创意描述子句派生，互不雷同且不含占位词；
    # 主体来自首子句时动作从第二子句取，避免主体与动作重复
    bible_has_entities = bool(
        brief.entity_bible.products or brief.entity_bible.characters
    )
    shot_actions = derive_action_texts(brief, count, skip_first=not bible_has_entities)
    # 英文提示词但简报是中文：无模型时无法翻译，显式告知用户
    language_warnings: list[str] = []
    if brief.language != "zh" and is_cjk_text(brief.idea):
        language_warnings.append(
            "简报为中文而提示词语言选择了英文，Mock 模式无法翻译，"
            "英文提示词中保留了中文内容；配置真实模型后可获得纯英文输出。"
        )

    # local 混入镜头序号并配合不同除数取模，让各维度取值互相错开
    for index in range(1, count + 1):
        local = seed + index * 31
        shot_type = catalog["shot_types"][local % len(catalog["shot_types"])]
        movement = catalog["camera_moves"][
            (local // 3) % len(catalog["camera_moves"])
        ]
        lighting = catalog["lighting"][(local // 5) % len(catalog["lighting"])]
        transition = catalog["transitions"][
            (local // 7) % len(catalog["transitions"])
        ]
        palette = catalog["palettes"][(local // 11) % len(catalog["palettes"])]
        source_shot_index = None
        # 按位置循环取参考镜头，依据继承模式决定覆盖哪些维度
        if reference_shots:
            source_shot = reference_shots[(index - 1) % len(reference_shots)]
            if reference.mode in {"structure", "full"}:
                shot_type = source_shot.shot_type
                movement = source_shot.camera_movement
                source_shot_index = source_shot.index
            if reference.mode in {"style", "full"}:
                lighting = source_shot.lighting or lighting
                palette = source_shot.color_palette or palette
            # 其余模式退回参考项目的整体调色板（取前 5 色）
            elif reference_palette:
                palette = reference_palette[:5]
        # 均分总时长生成时间轴
        start_s = round((index - 1) * step, 3)
        end_s = round(index * step, 3)
        shot = PromptShot(
            index=index,
            start_s=start_s,
            end_s=end_s,
            duration=round(step, 3),
            shot_type=shot_type,
            camera_movement=movement,
            subject=entity_subject,
            action=shot_actions[(index - 1) % len(shot_actions)],
            scene=entity_scene,
            lighting=lighting,
            color_palette=palette,
            prompt="",
            negative_prompt=brief.negative_prompt,
            transition=transition,
            remake_notes="Mock 方案仅用于流程演示，配置文本模型后可生成真实创意。",
            source_shot_index=source_shot_index,
        )
        shot.prompt = _compose_prompt(shot, brief, global_style)
        shots.append(shot)

    return PromptPlan(
        title=brief.title or "未命名提示词方案",
        summary=f"为“{brief.idea[:80]}”生成 {count} 个镜头的 Mock 提示词方案。",
        target_model=brief.target_model,
        language=brief.language,
        duration_s=brief.duration_s,
        aspect_ratio=brief.aspect_ratio,
        global_style=global_style,
        target_profile=get_model_profile(brief.target_model),
        shots=shots,
        assumptions=["Mock 模式不调用模型，结果仅用于流程演示。"],
        warnings=["Mock 模式：未调用文本模型", *language_warnings],
    )


def _reference_style(reference: ReferenceContext | None) -> str:
    """Return the first non-empty visual style captured from the reference recipe."""
    if reference is None:
        return ""
    return next(
        (shot.visual_style for shot in reference.recipe.shots if shot.visual_style),
        "",
    )


def _clean_locked_fields(fields: list[str] | None) -> list[str]:
    """Keep only supported lock fields and remove duplicates while preserving order."""
    return list(dict.fromkeys(field for field in (fields or []) if field in _LOCKABLE_FIELDS))


def _entity_subject(brief: PromptBrief) -> str:
    """Choose the first product or character as the continuity subject."""
    bible = brief.entity_bible
    for item in [*bible.products, *bible.characters]:
        detail = item.appearance or item.description
        return f"{item.name}, {detail}" if detail else item.name
    # 实体设定为空：从创意描述派生主体，禁止 "the product or protagonist" 占位
    return derive_subject_text(brief)


def _entity_scene(brief: PromptBrief) -> str:
    """Choose the first continuity scene or derive one from the brief."""
    bible = brief.entity_bible
    if bible.scenes:
        item = bible.scenes[0]
        detail = item.appearance or item.description
        return f"{item.name}, {detail}" if detail else item.name
    # 场景难以从创意文本可靠派生（易与主体/动作子句重复），
    # 实体设定缺失时使用语言对应的保守默认场景，交给真实模型路径补全
    return "简洁的电影感场景" if brief.language == "zh" else "a clean cinematic setting"


def _entity_context(brief: PromptBrief) -> str:
    """Serialize the continuity bible for single-shot model prompts."""
    payload = brief.entity_bible.model_dump(mode="json")
    return json.dumps(payload, ensure_ascii=False, indent=2)


def regenerate_prompt_shot(
    project: PromptProject,
    shot_index: int,
    settings: Settings,
) -> tuple[PromptPlan, dict]:
    """Regenerate one shot and merge only unlocked fields into the existing timeline.

    Timing, shot index, source mapping, and explicitly locked fields are always
    preserved. The function returns the updated plan and current gateway usage
    metrics; it does not persist the plan or create a version snapshot.
    """
    # 从项目 JSON 快照还原简报、现有方案与参考上下文
    brief = PromptBrief.model_validate(project.brief_json or {})
    plan = PromptPlan.model_validate(project.plan_json or {})
    reference = (
        ReferenceContext.model_validate(project.reference_snapshot_json)
        if project.reference_snapshot_json
        else None
    )
    # 按 index 定位待重生成的镜头
    current = next(
        (shot for shot in plan.shots if shot.index == shot_index),
        None,
    )
    if current is None:
        raise ValueError("镜头不存在")

    locked = set(_clean_locked_fields(current.locked_fields))
    gateway = LLMGateway(settings)
    candidate = None
    notes: list[str] = []
    # prompt 字段被锁定时不调用模型，直接走本地重生成
    if gateway.enabled and "prompt" not in locked:
        candidate = _model_regenerate_shot(brief, current, gateway, reference)
        if candidate is not None:
            notes.append("单镜已由文本模型重生成")
    # 模型重生成失败或未启用时，降级为本地词表重生成
    if candidate is None:
        candidate = _local_regenerate_shot(
            brief,
            current,
            locked,
            settings.prompt_catalog_file,
        )
        notes.append("单镜已局部重生成")

    # 以当前镜头深拷贝为底：未锁定字段用候选覆盖，锁定字段强制沿用当前值
    merged = current.model_copy(deep=True)
    for field in _LOCKABLE_FIELDS - locked:
        if hasattr(candidate, field):
            setattr(merged, field, getattr(candidate, field))
    for field in locked:
        setattr(merged, field, getattr(current, field))
    # 序号、时间轴与来源映射不参与重生成，一律保持当前值
    merged.index = current.index
    merged.start_s = current.start_s
    merged.end_s = current.end_s
    merged.duration = current.duration
    merged.source_shot_index = current.source_shot_index
    merged.locked_fields = list(locked)
    # 合并后 prompt 仍为空时现场合成一条基线
    if not merged.prompt.strip():
        merged.prompt = _compose_prompt(merged, brief, plan.global_style)

    # 原位替换目标镜头，警告去重合并；本函数不落库、不建版本快照
    plan.shots = [
        merged if shot.index == shot_index else shot for shot in plan.shots
    ]
    plan.warnings = list(dict.fromkeys([*plan.warnings, *notes]))
    plan.generated_at = datetime.now(timezone.utc)
    return plan, gateway.stats()


def _model_regenerate_shot(
    brief: PromptBrief,
    current: PromptShot,
    gateway: LLMGateway,
    reference: ReferenceContext | None,
) -> PromptShot | None:
    """Ask the text model to rewrite one shot, returning ``None`` on any failure."""
    llm = gateway.chat_model()
    if llm is None:
        return None
    # 明确要求只重写当前镜头且不得改动时间轴字段，附上简报与实体设定
    prompt = (
        "只重写下面这一个镜头，保持整体创意与镜头时间轴不变。"
        "返回完整 PromptShot 对象，不要修改 index、start_s、end_s、duration。\n\n"
        f"创意简报：\n{_brief_text(brief, reference)}\n\n"
        f"Entity Bible：\n{_entity_context(brief)}\n\n"
        f"当前镜头：\n{json.dumps(current.model_dump(mode='json'), ensure_ascii=False, indent=2)}"
    )
    # 结构化输出 + 有界重试调用模型；任何异常都返回 None 交由上层降级
    try:
        structured = llm.with_structured_output(PromptShot, include_raw=True)
        result = retry_call(
            lambda: structured.invoke(
                [
                    SystemMessage(content=load_prompt("video_prompt_generation")),
                    HumanMessage(content=prompt),
                ]
            ),
            attempts=gateway.settings.retry_max_attempts,
            base_delay=gateway.settings.retry_base_delay_s,
            max_delay=gateway.settings.retry_max_delay_s,
        )
        # 从 raw 响应记录 token 用量，返回解析结果
        raw = result.get("raw") if isinstance(result, dict) else None
        if raw is not None:
            gateway.record_usage(raw)
        return result.get("parsed") if isinstance(result, dict) else None
    except Exception as exc:
        logger.warning("single shot regeneration failed: %s", exc)
        return None


def _local_regenerate_shot(
    brief: PromptBrief,
    current: PromptShot,
    locked: set[str],
    catalog_path: str = "",
) -> PromptShot:
    """Build a replacement shot from local catalog vocabulary without a model call."""
    catalog = load_catalog(catalog_path)
    candidate = current.model_copy(deep=True)
    # 种子混入随机 uuid，保证每次本地重生成结果都不同
    seed = int(
        hashlib.sha1(f"{current.prompt}:{uuid.uuid4().hex}".encode("utf-8")).hexdigest()[:8],
        16,
    )
    # 仅重抽未锁定字段：词表取值用不同除数错开组合
    if "shot_type" not in locked:
        candidate.shot_type = catalog["shot_types"][seed % len(catalog["shot_types"])]
    if "camera_movement" not in locked:
        candidate.camera_movement = catalog["camera_moves"][
            (seed // 3) % len(catalog["camera_moves"])
        ]
    if "lighting" not in locked:
        candidate.lighting = catalog["lighting"][
            (seed // 5) % len(catalog["lighting"])
        ]
    if "transition" not in locked:
        candidate.transition = catalog["transitions"][
            (seed // 7) % len(catalog["transitions"])
        ]
    if "color_palette" not in locked:
        candidate.color_palette = catalog["palettes"][
            (seed // 11) % len(catalog["palettes"])
        ]
    # prompt 未锁定时基于新抽到的字段重新合成提示词
    if "prompt" not in locked:
        candidate.prompt = _compose_prompt(
            candidate,
            brief,
            brief.style or "cinematic natural style",
        )
    return candidate
