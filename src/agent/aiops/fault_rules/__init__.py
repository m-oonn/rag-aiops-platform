"""故障类型规则引擎。

对外只暴露四件事：
- load_packs(): 读取 YAML 规则包（每条规则绑定一个台账故障 ID）；
- build_snapshot(): 把探测证据、日志文本、指标、容器状态映射成字段；
- diagnose(): 求值并提供主定位 / 并存 / 症状 / 候选的分层结果；
- summary_markdown(): 渲染成报告小节。

它与现有假设空间（关键词 + softmax 概率）并行：假设回答"往哪查"，
规则回答"这一段证据是否足以定位到某个具体故障类型"。
"""

from src.agent.aiops.fault_rules.adapters import (
    build_snapshot,
    facts_from_docker,
    facts_from_metrics,
    facts_from_records,
    facts_from_texts,
)
from src.agent.aiops.fault_rules.engine import (
    RuleExpressionError,
    diagnose,
    evaluate_expression,
    evaluate_rule,
    summary_markdown,
)
from src.agent.aiops.fault_rules.model import (
    Fact,
    FaultFinding,
    Rule,
    RuleDiagnosis,
    RuleHit,
    Snapshot,
    Truth,
)
from src.agent.aiops.fault_rules.pack import describe, load_pack, load_packs

__all__ = [
    "Fact", "FaultFinding", "Rule", "RuleDiagnosis", "RuleHit", "Snapshot", "Truth",
    "RuleExpressionError", "build_snapshot", "describe", "diagnose",
    "evaluate_expression", "evaluate_rule", "facts_from_docker", "facts_from_metrics",
    "facts_from_records", "facts_from_texts", "load_pack", "load_packs",
    "summary_markdown",
]
