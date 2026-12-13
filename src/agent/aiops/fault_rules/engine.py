"""规则求值器：把声明式判定表达式在字段快照上求成三值结果。

表达式语法（YAML 可直接书写）：

    expression:
      any:                                  # all / any / not
        - field: m.disk.fs_used_ratio{/}
          op: ">="
          value: 0.98
        - field: l.evidence.text
          op: contains
          value: "No space left on device"

    expression:                             # 序列聚合
      field: m.cpu.util
      agg: consecutive                      # consecutive/pct/rate/delta/count/max/min/mean/last
      n: 5
      op: ">="
      value: 85

三值语义与规格第 18 节一致：字段缺失 → UNKNOWN；all 中任一 FALSE 即 FALSE；
any 中任一 TRUE 即 TRUE；其余情况只要存在 UNKNOWN 就是 UNKNOWN。
"""

from __future__ import annotations

import re
from typing import Any, Iterable

from src.agent.aiops.fault_rules.model import (
    LEVEL_PRIORITY,
    ROLE_CANDIDATE,
    ROLE_PRIMARY,
    ROLE_SECONDARY,
    ROLE_SYMPTOM,
    Fact,
    FaultFinding,
    Rule,
    RuleDiagnosis,
    RuleHit,
    Snapshot,
    Truth,
)

_NUMERIC_OPS = {">=", ">", "<=", "<"}
_STRING_OPS = {"contains", "not_contains", "regex", "in", "not_in", "exists", "truthy", "falsy"}
_AGG_OPS = {"consecutive", "pct", "rate", "delta", "count", "max", "min", "mean", "last"}
_LAYERS = ("app", "container", "middleware", "api", "network", "host", "storage", "cloud",
           "hardware", "data", "security", "change", "observability", "architecture",
           "business", "human")


class RuleExpressionError(ValueError):
    """规则表达式不合法：不静默跳过，直接报错，避免规则写错却永远不命中。"""


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _samples(value: Any) -> list[tuple[float, float]] | None:
    if not isinstance(value, dict):
        return None
    raw = value.get("samples")
    if not isinstance(raw, list):
        return None
    rows: list[tuple[float, float]] = []
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        timestamp, sample = _number(item[0]), _number(item[1])
        if timestamp is None or sample is None:
            continue
        rows.append((timestamp, sample))
    return rows


def _compare(op: str, actual: Any, expected: Any) -> Truth:
    if actual is None:
        return Truth.UNKNOWN
    if op in _NUMERIC_OPS:
        left, right = _number(actual), _number(expected)
        if left is None or right is None:
            return Truth.UNKNOWN
        return Truth.TRUE if {
            ">=": left >= right, ">": left > right,
            "<=": left <= right, "<": left < right,
        }[op] else Truth.FALSE
    if op == "==":
        if _number(actual) is not None and _number(expected) is not None:
            return Truth.TRUE if _number(actual) == _number(expected) else Truth.FALSE
        return Truth.TRUE if actual == expected else Truth.FALSE
    if op == "!=":
        return Truth.FALSE if _compare("==", actual, expected) is Truth.TRUE else Truth.TRUE
    if op in {"contains", "not_contains"}:
        hit = str(expected).lower() in str(actual).lower()
        return Truth.TRUE if (hit if op == "contains" else not hit) else Truth.FALSE
    if op == "regex":
        try:
            hit = re.search(str(expected), str(actual), re.IGNORECASE | re.MULTILINE) is not None
        except re.error as exc:
            raise RuleExpressionError(f"非法正则 {expected!r}: {exc}") from exc
        return Truth.TRUE if hit else Truth.FALSE
    if op in {"in", "not_in"}:
        if not isinstance(expected, (list, tuple, set)):
            raise RuleExpressionError(f"{op} 的 value 必须是列表")
        hit = actual in expected
        return Truth.TRUE if (hit if op == "in" else not hit) else Truth.FALSE
    if op == "exists":
        present = actual not in (None, "", [], {})
        return Truth.TRUE if present else Truth.FALSE
    if op in {"truthy", "falsy"}:
        flag = bool(actual)
        return Truth.TRUE if (flag if op == "truthy" else not flag) else Truth.FALSE
    raise RuleExpressionError(f"未知算子 {op!r}")


