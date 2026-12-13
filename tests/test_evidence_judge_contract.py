"""证据批次必须完整且一一对应；不调用真实模型。"""
import json

import pytest

from src.agent.aiops.core.evidence_judge import EvidenceJudge
from src.agent.aiops.core.hypothesis import Hypothesis


class FakeStructuredLLM:
    def __init__(self, verdicts):
        self.verdicts = verdicts

    def with_structured_output(self, schema, **kwargs):
        self.schema = schema
        return self

    async def ainvoke(self, messages):
        return self.schema.model_validate({"verdicts": self.verdicts})


def verdict(hid, relation="neutral"):
    return dict(target_hypothesis_id=hid, relation=relation, strength=0.6, reasoning="模型判定")


@pytest.mark.asyncio
@pytest.mark.parametrize("verdicts", [
    [verdict("a")],
    [verdict("a"), verdict("a")],
    [verdict("a"), verdict("unknown")],
    [verdict("a"), verdict("b", "supported")],
])
async def test_invalid_batch_falls_back_as_a_whole(verdicts):
    hypotheses = [Hypothesis(id="a", name="a", expected_findings=["timeout"]),
                  Hypothesis(id="b", name="b", expected_findings=["refused"])]
    judge = EvidenceJudge(llm=FakeStructuredLLM(verdicts))
    result = await judge.judge_async(hypotheses, "timeout refused", step=3, source="现场")
    assert {ev.target_hypothesis_id for ev in result} == {"a", "b"}
    assert all(ev.relation == "support" and not ev.description.startswith("[LLM]") for ev in result)
    assert all(ev.step == 3 and ev.source == "现场" for ev in result)


@pytest.mark.asyncio
async def test_complete_neutral_batch_remains_llm_result():
    judge = EvidenceJudge(llm=FakeStructuredLLM([verdict("b"), verdict("a")]))
    result = await judge.judge_async([Hypothesis(id="a", name="a"), Hypothesis(id="b", name="b")], "timeout")
    assert len(result) == 2
    assert all(ev.relation == "neutral" and ev.description.startswith("[LLM]") for ev in result)


def fault_hypotheses():
    return [Hypothesis(id='net', name='网络/连通性问题', expected_findings=['connection refused']),
            Hypothesis(id='app', name='应用层异常', expected_findings=['nullpointerexception'])]


@pytest.mark.parametrize('observation,expected', [
    ('chaos平台在线，故障注入功能未启用', set()),
    ('故障注入演练：应用出现NullPointerException', {'app'}),
    ('演练现场：connection refused', {'net'}),
])
def test_experiment_label_does_not_choose_a_fault_layer(observation, expected):
    result = EvidenceJudge().judge(fault_hypotheses(), observation)
    assert {ev.target_hypothesis_id for ev in result if ev.relation == 'support'} == expected


def test_json_info_distractor_downweighted_per_entry():
    """同一批 JSON 日志里，ERROR 主治不能把 INFO 干扰也抬到 1.0。"""
    text = json.dumps({"logs": [
        {"level": "ERROR", "message": "dial tcp: connection refused"},
        {"level": "INFO", "message": "worker pool saturated"},
    ]})
    hypotheses = [
        Hypothesis(id="net", name="网络/连通性问题", expected_findings=["dial tcp", "connection refused"]),
        Hypothesis(id="infra", name="基础设施/资源瓶颈", expected_findings=["worker pool"]),
    ]
    result = {ev.target_hypothesis_id: ev for ev in EvidenceJudge().judge(hypotheses, text)}
    assert result["net"].relation == "support" and result["net"].strength > result["infra"].strength
    assert result["infra"].strength < 0.6


def test_metric_whitelist_is_not_evidence():
    """指标查询的字段名/白名单是查询元数据，不能给基础设施假设投票。"""
    text = json.dumps({
        "data_source": "prometheus", "metric": "m.cpu.util",
        "statistics": {"mean": 2.0, "max": 2.4},
        "allowed_fields": ["m.fd.used_ratio", "m.disk.inode_used_ratio",
                           "m.mem.oom_kill_delta"],
    })
    hypothesis = Hypothesis(id="h_infra", name="基础设施/资源瓶颈",
                            expected_findings=["fd", "inode", "oom"])
    supports = [ev for ev in EvidenceJudge().judge([hypothesis], text)
                if ev.relation == "support"]
    assert supports == []


def test_numeric_metric_samples_do_not_match_keywords():
    """指标数值样本不能当文本证据：采样值 1.503 会被裸词 503 命中。"""
    text = json.dumps({
        "data_source": "prometheus", "metric": "m.cpu.util",
        "samples": [[1796975025, 1.503], [1796975035, 2.3]],
        "statistics": {"mean": 1.9, "max": 2.3},
    })
    hypothesis = Hypothesis(id="h_dep", name="外部依赖故障",
                            expected_findings=["503"])
    supports = [ev for ev in EvidenceJudge().judge([hypothesis], text)
                if ev.relation == "support"]
    assert supports == []


def test_distinct_specific_patterns_accumulate_with_decay():
    """1010 修复：同一步日志里的多个独立具体症状必须逐条累计，而不是压成一票。"""
    text = ("endpoint latency climbing, p99 exceeding SLO threshold; "
            "circuit breaker opened for checkout endpoint; fallback handler activated")
    hypothesis = Hypothesis(
        id="h_api", name="服务接口异常",
        expected_findings=["endpoint", "p99", "circuit breaker", "fallback"],
    )
    supports = [
        ev for ev in EvidenceJudge().judge([hypothesis], text) if ev.relation == "support"
    ]
    assert [round(ev.strength, 3) for ev in supports] == [1.0, 0.6, 0.36, 0.216]
    assert len({ev.pattern for ev in supports if ev.pattern}) == 3


def test_generic_patterns_do_not_accumulate():
    """泛词命中再多也只算基础一条，避免"谁都能命中"的词制造虚高置信度。"""
    hypothesis = Hypothesis(id="h_dep", name="外部依赖故障",
                            expected_findings=["api", "超时", "服务"])
    supports = [
        ev for ev in EvidenceJudge().judge([hypothesis], "api 超时，服务不可用")
        if ev.relation == "support"
    ]
    assert len(supports) == 1


@pytest.mark.asyncio
async def test_experiment_label_cannot_replace_semantic_verdicts():
    judge = EvidenceJudge(llm=FakeStructuredLLM([verdict('net'), verdict('app', 'support')]))
    result = await judge.judge_async(fault_hypotheses(), 'chaos演练：NullPointerException导致线程池故障')
    assert {ev.target_hypothesis_id for ev in result if ev.relation == 'support'} == {'app'}
    assert all(ev.description.startswith('[LLM]') for ev in result)
