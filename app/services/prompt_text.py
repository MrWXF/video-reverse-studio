"""提示词文本组装：语言一致、目标模型差异化、禁用占位词。

本模块是 Mock/兜底路径的"文案引擎"。真实 LLM 路径由
``app/prompts/video_prompt_generation.md`` 约束，本模块保证无模型时
输出依然可用：
1. 语言一致：简报选中文就全中文，选英文就全英文，不允许中英混排；
2. 无占位词：主体/动作/场景一律从 Brief（创意描述、实体设定）派生，
   禁止 "the product or protagonist" / "a clear, purposeful action" 这类空话；
3. 模型差异化：Veo/可灵/Runway/Pika 各自使用贴近其官方提示词习惯的句法，
   而不是同一模板换结尾。
"""

from __future__ import annotations

import re

from ..schemas import PromptBrief, PromptShot

# ---------------------------------------------------------------------------
# 术语对照表：把 catalog.json 的中文词表映射为英文提示词用语。
# 未命中的文本原样保留（用户自填内容不强行翻译）。
# ---------------------------------------------------------------------------
TERM_EN: dict[str, str] = {
    # 景别
    "远景": "wide establishing shot",
    "全景": "full shot",
    "中景": "medium shot",
    "近景": "medium close-up",
    "特写": "close-up",
    "大特写": "extreme close-up",
    # 运镜
    "固定": "locked-off camera",
    "缓慢推镜": "slow push-in",
    "横移": "lateral tracking move",
    "跟拍": "following shot",
    "手持跟随": "handheld follow",
    "环绕": "orbiting arc move",
    "升降": "crane rise and fall",
    # 光线
    "自然柔光": "soft natural light",
    "侧逆光": "side backlight",
    "暖色轮廓光": "warm rim light",
    "冷色环境光": "cool ambient light",
    "高对比硬光": "hard high-contrast light",
    "程序化布光": "even studio lighting",
    # 主体
    "人物": "a person",
    "产品": "the product",
    "街景": "a city street",
    "手部特写": "a pair of hands in close-up",
    "自然景观": "a natural landscape",
    # 场景
    "室内": "an interior space",
    "城市街道": "a city street",
    "自然户外": "natural outdoor surroundings",
    "纯色背景棚拍": "a studio with a solid-color backdrop",
    "夜景": "a night scene",
    # 风格
    "写实电影感": "grounded cinematic realism",
    "广告质感": "polished commercial look",
    "纪录片": "documentary observation",
    "赛博朋克": "cyberpunk aesthetic",
    "极简": "minimalist composition",
    # 转场
    "直切": "hard cut",
    "叠化": "dissolve",
    "遮挡转场": "wipe through a foreground element",
    "动作衔接": "match cut on action",
    "淡入淡出": "fade in and out",
}

# 创意描述切分符：中英文标点都认，切成"子句/动作节拍"
_CLAUSE_SPLIT = re.compile(r"[，。；;、,\n！!？?·]+")


def to_english(term: str) -> str:
    """把已知中文术语翻译成英文；未知文本原样返回。"""
    cleaned = (term or "").strip()
    return TERM_EN.get(cleaned, cleaned)


def is_cjk_text(text: str) -> bool:
    """判断文本是否以中文为主（用于检测英文提示词里混入的中文片段）。"""
    if not text:
        return False
    cjk = sum(1 for ch in text if "一" <= ch <= "鿿")
    letters = sum(1 for ch in text if ch.isalpha())
    # 无字母（纯数字/符号）不算中文；字母里 CJK 过半才算
    return letters > 0 and cjk >= letters * 0.5


def idea_clauses(idea: str) -> list[str]:
    """把创意描述切成子句列表，作为主体/动作的派生素材。"""
    parts = [part.strip() for part in _CLAUSE_SPLIT.split(idea or "")]
    return [part for part in parts if len(part) >= 2]


# 中文简报常见的"为 X 拍摄/制作 Y"包装：剥掉外壳取核心主体
_ZH_WRAPPER = re.compile(r"^(?:为|给)\s*(.{2,24}?)(?:拍摄|制作|创作|剪)")
# 英文简报开头的时间量词与制作动词：同样剥掉
_EN_LEAD = re.compile(r"^(?:\d+\s*[sS秒]?\s*|an?\s+|\d+\s*-\s*[sS]?\s*)", re.IGNORECASE)


def _trim_subject(text: str, limit: int) -> str:
    """按语言习惯截断主体：英文不切断单词，中文按字符截。"""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if is_cjk_text(text):
        return cut
    # 英文：回退到最后一个空格，避免半个单词
    if " " in cut:
        return cut[: cut.rfind(" ")].rstrip(",.;:")
    return cut


