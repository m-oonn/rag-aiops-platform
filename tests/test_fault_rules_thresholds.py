"""阈值占位符：解析、缺失报错、规则加载后取值正确。"""

import pytest

from src.agent.aiops.fault_rules import load_packs
from src.agent.aiops.fault_rules.thresholds import ThresholdError, load_thresholds, resolve


def test_thresholds_load_with_references():
    values = load_thresholds()
    assert values["lock_wait"] == 5
    assert values["mq_lag_static"] == 5000
    assert values["io_await"] == 50


def test_unknown_placeholder_raises():
    with pytest.raises(ThresholdError):
        resolve({"value": "${TH.not_defined}"}, {"io_await": 50})


def test_rules_use_resolved_threshold_values():
    rules = {rule.id: rule for rule in load_packs()}
    # O05：io_await 阈值来自 thresholds.yaml，类型必须是数值而不是占位符字符串
    o05 = rules["O05"].expression
    assert o05["all"][0]["value"] == 50
    # M24：积压与静态阈值分别解析
    m24 = rules["M24"].expression
    assert m24["any"][0]["all"][0]["value"] == 1000
    assert m24["any"][0]["all"][1]["field"] == "x.mq.lag_growth_rate"
    assert rules["M03"].expression["any"][0]["value"] == 5


def test_all_rules_still_load_after_threshold_refactor():
    assert len(load_packs()) == 249
