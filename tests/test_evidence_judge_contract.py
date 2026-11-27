"""证据批次必须完整且一一对应；不调用真实模型。"""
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


@pytest.mark.asyncio
async def test_experiment_label_cannot_replace_semantic_verdicts():
    judge = EvidenceJudge(llm=FakeStructuredLLM([verdict('net'), verdict('app', 'support')]))
    result = await judge.judge_async(fault_hypotheses(), 'chaos演练：NullPointerException导致线程池故障')
    assert {ev.target_hypothesis_id for ev in result if ev.relation == 'support'} == {'app'}
    assert all(ev.description.startswith('[LLM]') for ev in result)