def derive_subject_text(brief: PromptBrief) -> str:
    """从创意描述派生主体短语，代替占位词。

    优先级：创意首子句（剥掉"为…拍摄"式包装）> 标题 > 原文截断。
    """
    clauses = idea_clauses(brief.idea)
    candidate = clauses[0] if clauses else (brief.title or brief.idea or "").strip()
    if candidate:
        # 中文先剥"为 X 拍摄"包装；英文剥开头的 "15s " 之类时间量词
        wrapped = _ZH_WRAPPER.search(candidate)
        if wrapped:
            candidate = wrapped.group(1)
        else:
            candidate = _EN_LEAD.sub("", candidate).strip() or candidate
        return _trim_subject(candidate, 36 if is_cjk_text(candidate) else 48)
    return "创意主体" if brief.language == "zh" else "the core subject"


# 叙事阶段前缀：子句数量不足时按阶段包装，保证各镜头动作不雷同
_STAGES_ZH = ("开场引出", "细节展开", "情绪推进", "收尾定格")
_STAGES_EN = ("open on", "develop in detail", "build the emotion", "close on")


def derive_action_texts(brief: PromptBrief, count: int, *, skip_first: bool = False) -> list[str]:
    """为 ``count`` 个镜头派生互不相同的动作描述。

    子句充足时逐条分配；不足时按叙事阶段（开场/展开/推进/收尾）循环包装，
    每个镜头至少在"角色"上有所区别，杜绝 "a clear, purposeful action"。
    ``skip_first``：首子句已被用作主体时，从第二个子句起取动作，避免主体动作重复。
    """
    clauses = idea_clauses(brief.idea)
    if skip_first and len(clauses) > 1:
        clauses = clauses[1:]
    clauses = clauses or [brief.idea.strip()[:40] or brief.title or "核心创意"]
    zh = brief.language == "zh"
    total = max(count, 1)
    actions: list[str] = []
    for index in range(total):
        clause = clauses[index % len(clauses)]
        if len(clauses) >= total:
            actions.append(clause)
        else:
            stage = (_STAGES_ZH if zh else _STAGES_EN)[index % len(_STAGES_ZH)]
            actions.append(f"{stage}：{clause}" if zh else f"{stage}: {clause}")
    return actions


def fallback_action(brief: PromptBrief, shot_index: int) -> str:
    """单镜头兜底动作：按镜头序号取派生动作列表中的对应项。"""
    actions = derive_action_texts(brief, max(shot_index, 1))
    return actions[(shot_index - 1) % len(actions)]


def _consistency_suffix(brief: PromptBrief) -> str:
    """附加最多 3 条实体一致性规则，保障跨镜头连贯。"""
    rules = [rule for rule in brief.entity_bible.consistency_rules if rule][:3]
    if not rules:
        return ""
    if brief.language == "zh":
        return "。一致性要求：" + "；".join(rules)
    return ". Continuity: " + "; ".join(rules)


def _shot_context(shot: PromptShot, brief: PromptBrief) -> dict:
    """汇总单镜头的描述槽位（主体/动作等缺省时从 Brief 派生）。"""
    duration = shot.duration or max(shot.end_s - shot.start_s, 0.1)
    return {
        "subject": (shot.subject or "").strip() or derive_subject_text(brief),
        "action": (shot.action or "").strip() or fallback_action(brief, shot.index),
        "scene": (shot.scene or "").strip(),
        "shot_type": (shot.shot_type or "").strip(),
        "movement": (shot.camera_movement or "").strip(),
        "lighting": (shot.lighting or "").strip(),
        "style": (brief.style or "").strip(),
        "mood": (brief.mood or "").strip(),
        "ratio": brief.aspect_ratio,
        "duration": duration,
        "palette": [color for color in (shot.color_palette or []) if color][:5],
    }


def _compose_zh(shot: PromptShot, brief: PromptBrief, global_style: str, model: str) -> str:
    """中文提示词：按目标模型使用不同句法。"""
    ctx = _shot_context(shot, brief)
    style = ctx["style"] or global_style or "写实电影感"
    scene = ctx["scene"] or "简洁的电影感场景"
    shot_type = ctx["shot_type"] or "中景"
    movement = ctx["movement"] or "固定"
    lighting = ctx["lighting"] or "自然柔光"
    mood = f"，整体氛围{ctx['mood']}" if ctx["mood"] else ""
    palette = f"，主色调 {' '.join(ctx['palette'])}" if ctx["palette"] else ""

    if model == "kling":
        # 可灵官方对中文结构化描述支持最好：四段式字段
        prompt = (
            f"主体：{ctx['subject']}。画面：{ctx['action']}，场景：{scene}。"
            f"镜头：{shot_type}，{movement}。光线：{lighting}。风格：{style}。"
            f"画幅 {ctx['ratio']}，单镜约 {ctx['duration']:.1f} 秒{palette}"
        )
    elif model == "veo":
        # Veo 偏好自然语言完整句子，主谓宾清晰、一句话一个信息层
        prompt = (
            f"{shot_type}：{ctx['subject']}{ctx['action']}，"
            f"镜头{movement}，{lighting}，{style}{mood}，{ctx['ratio']} 画幅。"
        )
    elif model == "runway":
        # Runway 建议以镜头指令开头、单一动作、短句
        prompt = (
            f"镜头指令：{movement}。画面：{ctx['subject']}{ctx['action']}。"
            f"光线：{lighting}。风格：{style}。"
        )
    elif model == "pika":
        # Pika 提示词宜精简：关键词逗号串联
        prompt = f"{ctx['subject']}，{ctx['action']}，{shot_type}，{movement}，{lighting}，{style}"
    else:
        # 通用/Sora/Luma：结构化全要素
        prompt = (
            f"{shot_type}，{ctx['subject']}，{ctx['action']}，场景：{scene}，"
            f"运镜：{movement}，{lighting}，{style}{mood}{palette}，"
            f"{ctx['ratio']} 画幅，单镜约 {ctx['duration']:.1f} 秒"
        )
    return prompt + _consistency_suffix(brief)