def _quantile(samples: list[tuple[float, float]], q: float) -> float | None:
    if not samples:
        return None
    values = sorted(value for _, value in samples)
    if len(values) == 1:
        return values[0]
    position = (len(values) - 1) * min(max(q, 0.0), 100.0) / 100.0
    low = int(position)
    high = min(low + 1, len(values) - 1)
    weight = position - low
    return values[low] * (1 - weight) + values[high] * weight


def _aggregate(node: dict, value: Any) -> tuple[Truth, Any]:
    """返回 (聚合后比较结果, 聚合值)；无法聚合时返回 (UNKNOWN, None)。"""
    agg = node["agg"]
    op, expected = node.get("op"), node.get("value")
    rows = _samples(value)

    if agg == "consecutive":
        need = int(node.get("n", 1))
        if not rows or len(rows) < need:
            return Truth.UNKNOWN, None
        window = rows[-need:]
        results = [_compare(op, sample, expected) for _, sample in window]
        if any(result is Truth.FALSE for result in results):
            return Truth.FALSE, None
        if any(result is Truth.UNKNOWN for result in results):
            return Truth.UNKNOWN, None
        return Truth.TRUE, None

    if agg == "pct":
        if not rows:
            return Truth.UNKNOWN, None
        computed = _quantile(rows, float(node.get("q", 95)))
        return _compare(op, computed, expected), computed

    if agg in {"rate", "delta"}:
        if not rows or len(rows) < 2:
            return Truth.UNKNOWN, None
        first_t, first_v = rows[0]
        last_t, last_v = rows[-1]
        if agg == "delta":
            computed = last_v - first_v
        else:
            span = last_t - first_t
            computed = None if span <= 0 else (last_v - first_v) / span
        return _compare(op, computed, expected), computed

    if agg == "count":
        if not rows:
            return Truth.UNKNOWN, None
        matched = sum(1 for _, sample in rows if _compare(op, sample, expected) is Truth.TRUE)
        minimum = node.get("min", 1)
        return Truth.TRUE if matched >= minimum else Truth.FALSE, matched

    if agg in {"max", "min", "mean", "last"}:
        if not rows:
            return Truth.UNKNOWN, None
        values = [sample for _, sample in rows]
        computed = {
            "max": max(values), "min": min(values),
            "mean": sum(values) / len(values), "last": values[-1],
        }[agg]
        return _compare(op, computed, expected), computed

    raise RuleExpressionError(f"未知聚合算子 {agg!r}")


