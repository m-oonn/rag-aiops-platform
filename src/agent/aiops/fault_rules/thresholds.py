"""阈值解析：规则表达式中的 ${TH.xxx} 占位符在加载时替换为配置值。

好处：阈值集中在一处可审计、可替换为标定结果；规则本身不再散落魔数。
未定义的占位符直接报错，避免"写错名字却永远不命中"。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

THRESHOLD_SPEC = Path(__file__).with_name("thresholds.yaml")
PLACEHOLDER = re.compile(r"^\$\{TH\.([a-z0-9_]+)\}$")
_CACHE: dict[str, Any] | None = None


class ThresholdError(ValueError):
    pass


def load_thresholds(path: Path | None = None) -> dict[str, Any]:
    global _CACHE
    if path is None and _CACHE is not None:
        return _CACHE
    spec_path = Path(path or THRESHOLD_SPEC)
    data = yaml.safe_load(spec_path.read_text(encoding="utf-8")) or {}
    raw = data.get("thresholds")
    if not isinstance(raw, dict) or not raw:
        raise ThresholdError(f"{spec_path.name}: thresholds 必须是非空对象")
    values: dict[str, Any] = {}
    for name, item in raw.items():
        if isinstance(item, dict):
            if "value" not in item:
                raise ThresholdError(f"{spec_path.name}: {name} 缺少 value")
            values[str(name)] = item["value"]
        else:
            values[str(name)] = item
    if path is None:
        _CACHE = values
    return values


def resolve(node: Any, values: dict[str, Any] | None = None) -> Any:
    """递归替换占位符；非字符串原样返回。"""
    values = values if values is not None else load_thresholds()
    if isinstance(node, str):
        match = PLACEHOLDER.match(node.strip())
        if not match:
            return node
        name = match.group(1)
        if name not in values:
            raise ThresholdError(f"未定义的阈值占位符: {name}")
        return values[name]
    if isinstance(node, list):
        return [resolve(item, values) for item in node]
    if isinstance(node, dict):
        return {key: resolve(value, values) for key, value in node.items()}
    return node
