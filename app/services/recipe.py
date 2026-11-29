"""Render reverse-engineering recipes as Markdown or JSON artifacts."""

import json

from jinja2 import Environment, FileSystemLoader, select_autoescape

from ..config import PROJECT_ROOT
from ..schemas import Recipe

_TEMPLATE_DIR = PROJECT_ROOT / "app" / "templates"
# origin 枚举 -> 中文标签的映射，模板渲染时翻译展示
_ORIGIN_LABELS = {
    "filmed": "实拍",
    "ai_generated": "AI 生成",
    "code_generated": "代码/3D 生成",
    "unknown": "未知",
}
# Jinja 环境：自动转义 HTML/XML，并去除块标签产生的多余换行缩进
_env = Environment(
    loader=FileSystemLoader(str(_TEMPLATE_DIR)),
    autoescape=select_autoescape(["html", "xml"]),
    trim_blocks=True,
    lstrip_blocks=True,
)


def render_markdown(recipe: Recipe) -> str:
    """Render a recipe with the bundled Markdown template."""
    template = _env.get_template("video.md.j2")
    # 把标签翻译函数注入模板上下文，模板里直接调用 origin_label(...)
    return template.render(
        recipe=recipe,
        origin_label=lambda key: _ORIGIN_LABELS.get(key, "未知"),
    )


def render_json(recipe: Recipe) -> str:
    """Serialize a recipe as indented UTF-8 JSON."""
    # mode="json" 确保 datetime 等类型转为可序列化的字符串
    return json.dumps(recipe.model_dump(mode="json"), ensure_ascii=False, indent=2)
