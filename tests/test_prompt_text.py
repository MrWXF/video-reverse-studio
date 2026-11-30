"""提示词文本组装的质量约束：语言一致、无占位词、目标模型差异化。"""

import pytest

from app.schemas import PromptBrief, PromptShot
from app.services.mock import mock_analysis
from app.services.prompt_generation import mock_prompt_plan
from app.services.prompt_text import (
    compose_shot_prompt,
    derive_action_texts,
    derive_subject_text,
    idea_clauses,
    is_cjk_text,
)

ZH_IDEA = (
    "为一家精品咖啡品牌拍摄 15 秒产品广告，突出咖啡豆研磨、手冲和成品的质感，"
    "画面克制高级，最后落在品牌标识上"
)
EN_IDEA = (
    "15s specialty coffee brand spot,highlighting bean grinding,"
    "pour-over ritual and the final cup,warm restrained visuals,ends on logo"
)

# 被用户报告点名的占位词，任何输出都不允许出现
BANNED_PHRASES = (
    "the product or protagonist",
    "a clear, purposeful action",
    "performs a clear, visually readable action",
    "the main subject",
)


def make_brief(**overrides) -> PromptBrief:
    values = {
        "title": "咖啡广告",
        "idea": ZH_IDEA,
        "duration_s": 12.0,
        "shot_count": 4,
        "language": "zh",
    }
    values.update(overrides)
    return PromptBrief(**values)


def cjk_ratio(text: str) -> float:
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return 0.0
    cjk = sum(1 for ch in letters if "一" <= ch <= "鿿")
    return cjk / len(letters)


class TestIdeaClauses:
    def test_splits_chinese_and_english_clauses(self):
        assert idea_clauses(ZH_IDEA)[:2] == ["为一家精品咖啡品牌拍摄 15 秒产品广告", "突出咖啡豆研磨"]
        assert len(idea_clauses(EN_IDEA)) == 5

    def test_empty_idea_returns_no_clauses(self):
        assert idea_clauses("  ") == []

    def test_cjk_detection(self):
        assert is_cjk_text("咖啡品牌")
        assert is_cjk_text("一家精品咖啡品牌 15 秒")
        assert not is_cjk_text("specialty coffee")
        assert not is_cjk_text("15:9")


class TestSubjectAndActions:
    def test_subject_derived_from_idea_not_placeholder(self):
        subject = derive_subject_text(make_brief())
        assert "咖啡" in subject
        assert not any(phrase in subject for phrase in BANNED_PHRASES)

    def test_subject_strips_zh_wrapper(self):
        # "为 X 拍摄" 包装应剥掉，取核心主体
        subject = derive_subject_text(make_brief(idea="为一款运动手表拍摄 30 秒广告，突出夜跑场景"))
        assert "拍摄" not in subject
        assert "运动手表" in subject

    def test_actions_vary_per_shot(self):
        actions = derive_action_texts(make_brief(), 4)
        assert len(set(actions)) == 4
        assert not any(phrase in action for action in actions for phrase in BANNED_PHRASES)

    def test_actions_skip_subject_clause_when_requested(self):
        brief = make_brief()
        actions = derive_action_texts(brief, 3, skip_first=True)
        # 首子句（主体来源）不应再出现在动作里
        assert all("为一家精品咖啡品牌拍摄" not in action for action in actions)

    def test_short_idea_gets_stage_prefixed_actions(self):
        brief = make_brief(idea="咖啡广告", shot_count=3)
        actions = derive_action_texts(brief, 3)
        assert len(set(actions)) == 3
        assert any("开场" in action for action in actions)


class TestMockAnalysisPrompt:
    def test_prompt_is_pure_english(self):
        # 用户报告："广告质感 远景 of 人物 in 自然户外" 中英混杂
        prompt = mock_analysis(1, 0.0, 3.2).prompt
        assert cjk_ratio(prompt) == 0.0
        assert " of " in prompt and " in " in prompt
        assert prompt[0].isascii()

    def test_prompt_deterministic(self):
        assert mock_analysis(2, 1.0, 4.0).prompt == mock_analysis(2, 1.0, 4.0).prompt


class TestMockPlanLanguage:
    def test_zh_plan_prompts_are_chinese(self):
        plan = mock_prompt_plan(make_brief(target_model="kling"))
        for shot in plan.shots:
            # 中文提示词里不应出现英文连接句式（比例词/hex 色值除外）
            for token in (" of ", " in ", " with ", " shot of "):
                assert token not in shot.prompt
            assert cjk_ratio(shot.prompt) > 0.3

    def test_en_plan_prompts_are_english_for_english_brief(self):
        brief = make_brief(
            idea=EN_IDEA,
            title="Coffee ad",
            language="en",
            target_model="veo",
        )
        plan = mock_prompt_plan(brief)
        for shot in plan.shots:
            assert cjk_ratio(shot.prompt) == 0.0, shot.prompt

    def test_no_banned_placeholders_anywhere(self):
        for brief in (
            make_brief(language="zh"),
            make_brief(idea=EN_IDEA, title="Coffee", language="en"),
        ):
            plan = mock_prompt_plan(brief)
            for shot in plan.shots:
                for field in (shot.subject, shot.action, shot.prompt):
                    assert not any(phrase in field for phrase in BANNED_PHRASES), field

    def test_zh_idea_with_en_language_adds_warning(self):
        brief = make_brief(language="en", target_model="veo")
        plan = mock_prompt_plan(brief)
        assert any("无法翻译" in warning for warning in plan.warnings)

    def test_actions_come_from_idea(self):
        plan = mock_prompt_plan(make_brief(shot_count=4))
        actions = [shot.action for shot in plan.shots]
        assert len(set(actions)) == 4
        assert any("咖啡豆研磨" in action for action in actions)


class TestModelDifferentiation:
    @pytest.mark.parametrize("model", ["veo", "kling", "runway", "pika", "generic"])
    def test_each_model_produces_prompt(self, model):
        brief = make_brief(idea=EN_IDEA, title="Coffee", language="en", target_model=model)
        shot = PromptShot(index=1, shot_type="特写", camera_movement="缓慢推镜", lighting="自然柔光")
        prompt = compose_shot_prompt(shot, brief)
        assert prompt
        assert cjk_ratio(prompt) == 0.0

    def test_models_produce_distinct_syntax(self):
        brief = make_brief(idea=EN_IDEA, title="Coffee", language="en")
        shot = PromptShot(
            index=1,
            shot_type="特写",
            camera_movement="缓慢推镜",
            lighting="自然柔光",
            color_palette=["#111111", "#222222"],
        )
        prompts = {
            model: compose_shot_prompt(shot, brief, model=model)
            for model in ("veo", "kling", "runway", "pika")
        }
        # 两两句法结构应有明显差异，而不是同一模板换结尾
        values = list(prompts.values())
        assert len(set(values)) == 4
        assert prompts["runway"].startswith("slow push-in:")
        assert "Subject:" in prompts["kling"]
        assert "the camera performs a slow push-in" in prompts["veo"]
        assert len(prompts["pika"]) < len(prompts["veo"])

    def test_zh_models_produce_distinct_syntax(self):
        brief = make_brief()
        shot = PromptShot(index=1, shot_type="特写", camera_movement="缓慢推镜")
        prompts = {
            model: compose_shot_prompt(shot, brief, model=model)
            for model in ("veo", "kling", "runway", "pika")
        }
        assert len(set(prompts.values())) == 4
        assert prompts["kling"].startswith("主体：")
        assert prompts["runway"].startswith("镜头指令：")
