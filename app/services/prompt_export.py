"""Render completed prompt plans as Markdown or JSON exports."""

import json

from jinja2 import Environment, FileSystemLoader, select_autoescape

from ..config import PROJECT_ROOT
from ..schemas import PromptPlan

_TEMPLATE_DIR = PROJECT_ROOT / "app" / "templates"
# Jinja 环境：自动转义 + 去除块标签产生的多余空白，与配方导出共用同一套配置
_env = Environment(
    loader=FileSystemLoader(str(_TEMPLATE_DIR)),
    autoescape=select_autoescape(["html", "xml"]),
    trim_blocks=True,
    lstrip_blocks=True,
)


def render_prompt_markdown(plan: PromptPlan) -> str:
    """Render a prompt plan with the bundled Markdown template."""
    template = _env.get_template("prompt_plan.md.j2")
    return template.render(plan=plan)


def render_prompt_json(plan: PromptPlan) -> str:
    """Serialize a prompt plan as indented UTF-8 JSON."""
    # mode="json" 确保生成时间等类型转为可序列化的字符串
    return json.dumps(plan.model_dump(mode="json"), ensure_ascii=False, indent=2)
