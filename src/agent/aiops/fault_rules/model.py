"""故障类型规则引擎的数据模型。

把 docs/fault-taxonomy-fields-20261211.md 的判定表达式落成可配置规则，约束三条：

- 规则只声明字段与算子，不执行任意代码；
- 任一关键字段缺失一律返回 UNKNOWN，不得当作 FALSE（规格第 18 节第 7 条）；
- 命中产出带台账故障 ID 与证据编号的定位，供报告与前端引用。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable


class Truth(str, Enum):
    """三值判定：缺失数据既不是成立，也不是不成立。"""

    TRUE = "true"
    FALSE = "false"
    UNKNOWN = "unknown"


# 证据等级优先级：D 直接事实 > I 间接线索 > M 带外/人工
LEVEL_PRIORITY = {"D": 3, "I": 2, "M": 1}

ROLE_PRIMARY = "primary"
ROLE_SECONDARY = "secondary"
ROLE_SYMPTOM = "symptom"
ROLE_CANDIDATE = "candidate"


@dataclass(frozen=True)
class Fact:
    """单个字段的观测结果。

    value 支持两种形态：
    - 标量：数值 / 布尔 / 字符串 / 字典 / 列表；
    - 序列：{"samples": [[epoch_seconds, value], ...]}，供 consecutive/pct/rate 等聚合算子使用。
    """

    field: str
    value: Any = None
    evidence_ids: tuple[str, ...] = ()
    observed_at: str | None = None
    source: str = ""

    @property
    def missing(self) -> bool:
        return self.value is None


@dataclass
class Snapshot:
    """一次判定可用的全部字段。同一字段以更晚的观测为准。"""

    facts: dict[str, Fact] = field(default_factory=dict)

    def add(self, fact: Fact) -> None:
        current = self.facts.get(fact.field)
        if current is not None and fact.missing:
            return
        if current is not None and current.observed_at and fact.observed_at:
            if fact.observed_at < current.observed_at:
                return
        self.facts[fact.field] = fact

    def extend(self, facts: Iterable[Fact]) -> "Snapshot":
        for fact in facts:
            self.add(fact)
        return self

    def merge(self, other: "Snapshot") -> "Snapshot":
        return self.extend(other.facts.values())

    def get(self, name: str) -> Fact | None:
        return self.facts.get(name)

    def value(self, name: str) -> Any:
        fact = self.facts.get(name)
        return None if fact is None else fact.value

    def has(self, name: str) -> bool:
        fact = self.facts.get(name)
        return fact is not None and not fact.missing

    def missing_fields(self) -> tuple[str, ...]:
        return tuple(sorted(name for name, fact in self.facts.items() if fact.missing))


@dataclass(frozen=True)
class Rule:
    """一条故障类型的判定规则，ID 与台账（249 条）完全一致。"""

    id: str
    name: str
    section: str
    level: str
    expression: dict
    requires: tuple[str, ...] = ()
    note: str = ""
    conclusion: str = ""

    @property
    def level_priority(self) -> int:
        return LEVEL_PRIORITY.get(self.level, 0)


@dataclass
class RuleHit:
    """规则求值结果，含用到的字段与证据编号，便于逐条回溯。"""

    rule: Rule
    truth: Truth
    used: tuple[str, ...] = ()
    evidence_ids: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    observed_at: str | None = None
    sources: tuple[str, ...] = ()

    @property
    def hit(self) -> bool:
        return self.truth is Truth.TRUE


@dataclass
class FaultFinding:
    """可写进报告的故障定位（本轮验收口径：定位到故障类型即可）。"""

    fault_type_id: str
    name: str
    section: str
    level: str
    role: str
    conclusion: str
    evidence_ids: tuple[str, ...] = ()
    fields: tuple[str, ...] = ()
    observed_at: str | None = None
    sources: tuple[str, ...] = ()

    def as_dict(self) -> dict:
        return {
            "fault_type_id": self.fault_type_id,
            "name": self.name,
            "section": self.section,
            "level": self.level,
            "role": self.role,
            "conclusion": self.conclusion,
            "evidence_ids": list(self.evidence_ids),
            "fields": list(self.fields),
            "observed_at": self.observed_at,
            "sources": list(self.sources),
        }


@dataclass
class RuleDiagnosis:
    """一轮规则判定结果。findings 只含命中项；unknowns 记录证据不足的规则。"""

    findings: list[FaultFinding] = field(default_factory=list)
    hits: list[RuleHit] = field(default_factory=list)
    unknowns: list[RuleHit] = field(default_factory=list)
    missing_fields: tuple[str, ...] = ()

    @property
    def primary(self) -> FaultFinding | None:
        for finding in self.findings:
            if finding.role == ROLE_PRIMARY:
                return finding
        return None

    @property
    def located(self) -> bool:
        return self.primary is not None

    def as_dict(self) -> dict:
        return {
            "version": 1,
            "kind": "localized_fault" if self.located else "unlocated",
            "primary": self.primary.as_dict() if self.primary else None,
            "findings": [finding.as_dict() for finding in self.findings],
            "unknown_count": len(self.unknowns),
            "unknown_ids": [hit.rule.id for hit in self.unknowns],
            "missing_fields": list(self.missing_fields),
        }
