"""规则命中接入结论层级：只允许"有可核对证据的 D 级命中"把未定位升级为已定位。"""

from src.agent.aiops.fault_rules.integration import apply_rule_localization

LOCALIZATION = {
    "findings": [{
        "fault_type_id": "O07", "name": "进程崩溃 / 服务停止",
        "level": "D", "role": "primary",
        "conclusion": "登记服务处于停止态", "evidence_ids": ["ev-1"],
    }],
}


def test_traceable_d_hit_upgrades_unlocated():
    result = {"kind": "unlocated", "conclusion": "未定位根因",
              "fault_localization": LOCALIZATION}
    updated = apply_rule_localization(result, {"ev-1": {"payload": "{}"}})
    assert updated["kind"] == "localized_fault"
    assert "O07" in updated["conclusion"]
    assert updated["localization_source"] == "rules"
    assert updated["localized_fault_type"]["evidence_ids"] == ["ev-1"]


def test_direct_collected_hit_without_evidence_id_does_not_upgrade():
    direct = {"findings": [{**LOCALIZATION["findings"][0], "evidence_ids": []}]}
    result = {"kind": "unlocated", "conclusion": "未定位根因", "fault_localization": direct}
    assert apply_rule_localization(result, {})["kind"] == "unlocated"


def test_hit_with_unknown_evidence_id_does_not_upgrade():
    result = {"kind": "unlocated", "conclusion": "未定位根因",
              "fault_localization": LOCALIZATION}
    assert apply_rule_localization(result, {"other": {}})["kind"] == "unlocated"


def test_indirect_hit_does_not_upgrade():
    indirect = {"findings": [{**LOCALIZATION["findings"][0], "level": "I"}]}
    result = {"kind": "unlocated", "conclusion": "未定位根因", "fault_localization": indirect}
    assert apply_rule_localization(result, {"ev-1": {}})["kind"] == "unlocated"


def test_confirmed_cause_is_never_overwritten():
    result = {"kind": "confirmed_cause", "conclusion": "配置值被拒绝",
              "fault_localization": LOCALIZATION}
    assert apply_rule_localization(result, {"ev-1": {}})["kind"] == "confirmed_cause"