def _compose_en(shot: PromptShot, brief: PromptBrief, global_style: str, model: str) -> str:
    """英文提示词：按目标模型使用不同句法，中文术语自动翻译。"""
    ctx = _shot_context(shot, brief)
    # 简报未提供英文内容时保持原样（可能是用户自填英文），术语表只翻译已知词
    subject = ctx["subject"]
    action = ctx["action"]
    scene = to_english(ctx["scene"]) if ctx["scene"] in TERM_EN else (ctx["scene"] or "a clean cinematic setting")
    shot_type = to_english(ctx["shot_type"]) if ctx["shot_type"] in TERM_EN else (ctx["shot_type"] or "medium shot")
    movement = to_english(ctx["movement"]) if ctx["movement"] in TERM_EN else (ctx["movement"] or "locked-off camera")
    lighting = to_english(ctx["lighting"]) if ctx["lighting"] in TERM_EN else (ctx["lighting"] or "soft natural light")
    style_raw = ctx["style"] or global_style or "写实电影感"
    style = to_english(style_raw) if style_raw in TERM_EN else style_raw
    mood = ctx["mood"]
    ratio = ctx["ratio"]
    palette = ctx["palette"]

    if model == "veo":
        # Veo：自然语言连贯段落，主谓宾完整
        article = "an" if movement[:1].lower() in "aeiou" else "a"
        sentences = [
            f"{shot_type[0].upper()}{shot_type[1:]} of {subject}: {action}",
            f"the camera performs {article} {movement}",
            f"{lighting} shapes the scene",
        ]
        if mood:
            sentences.append(f"{mood} mood")
        sentences.append(f"{style} look, {ratio} frame")
        prompt = ". ".join(sentences) + "."
    elif model == "runway":
        # Runway：镜头指令开头 + 单一动作 + 短描述
        prompt = (
            f"{movement}: {subject} {action}. "
            f"{lighting}, {style}, {ratio}."
        )
    elif model == "pika":
        # Pika：精简关键词串
        prompt = f"{subject} {action}, {shot_type}, {movement}, {lighting}, {style}"
    elif model == "kling":
        # 可灵英文模式：结构化字段
        prompt = (
            f"Subject: {subject}. Scene: {scene}. Action: {action}. "
            f"Camera: {shot_type}, {movement}. Lighting: {lighting}. Style: {style}"
        )
        if palette:
            prompt += f". Color palette: {', '.join(palette)}"
    else:
        # 通用/Sora/Luma：结构化全要素
        prompt = (
            f"{shot_type} of {subject}, {action}, in {scene}, {movement}, "
            f"{lighting}, {style}"
            + (f", {mood} mood" if mood else "")
            + (f", color palette {', '.join(palette)}" if palette else "")
            + f", {ratio} aspect ratio, about {ctx['duration']:.1f}s per shot"
        )
    return prompt + _consistency_suffix(brief)


def compose_shot_prompt(
    shot: PromptShot,
    brief: PromptBrief,
    global_style: str = "",
    *,
    language: str | None = None,
    model: str | None = None,
) -> str:
    """组装单镜头提示词：语言与目标模型由简报决定，缺省字段自动派生。"""
    lang = (language or brief.language or "en").lower()
    target = (model or brief.target_model or "generic").strip().lower()
    if lang == "zh":
        return _compose_zh(shot, brief, global_style, target)
    return _compose_en(shot, brief, global_style, target)


def analyze_prompt_language(prompt: str) -> str:
    """粗略判断提示词的主语言：返回 ``zh`` / ``en`` / ``mixed``。"""
    if not prompt:
        return "en"
    cjk = sum(1 for ch in prompt if "一" <= ch <= "鿿")
    latin = sum(1 for ch in prompt if "a" <= ch.lower() <= "z")
    if cjk and latin:
        return "mixed"
    return "zh" if cjk else "en"
