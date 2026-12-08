# -*- coding: utf-8 -*-
"""P1 回归测试：证据裁判的观测文本来源切换 + 输入去诱导。

锁定：
  1. ENABLE_RAW_EVIDENCE_FOR_JUDGE 关闭时，裁判只吃转述文本（旧行为）；
  2. 开启时，裁判吃到"原始返回 + 转述补充"的拼接文本；
  3. USER_REPORT 的盲测文案不再泄漏机制/部件名（去诱导）。
"""
from __future__ import annotations

import asyncio

import pytest

from src.agent.aiops.core.hypothesis import Hypothesis
from src.agent.aiops.strategies.dynamic_classification import DynamicClassificationStrategy
from src.settings import settings


class _RecordingJudge:
    """记录 judge_async 收到的 observation，供断言切换是否生效。"""

    def __init__(self) -> None:
        self.seen: list[str] = []

    async def judge_async(self, hypotheses, observation, step=0, source="executor"):
        self.seen.append(observation)
        from src.agent.aiops.core.hypothesis import Evidence

        return [
            Evidence(
                source=source,
                target_hypothesis_id=hypotheses[0].id,
                relation="neutral",
                strength=0.0,
                description="test",
                step=step,
            )
        ]


def _make_state() -> dict:
    return {
        "input": "服务异常",
        "plan": ["验证 网络/连通性问题"],
        "past_steps": [("查日志", "LLM 转述: 依赖调用超时")],
        "raw_evidence": [("查日志", "dial tcp 10.0.4.55:443 handshake stalled")],
    }


def test_judge_uses_transcript_when_switch_off(monkeypatch) -> None:
    j = _RecordingJudge()
    strat = DynamicClassificationStrategy(judge=j)
    monkeypatch.setattr(settings, "ENABLE_RAW_EVIDENCE_FOR_JUDGE", False)
    monkeypatch.setattr(strat, "_init_hypotheses", lambda *a, **k: None)
    strat.manager.add_hypotheses([Hypothesis(id="h1", name="网络/连通性问题", probability=0.2)])

    asyncio.run(strat.decide(_make_state()))
    assert len(j.seen) == 1
    assert "dial tcp" not in j.seen[0]           # 关闭时不吃原文
    assert j.seen[0] == "LLM 转述: 依赖调用超时"


def test_judge_uses_raw_evidence_when_switch_on(monkeypatch) -> None:
    j = _RecordingJudge()
    strat = DynamicClassificationStrategy(judge=j)
    monkeypatch.setattr(settings, "ENABLE_RAW_EVIDENCE_FOR_JUDGE", True)
    monkeypatch.setattr(strat, "_init_hypotheses", lambda *a, **k: None)
    strat.manager.add_hypotheses([Hypothesis(id="h1", name="网络/连通性问题", probability=0.2)])

    asyncio.run(strat.decide(_make_state()))
    assert len(j.seen) == 1
    assert j.seen[0] == "dial tcp 10.0.4.55:443 handshake stalled"  # 只吃原文
    assert "LLM 转述" not in j.seen[0]                              # 摘要不得混入证据


def test_transcript_is_not_mixed_into_evidence(monkeypatch) -> None:
    """转述里的假设清单/待排查项不是现场观测，不能进裁判输入。

    round8 实测：原始返回干净，但 LLM 总结写了「线程池耗尽 / GC 停顿 / 5xx」，
    拼接进裁判后健康现场被判成应用层异常 70%。
    """
    j = _RecordingJudge()
    strat = DynamicClassificationStrategy(judge=j)
    monkeypatch.setattr(settings, "ENABLE_RAW_EVIDENCE_FOR_JUDGE", True)
    monkeypatch.setattr(strat, "_init_hypotheses", lambda *a, **k: None)
    strat.manager.add_hypotheses([Hypothesis(id="h1", name="应用层异常", probability=0.2)])
    state = {
        "input": "服务异常",
        "plan": ["检查端口"],
        "past_steps": [("检查端口", "进程可能卡死、线程池耗尽、GC 停顿、出现 5xx")],
        "raw_evidence": [("检查端口", '{"port": 6988, "open": true, "status": "healthy"}')],
    }

    asyncio.run(strat.decide(state))
    assert "线程池" not in j.seen[0]
    assert "5xx" not in j.seen[0]
    assert "healthy" in j.seen[0]


def test_missing_raw_does_not_borrow_other_step(monkeypatch):
    monkeypatch.setattr(settings, "ENABLE_RAW_EVIDENCE_FOR_JUDGE", True)
    judge = _RecordingJudge()
    strategy = DynamicClassificationStrategy(judge=judge)
    state = {"input": "服务异常", "plan": ["继续检查"],
             "past_steps": [("检查CPU", "CPU正常")],
             "raw_evidence": [("检查日志", "application crashed")]}
    asyncio.run(strategy.decide(state))
    assert judge.seen == ["CPU正常"]


def test_repeated_labels_use_corresponding_raw_occurrence(monkeypatch):
    monkeypatch.setattr(settings, "ENABLE_RAW_EVIDENCE_FOR_JUDGE", True)
    judge = _RecordingJudge()
    strategy = DynamicClassificationStrategy(judge=judge)
    state = {"input": "服务异常", "plan": ["继续检查"],
             "past_steps": [("检查日志", "首次"), ("检查日志", "复查")],
             "raw_evidence": [("检查日志", "first-raw"), ("检查日志", "second-raw")]}
    asyncio.run(strategy.decide(state))
    assert len(judge.seen) == 2
    assert "first-raw" in judge.seen[0] and "second-raw" not in judge.seen[0]
    assert "second-raw" in judge.seen[1]


def test_user_report_no_mechanism_leak() -> None:
    """盲测上报文案不得点名机制/部件（去诱导）。"""
    from scripts.blind_fault_gen import USER_REPORT

    forbidden = ["配置调整", "消息队列", "容器", "中间件", "缓存类", "依赖的下游"]
    for root, text in USER_REPORT.items():
        for kw in forbidden:
            assert kw not in text, f"USER_REPORT[{root}] 仍泄漏机制词 '{kw}': {text}"
