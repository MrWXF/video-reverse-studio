"""Load versioned prompt templates and the shot-vocabulary catalog bundled with the app."""

import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

# 提示词模板目录与内置的镜头词表文件
_PROMPT_DIR = Path(__file__).resolve().parent
_CATALOG_PATH = _PROMPT_DIR / "catalog.json"
# 缓存键带文件 mtime：文件被修改后键自然失效，实现免重启热更新
_CATALOG_CACHE: dict[tuple[str, int], dict] = {}


def load_prompt(name: str) -> str:
    """Read one bundled Markdown prompt template by name."""
    return (_PROMPT_DIR / f"{name}.md").read_text(encoding="utf-8")


def load_catalog(override_path: str = "") -> dict:
    """Load the prompt vocabulary with mtime-based hot reload."""
    # 相对路径以模板目录为基准解析，未指定时用内置词表
    path = Path(override_path).expanduser() if override_path else _CATALOG_PATH
    if not path.is_absolute():
        path = (_PROMPT_DIR / path).resolve()
    try:
        # mtime 未变化直接命中缓存
        mtime = path.stat().st_mtime_ns
        key = (str(path), mtime)
        if key in _CATALOG_CACHE:
            return _CATALOG_CACHE[key]
        payload = json.loads(path.read_text(encoding="utf-8"))
        # 校验必需键齐全且非空，坏词表直接报错而不是静默给出残缺数据
        required = {
            "shot_types",
            "camera_moves",
            "lighting",
            "transitions",
            "palettes",
            "subjects",
            "scenes",
            "styles",
            "origins",
        }
        missing = required - set(payload)
        if missing:
            raise ValueError(f"prompt catalog missing keys: {sorted(missing)}")
        for key_name in required:
            if not payload[key_name]:
                raise ValueError(f"prompt catalog key is empty: {key_name}")
        # 只保留最新一份缓存，避免多版本词表在缓存里堆积
        _CATALOG_CACHE.clear()
        _CATALOG_CACHE[key] = payload
        return payload
    except Exception as exc:
        # 自定义词表加载失败时回退内置词表并告警；内置词表本身坏了才向上抛
        if path != _CATALOG_PATH:
            logger.warning("custom prompt catalog unavailable, using built-in: %s", exc)
            return load_catalog("")
        raise
