# -*- coding: utf-8 -*-
"""P2 回归测试：规则裁判的类别判别力（防"外部依赖吸铁石"偏置回归）。

背景（2026-10-12 根因诊断）：
  命中率低的主因是 executor 的 LLM 转述稀释关键词，而非裁判本身。
  本测试锁定"裁判层"这条基线：**只要喂原始日志，裁判必须按类别正确判别**，
  防止未来改动把裁判改出系统性偏置（例如把所有类别都判成外部依赖故障）。

设计：
  - 用 blind_fault_gen 生成每类场景（force_root 固定，含真实鉴别关键词）；
  - 直接调 EvidenceJudge().judge()（纯规则裁判，无 LLM）；
  - 断言 top 假设 == ground_truth。

若某类失败 → 说明该类别的 expected_findings 关键词被改坏 / 被别的类别压过。
"""
from __future__ import annotations

import json

import pytest

from scripts.blind_fault_gen import ROOT_CAUSE_NAMES, gen_scenario
from src.agent.aiops.core.evidence_judge import EvidenceJudge
from src.agent.aiops.strategies.dynamic_classification import _DEFAULT_HYPOTHESES

# 每类取 1~2 个固定种子（保证可复现）
CASES = [
    (101, 1, "net"), (606, 2, "net"),
    (202, 2, "infra"), (707, 1, "infra"),
    (303, 1, "dep"), (1111, 1, "middleware"), (1212, 2, "middleware"),
    (404, 2, "config"),
    (505, 1, "app"), (808, 2, "app"),
    (909, 1, "container"),
    (1010, 2, "api"),
]


def _rule_top(observation: str) -> tuple[str, float]:
    """用纯规则裁判算 top 假设（support 加分，contradict 减分）。"""
    judge = EvidenceJudge()
    score = {h.name: 0.0 for h in _DEFAULT_HYPOTHESES}
    for h in _DEFAULT_HYPOTHESES:
        for ev in judge.judge([h], observation, 0, "regression"):
            if ev.relation == "support":
                score[h.name] += ev.strength
            elif ev.relation == "contradict":
                score[h.name] -= ev.strength
    top = max(score, key=score.get)
    return top, score[top]


@pytest.mark.parametrize("seed,difficulty,root", CASES)
def test_rule_judge_identifies_raw_log_category(seed: int, difficulty: int, root: str) -> None:
    """原始日志喂规则裁判，top 假设必须等于场景 ground_truth。

    这是"裁判层判别力"的基线——原文未被转述稀释时必须 100% 命中。
    """
    sc = gen_scenario(seed, difficulty, force_root=root)
    observation = "\n".join(
        f"[{line['level']}] {line['message']}" for line in sc["scenario"]["logs"]
    )
    top, _ = _rule_top(observation)
    assert top == sc["ground_truth"], (
        f"场景 {seed}-{root}: 期望 {sc['ground_truth']}，规则裁判给出 {top}。"
        f"裁判层判别力回归（可能是某类 expected_findings 被改坏，或关键词被其他类压过）。"
    )


def test_judge_not_biased_to_external_dependency() -> None:
    """"外部依赖吸铁石"防回归：非依赖类场景不得被统一判成外部依赖故障。

    这是 2026-10-12 诊断发现的偏置形态（12 场景 11 个答外部依赖）。
    这里用原始日志（无转述稀释）验证裁判层不存在该偏置。
    """
    non_dep_roots = ["net", "infra", "app", "config", "container", "api"]
    misjudged = []
    for seed, diff, root in CASES:
        if root in non_dep_roots:
            sc = gen_scenario(seed, diff, force_root=root)
            observation = "\n".join(
                f"[{line['level']}] {line['message']}" for line in sc["scenario"]["logs"]
            )
            top, _ = _rule_top(observation)
            if top == "外部依赖故障" and sc["ground_truth"] != "外部依赖故障":
                misjudged.append(f"{seed}-{root}")
    assert not misjudged, (
        f"以下非依赖类场景被规则裁判误判为『外部依赖故障』: {misjudged}。"
        f"裁判层出现系统性偏置，需检查 expected_findings 关键词权重。"
    )


# ── 真实后端原文回归（2026-12-12 规模验证）─────────────────────────
# 12 个服务的真实 ES 日志暴露了"中文关键词表 + 英文原文"的缺口：依赖侧的
# HikariPool/锁等待/慢查询、接口侧的 Envoy 5xx 原文都没有对应模式，导致
# payment 判不出依赖、api-gateway 被单个 `503` 判成依赖故障。
# 这里按**同一批真实原文**锁定裁判判别力（JSON 结构与 search_log 返回一致）。
_ENGLISH_CASES = [
    ("外部依赖故障",
     [("ERROR", "HikariPool-1 - Connection is not available, request timed out after 30000ms"),
      ("ERROR", "Lock wait timeout exceeded; try restarting transaction"),
      ("WARN", "slow query detected: select * from t_order_pay took 8.3s")]),
    ("服务接口异常",
     [("ERROR", "upstream connect error or disconnect/reset before headers"),
      ("ERROR", "HTTP 503 for GET /v1/orders (upstream api-gateway -> order-service)")]),
    ("应用层异常",
     [("ERROR", 'java.lang.NullPointerException: Cannot invoke "String.length()" because "keyword" is null'),
      ("ERROR", "at com.example.search.SearchIndex.query(SearchIndex.java:142)"),
      ("WARN", "GC pause 1.2s")]),
    ("应用层异常",
     [("ERROR", "java.util.concurrent.RejectedExecutionException: Task rejected from ThreadPoolExecutor"),
      ("ERROR", "deadlock detected while building report")]),
]


