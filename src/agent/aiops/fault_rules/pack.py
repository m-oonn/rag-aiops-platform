"""规则包加载与校验。

一个包 = 一个台账分区（host/network/app/...）；包内每条规则对应一个故障 ID。
校验失败直接抛错：规则写错却静默跳过，会让覆盖率虚高。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterable

import yaml

from src.agent.aiops.fault_rules.engine import RuleExpressionError
from src.agent.aiops.fault_rules.model import LEVEL_PRIORITY, Rule

RULE_ID = re.compile(r"^[A-Z]{1,3}\d{2}$")
PACK_DIR = Path(__file__).with_name("packs")


def _collect_fields(node: Any, out: list[str]) -> None:
    if not isinstance(node, dict):
        raise RuleExpressionError(f"表达式节点必须是对象: {node!r}")
    keys = set(node)
    if "all" in keys or "any" in keys:
        children = node.get("all") if "all" in keys else node.get("any")
        if not isinstance(children, list) or not children:
            raise RuleExpressionError("all/any 必须是非空列表")
        for child in children:
            _collect_fields(child, out)
        return
    if "not" in keys:
        _collect_fields(node["not"], out)
        return
    field_name = node.get("field")
    if not isinstance(field_name, str) or not field_name:
        raise RuleExpressionError(f"表达式缺少 field: {node!r}")
    out.append(field_name)


def parse_rule(raw: dict, section: str, source: str) -> Rule:
    if not isinstance(raw, dict):
        raise RuleExpressionError(f"{source}: 规则必须是对象")
    rule_id = str(raw.get("id", ""))
    if not RULE_ID.fullmatch(rule_id):
        raise RuleExpressionError(f"{source}: 非法故障 ID {rule_id!r}")
    name = str(raw.get("name") or "").strip()
    if not name:
        raise RuleExpressionError(f"{source}: {rule_id} 缺少 name")
    level = str(raw.get("level") or "").strip().upper()
    if level not in LEVEL_PRIORITY:
        raise RuleExpressionError(f"{source}: {rule_id} 的 level 必须是 D/I/M，实际 {level!r}")
    expression = raw.get("expression")
    if not isinstance(expression, dict):
        raise RuleExpressionError(f"{source}: {rule_id} 缺少 expression")
    from src.agent.aiops.fault_rules.thresholds import ThresholdError, resolve
    try:
        expression = resolve(expression)
    except ThresholdError as exc:
        raise RuleExpressionError(f"{source}: {rule_id} {exc}") from exc
    fields: list[str] = []
    _collect_fields(expression, fields)
    return Rule(
        id=rule_id,
        name=name,
        section=str(raw.get("section") or section),
        level=level,
        expression=expression,
        requires=tuple(dict.fromkeys(fields)),
        note=str(raw.get("note") or ""),
        conclusion=str(raw.get("conclusion") or "").strip(),
    )


def load_pack(path: Path) -> list[Rule]:
    path = Path(path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise RuleExpressionError(f"{path.name}: YAML 解析失败: {exc}") from exc
    if not isinstance(data, dict):
        raise RuleExpressionError(f"{path.name}: 顶层必须是对象")
    section = str(data.get("section") or path.stem)
    rules = data.get("rules")
    if not isinstance(rules, list) or not rules:
        raise RuleExpressionError(f"{path.name}: rules 必须是非空列表")
    return [parse_rule(item, section, path.name) for item in rules]


def load_packs(directory: Path | None = None) -> list[Rule]:
    directory = Path(directory or PACK_DIR)
    rules: list[Rule] = []
    seen: dict[str, str] = {}
    for path in sorted(directory.glob("*.yaml")):
        for rule in load_pack(path):
            if rule.id in seen:
                raise RuleExpressionError(
                    f"故障 ID {rule.id} 重复：{seen[rule.id]} 与 {path.name}")
            seen[rule.id] = path.name
            rules.append(rule)
    if not rules:
        raise RuleExpressionError(f"{directory} 下没有可用规则包")
    return rules


def describe(rules: Iterable[Rule]) -> dict:
    """规则包概览：按分区与证据等级计数，供文档与报告核对。"""
    by_section: dict[str, int] = {}
    by_level: dict[str, int] = {}
    total = 0
    for rule in rules:
        total += 1
        by_section[rule.section] = by_section.get(rule.section, 0) + 1
        by_level[rule.level] = by_level.get(rule.level, 0) + 1
    return {"total": total, "by_section": by_section, "by_level": by_level}
