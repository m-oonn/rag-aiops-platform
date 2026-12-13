"""候选原因排序与保留语义的回归测试。

覆盖 2026-12-12 的 P0 改造：
  1. 泛化症状词与具体组件/复合信号不再同权；
  2. 低概率但无反证的候选不被提前淘汰；
  3. 报告按证据质量展示前 3 候选，并说明彼此不互斥。
"""
from src.agent.aiops.core.evidence_judge import pattern_specificity
from src.agent.aiops.core.hypothesis import Evidence, Hypothesis, HypothesisManager
from src.agent.aiops.strategies.dynamic_classification import _local_respond


def _hypothesis(hid: str, name: str, probability: float = 0.2) -> Hypothesis:
    return Hypothesis(id=hid, name=name, description=name, probability=probability)


def _support(target: str, strength: float, specificity: float = 1.0) -> Evidence:
    return Evidence(
        source="test", target_hypothesis_id=target, relation="support",
        strength=strength, specificity=specificity, description="test support", step=1,
    )


def _contradict(target: str, strength: float) -> Evidence:
    return Evidence(
        source="test", target_hypothesis_id=target, relation="contradict",
        strength=strength, description="test contradict", step=1,
    )


def test_pattern_specificity_separates_generic_and_specific():
    assert pattern_specificity("503") == 0.45
    assert pattern_specificity("超时") == 0.45
    assert pattern_specificity("依赖") == 0.45
    assert pattern_specificity("database") == 1.0
    assert pattern_specificity("connection refused") == 1.0
    assert pattern_specificity("kubelet") == 1.0


def test_specific_support_outranks_generic_support():
    manager = HypothesisManager()
    manager.add_hypotheses([
        _hypothesis("generic", "泛词支持"),
        _hypothesis("specific", "具体支持"),
    ])
    manager.update_beliefs([
        _support("generic", 1.0, specificity=0.45),
        _support("specific", 1.0, specificity=1.0),
    ])

    # 特异性只作用于候选排序，不进入 log-odds：两条假设的信念概率相同，
    # 但具体证据应排在泛词证据前面。
    assert manager.rank_candidates(k=2)[0]["id"] == "specific"


def test_two_supported_causes_are_both_retained():
    manager = HypothesisManager()
    manager.add_hypotheses([
        _hypothesis("a", "原因 A"),
        _hypothesis("b", "原因 B"),
        _hypothesis("c", "原因 C"),
    ])
    manager.update_beliefs([
        _support("a", 0.9),
        _support("b", 0.8),
    ])

    rows = manager.rank_candidates(k=3)
    kept = {row["id"] for row in rows if row["retention"] == "retained"}
    assert {"a", "b"}.issubset(kept)
    assert all(manager.get_hypothesis(hid).status != "falsified" for hid in ("a", "b"))
    assert all(row["retention_reason"] for row in rows)


def test_strong_contradiction_still_falsifies():
    manager = HypothesisManager()
    manager.add_hypotheses([
        _hypothesis("target", "被强反证的原因"),
        _hypothesis("other", "获得支持的原因"),
        _hypothesis("neutral", "尚无证据的原因"),
    ])
    manager.update_beliefs([
        _contradict("target", 1.0),
        _support("other", 1.0),
    ])

    target = manager.get_hypothesis("target")
    assert target.probability < 0.05
    assert target.status == "falsified"
    assert "判定排除" in target.status_reason


def test_report_lists_top_candidates_with_reasons_and_non_exclusive_note():
    hypothesis_space = [
        {
            "id": "a", "name": "原因 A", "probability": 0.78, "status": "active",
            "birth_step": 0, "falsified_step": None,
            "evidence_log": [
                {"relation": "support", "strength": 1.0, "specificity": 1.0, "step": 1},
            ],
        },
        {
            "id": "b", "name": "原因 B", "probability": 0.18, "status": "active",
            "birth_step": 0, "falsified_step": None,
            "evidence_log": [
                {"relation": "support", "strength": 0.6, "specificity": 1.0, "step": 2},
            ],
        },
        {
            "id": "c", "name": "原因 C", "probability": 0.04, "status": "active",
            "birth_step": 0, "falsified_step": None, "evidence_log": [],
        },
    ]

    result = _local_respond({"input": "测试输入", "past_steps": []}, hypothesis_space)
    report = result["response"]

    assert "彼此不互斥" in report
    assert "支持 1 / 反证 0" in report
    assert result["diagnosis"]["candidate_ranking"][0]["id"] == "a"
    assert all(row["retention_reason"] for row in result["diagnosis"]["candidate_ranking"])
    assert all("retention_reason" in row for row in result["diagnosis"]["alternatives"])