def _json_logs(lines: list[tuple[str, str]]) -> str:
    """按 search_log 的真实返回结构拼观测文本。"""
    return json.dumps({
        "query": "level:ERROR",
        "total": len(lines),
        "logs": [{"timestamp": "2026-12-12T00:00:00Z", "level": lv, "message": msg}
                 for lv, msg in lines],
        "took_ms": 1,
        "data_source": "elasticsearch",
    }, ensure_ascii=False)


def _evidence(observation: str) -> dict[str, list]:
    """返回 假设名称 → 非 neutral 证据列表。"""
    judge = EvidenceJudge()
    out: dict[str, list] = {}
    for h in _DEFAULT_HYPOTHESES:
        hits = [ev for ev in judge.judge([h], observation, 0, "regression")
                if ev.relation != "neutral"]
        out[h.name] = hits
    return out


@pytest.mark.parametrize("expected,lines", _ENGLISH_CASES)
def test_english_raw_logs_identified(expected: str, lines: list[tuple[str, str]]) -> None:
    """英文原文日志必须判到对应类别（中文关键词表不能只认中文）。"""
    top, _ = _rule_top(_json_logs(lines))
    assert top == expected, (
        f"英文原文 {[msg for _, msg in lines]} 期望 {expected}，规则裁判给出 {top}。"
        f"检查该类的英文实证症状(expected_findings)是否缺失。"
    )


def test_interface_503_not_taken_by_dependency_layer() -> None:
    """`503 + upstream` 属接口层：不能被裸 `503` 判成外部依赖故障。

    真实 api-gateway 日志 `upstream api-gateway -> order-service` 曾命中依赖假设的
    `upstream api`，把"网关转发给谁"读成"依赖不可用"（规模验证 85% 误判）。
    """
    evs = _evidence(_json_logs([
        ("ERROR", "upstream connect error or disconnect/reset before headers"),
        ("ERROR", "HTTP 503 for GET /v1/orders (upstream api-gateway -> order-service)"),
    ]))
    api = [ev for ev in evs["服务接口异常"] if ev.relation == "support"]
    dep = [ev for ev in evs["外部依赖故障"] if ev.relation == "support"]
    assert api, "接口层日志必须给出服务接口异常的支持证据"
    assert max(ev.specificity for ev in api) == 1.0
    # 依赖侧只剩裸 `503` 这一泛词命中（0.45），不得持有高特异性证据
    assert not [ev for ev in dep if ev.specificity >= 0.8], (
        f"依赖假设仍拿到高特异性证据: {[(ev.description, ev.specificity) for ev in dep]}"
    )
    assert sum(ev.strength for ev in api) > sum(ev.strength for ev in dep)


def test_gc_pause_does_not_contradict_app_layer_with_exception() -> None:
    """有 ERROR 级异常主治时，"GC pause" 是次生症状，不再抵消应用层证据。"""
    evs = _evidence(_json_logs([
        ("ERROR", 'java.lang.NullPointerException: Cannot invoke "String.length()"'),
        ("WARN", "GC pause 1.2s"),
    ]))
    assert not [ev for ev in evs["应用层异常"] if ev.relation == "contradict"], (
        "NPE 主治存在时 gc pause 不应判成应用层的矛盾证据"
    )
    app_support = sum(ev.strength for ev in evs["应用层异常"] if ev.relation == "support")
    infra_support = sum(ev.strength for ev in evs["基础设施/资源瓶颈"] if ev.relation == "support")
    assert app_support > infra_support


def test_gc_pause_alone_still_contradicts_app_layer() -> None:
    """没有应用层主治时，"GC pause" 仍要作为应用层的矛盾证据（707 保护）。"""
    evs = _evidence(_json_logs([
        ("ERROR", "GC pause lengthening, application threads blocked on allocation"),
        ("ERROR", "worker pool saturated, incoming tasks queuing up"),
    ]))
    assert [ev for ev in evs["应用层异常"] if ev.relation == "contradict"], (
        "纯资源瓶颈观测里 gc pause 必须继续排除应用层"
    )


def test_info_noise_suppressed_when_error_primary() -> None:
    """同一批日志里 ERROR 主治 > INFO 干扰：INFO 干扰的支持强度必须被压低。"""
    evs = _evidence(_json_logs([
        ("ERROR", "java.lang.NullPointerException: Cannot invoke \"String.length()\""),
        ("INFO", "worker pool saturated, incoming tasks queuing up"),
    ]))
    app_support = sum(ev.strength for ev in evs["应用层异常"] if ev.relation == "support")
    infra_support = sum(ev.strength for ev in evs["基础设施/资源瓶颈"] if ev.relation == "support")
    assert app_support > infra_support
    assert infra_support <= 0.3, f"INFO 干扰未被压制: {infra_support}"


def test_hypothesis_space_covers_all_ground_truth() -> None:
    """假设空间必须完整覆盖评测的全部 ground_truth 类别（防未来漂移）。

    2026-10-12 复检结论：系统假设空间 7 类，完整覆盖 8 个 ground_truth 标签——
    middleware 与 dep 都映射"外部依赖故障"是生成器与策略双方约定的设计映射，
    不构成结构性失分（此前"6 类 vs 8 类"的判断已更正为误读）。
    """
    space = {h.name for h in _DEFAULT_HYPOTHESES}
    missing = sorted(set(ROOT_CAUSE_NAMES.values()) - space)
    assert not missing, f"假设空间未覆盖以下 ground_truth 类别: {missing}"