def evaluate_expression(
    node: Any, snapshot: Snapshot,
) -> tuple[Truth, tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """返回 (真值, 使用字段, 证据编号, 缺失字段)。"""
    if not isinstance(node, dict):
        raise RuleExpressionError(f"表达式节点必须是对象: {node!r}")

    for key in ("all", "any"):
        if key in node:
            children = node[key]
            if not isinstance(children, list) or not children:
                raise RuleExpressionError(f"{key} 必须是非空列表")
            used: list[str] = []
            evidence: list[str] = []
            missing: list[str] = []
            results: list[Truth] = []
            for child in children:
                truth, child_used, child_evidence, child_missing = evaluate_expression(child, snapshot)
                results.append(truth)
                used.extend(child_used)
                evidence.extend(child_evidence)
                missing.extend(child_missing)
            if key == "all":
                truth = (Truth.FALSE if any(r is Truth.FALSE for r in results)
                         else Truth.UNKNOWN if any(r is Truth.UNKNOWN for r in results)
                         else Truth.TRUE)
            else:
                truth = (Truth.TRUE if any(r is Truth.TRUE for r in results)
                         else Truth.UNKNOWN if any(r is Truth.UNKNOWN for r in results)
                         else Truth.FALSE)
            return truth, tuple(dict.fromkeys(used)), tuple(dict.fromkeys(evidence)), tuple(dict.fromkeys(missing))

    if "not" in node:
        truth, used, evidence, missing = evaluate_expression(node["not"], snapshot)
        flipped = {Truth.TRUE: Truth.FALSE, Truth.FALSE: Truth.TRUE}.get(truth, Truth.UNKNOWN)
        return flipped, used, evidence, missing

    field_name = node.get("field")
    if not isinstance(field_name, str) or not field_name:
        raise RuleExpressionError(f"表达式缺少 field: {node!r}")

    fact: Fact | None = snapshot.get(field_name)
    if fact is None or fact.missing:
        return Truth.UNKNOWN, (field_name,), (), (field_name,)

    value = fact.value
    if "agg" in node:
        agg = node["agg"]
        if agg not in _AGG_OPS:
            raise RuleExpressionError(f"未知聚合算子 {agg!r}")
        truth, _ = _aggregate(node, value)
        # 原始序列也算作使用该字段，报告里要能回溯到证据
        return truth, (field_name,), fact.evidence_ids, ()

    op = node.get("op", "exists" if "value" not in node else "")
    if not op:
        raise RuleExpressionError(f"表达式缺少 op: {node!r}")
    return _compare(op, value, node.get("value")), (field_name,), fact.evidence_ids, ()


def evaluate_rule(rule: Rule, snapshot: Snapshot) -> RuleHit:
    truth, used, evidence, missing = evaluate_expression(rule.expression, snapshot)
    observed = None
    sources: list[str] = []
    for name in used:
        fact = snapshot.get(name)
        if fact is None:
            continue
        if fact.source and fact.source not in sources:
            sources.append(fact.source)
        if fact.observed_at:
            if observed is None or fact.observed_at < observed:
                observed = fact.observed_at
    return RuleHit(rule=rule, truth=truth, used=used, evidence_ids=evidence,
                   missing=missing, observed_at=observed, sources=tuple(sources))


def diagnose(snapshot: Snapshot, rules: Iterable[Rule]) -> RuleDiagnosis:
    """求值全部规则并按规格第 18 节消解冲突。"""
    hits: list[RuleHit] = []
    unknowns: list[RuleHit] = []
    for rule in rules:
        hit = evaluate_rule(rule, snapshot)
        if hit.truth is Truth.UNKNOWN:
            unknowns.append(hit)
        elif hit.hit:
            hits.append(hit)

    hits.sort(key=lambda hit: (-hit.rule.level_priority, hit.observed_at or "~", hit.rule.id))
    findings: list[FaultFinding] = []
    primary = hits[0] if hits else None
    for index, hit in enumerate(hits):
        rule = hit.rule
        if index == 0:
            role = ROLE_PRIMARY
        elif (primary is not None and primary.rule.section == "app"
              and rule.section in {"host", "network", "middleware", "storage", "cloud", "hardware"}
              and rule.level != "D"):
            # 应用层已有直接证据时，底层资源异常降级为症状，不再并列根因
            role = ROLE_SYMPTOM
        elif rule.level == "D":
            role = ROLE_SECONDARY
        else:
            role = ROLE_CANDIDATE
        findings.append(FaultFinding(
            fault_type_id=rule.id,
            name=rule.name,
            section=rule.section,
            level=rule.level,
            role=role,
            conclusion=rule.conclusion or f"{rule.name}（{rule.section} 层，{rule.level} 级证据）",
            evidence_ids=hit.evidence_ids,
            fields=hit.used,
            observed_at=hit.observed_at,
            sources=hit.sources,
        ))

    missing_fields = tuple(sorted({
        name for hit in unknowns for name in hit.missing
    }))
    return RuleDiagnosis(findings=findings, hits=hits, unknowns=unknowns,
                         missing_fields=missing_fields)


def summary_markdown(diagnosis: RuleDiagnosis, limit: int = 8) -> str:
    """把定位结果渲染成报告小节；无命中且无缺失时返回空串。"""
    if not diagnosis.findings and not diagnosis.unknowns:
        return ""
    lines: list[str] = []
    if diagnosis.findings:
        lines.append("## 故障类型定位")
        lines.append("> 按台账判定表达式求值；D 级为直接事实，I 级仅作候选，不参与确认。")
        for finding in diagnosis.findings[:limit]:
            if finding.evidence_ids:
                evidence = "，证据 " + "、".join(f"[{item}]" for item in finding.evidence_ids)
            elif finding.sources:
                evidence = "，来源 " + "、".join(finding.sources) + "（直采，未落盘为证据编号）"
            else:
                evidence = ""
            role_text = {
                ROLE_PRIMARY: "主定位", ROLE_SECONDARY: "并存",
                ROLE_SYMPTOM: "症状", ROLE_CANDIDATE: "候选",
            }.get(finding.role, finding.role)
            lines.append(f"- **{finding.fault_type_id} {finding.name}**"
                         f"（{finding.level} 级，{role_text}）——{finding.conclusion}{evidence}")
    if diagnosis.unknowns:
        missing = "、".join(diagnosis.missing_fields[:6]) or "关键字段"
        lines.append(f"\n> 另有 {len(diagnosis.unknowns)} 类故障因缺少字段未判定（{missing} 等），"
                     f"不按“不存在”处理。")
    return "\n".join(lines) + "\n\n"
