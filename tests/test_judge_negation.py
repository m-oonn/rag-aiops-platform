# -*- coding: utf-8 -*-
"""规则裁判的否定语境识别（2026-12-08）。

背景：真实页面复跑第 5 轮（thread web-844ed79e）在夹具完全健康（6988/6989 实测
HTTP 200）时给出「外部依赖故障 92.6%」。根因是规则裁判裸子串匹配——观测里
「HTTP 200，503 未复现」「与下游依赖不可用无关」被当成"观察到了 503 / 依赖不可用"，
反向证据变成了支持证据。

本测试锁定三件事：
  1. 明确否定（未复现/无关/已恢复）的命中不计为支持；
  2. 正向故障表述（依赖不可用/连接 database 失败）照旧支持，否定标记不能误伤；
  3. 否定只作用于同一分句，不跨标点污染后一个分句。
"""
from __future__ import annotations

import pytest

from src.agent.aiops.core.evidence_judge import EvidenceJudge
from src.agent.aiops.core.hypothesis import Hypothesis


def dependency_hypothesis() -> Hypothesis:
    return Hypothesis(
        id="h_dep",
        name="外部依赖故障",
        expected_findings=["database", "redis", "依赖不可用", "503", "unreachable"],
        contradictions=["依赖正常", "外部服务正常"],
    )


def supports(observation: str) -> bool:
    evidences = EvidenceJudge().judge([dependency_hypothesis()], observation)
    return any(ev.relation == "support" for ev in evidences)


@pytest.mark.parametrize(
    "observation",
    [
        "实际请求返回 HTTP 200，503 未复现",
        "入口报错与下游依赖不可用无关",
        "下游 6989 处于 LISTEN 状态，依赖不可用的情况未出现",
        "未观察到 unreachable",
        "database 依赖不可用已排除",
        "端口 6989 处于 LISTEN，HTTP 200 healthy",
    ],
)
def test_negated_hits_do_not_support(observation: str) -> None:
    assert not supports(observation), f"否定语境仍被判为支持：{observation}"


@pytest.mark.parametrize(
    "observation",
    [
        "连接 database 失败：dial tcp 10.0.0.5:3306: connection refused",
        "依赖不可用，上游接口持续 503",
        "redis 无法连接，连接池耗尽",
        "未发现异常，依赖不可用",
    ],
)
def test_affirmed_hits_still_support(observation: str) -> None:
    """否定标记不得误伤正向故障表述，也不得跨分句污染。"""
    assert supports(observation), f"正向证据被误判为不支持：{observation}"


def test_negation_does_not_cross_clause_boundary() -> None:
    """前一分句的否定不能压掉后一分句的正向命中。"""
    assert supports("503 未复现，但 database 连接失败")


def test_fallback_keywords_are_negation_aware() -> None:
    """未定义 expected_findings 时走的 fallback 关键词同样要过否定判断。"""
    judge = EvidenceJudge()
    h = Hypothesis(id="x", name="网络/连通性问题")
    evidences = judge.judge([h], "connection refused 未出现，网络正常")
    assert not any(ev.relation == "support" for ev in evidences)


# ── 枚举否定：并列短语共享同一个否定前缀（2026-12-08）────────────
# 第 7 次真实运行（default-3e45ec4c）在健康现场把
#   「未发现线程池耗尽、堆栈异常或请求超时」
# 读成 h_app 的 support 1.0：顿号 `、` 被当成分句边界，后半句脱离了
# 「未发现」的管辖范围。中文的并列项共享前缀否定，顿号不是分句边界。
ENUMERATED_NEGATIONS = [
    "未发现线程池耗尽、堆栈异常或请求超时",
    "健康检查结果：两个服务探测全部通过，未发现线程池耗尽、堆栈异常或请求超时。",
    "没有线程池耗尽、堆栈异常或请求超时",
    "未见 database、redis 或连接池异常",
]


@pytest.mark.parametrize("observation", ENUMERATED_NEGATIONS)
def test_enumerated_negation_covers_all_items(observation: str) -> None:
    """并列项共享否定前缀：`未发现 A、B 或 C` 里的 B、C 同样被否定。"""
    judge = EvidenceJudge()
    h = Hypothesis(
        id="h_app",
        name="应用层异常",
        expected_findings=["线程", "线程池", "堆栈", "请求超时", "死锁"],
        contradictions=["应用正常", "接口正常"],
    )
    evidences = judge.judge([h], observation)
    assert not any(ev.relation == "support" for ev in evidences), (
        f"枚举否定仍被判为支持：{observation}"
    )


def test_enumerated_negation_does_not_swallow_later_clause() -> None:
    """否定只覆盖并列项，不能越过逗号/转折词污染后面的真故障分句。"""
    judge = EvidenceJudge()
    h = Hypothesis(
        id="h_app",
        name="应用层异常",
        expected_findings=["线程池", "堆栈"],
        contradictions=["应用正常"],
    )
    # 转折词之后的真故障分句必须仍然构成支持：否定只覆盖它自己的并列串。
    evidences = judge.judge([h], "未发现堆栈异常、线程池正常，但线程池耗尽了")
    assert any(ev.relation == "support" for ev in evidences), "转折后的正向证据被误伤"
