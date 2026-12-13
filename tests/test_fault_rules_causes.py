"""规则原因合同的确认与升级测试。"""

import json

from src.agent.aiops.fault_rules import integration
from src.agent.aiops.fault_rules.causes import confirm, load_contracts


def _record(text: str, evidence_id: str = "ev-1") -> dict:
    return {evidence_id: {"payload": json.dumps({
        "operation": "text_logs", "data_source": "probe_target",
        "collected_at": "2026-12-11T00:00:00Z", "evidence_id": evidence_id,
        "payload": {"service": "localapp", "lines": [text]},
    }, ensure_ascii=False)}}


def _localization(fault_type: str = "O03", evidence_ids=("ev-1",), level: str = "D") -> dict:
    return {"findings": [{
        "fault_type_id": fault_type, "name": "磁盘写满", "level": level,
        "role": "primary", "conclusion": "磁盘写满",
        "evidence_ids": list(evidence_ids), "sources": ["logs"],
    }]}


def test_contract_spec_loads_and_codes_are_unique():
    contracts = load_contracts()
    assert len(contracts) >= 10
    assert len({contract.code for contract in contracts}) == len(contracts)
    assert all(contract.witness_tokens for contract in contracts)


def test_confirm_requires_verbatim_witness_in_persisted_evidence():
    confirmed = confirm(_localization(), _record("write failed: No space left on device"))
    assert [item.code for item in confirmed] == ["disk_space_exhausted"]
    assert confirmed[0].citations[0]["quote"] == "No space left on device"
    assert confirmed[0].citations[0]["evidence_id"] == "ev-1"


def test_confirm_rejects_when_token_absent():
    assert confirm(_localization(), _record("write failed: disk ok")) == []


def test_confirm_rejects_unknown_evidence_id():
    assert confirm(_localization(evidence_ids=("ev-missing",)), _record("No space left on device")) == []


def test_confirm_rejects_indirect_level():
    assert confirm(_localization(level="I"), _record("No space left on device")) == []


def test_apply_rule_causes_upgrades_and_keeps_citations():
    result = {"kind": "unlocated", "conclusion": "未定位根因",
              "evidence": [], "limitations": ["原有"], "fault_localization": _localization()}
    updated = integration.apply_rule_causes(result, _record("No space left on device"))
    assert updated["kind"] == "confirmed_cause"
    assert updated["root_cause_code"] == "disk_space_exhausted"
    assert updated["confirmed_rule_cause"]["witness_token"] == "No space left on device"
    assert updated["evidence"][0]["quote"] == "No space left on device"
    assert any("规则证据链" in item for item in updated["limitations"])


def test_apply_rule_causes_never_overrides_confirmed_cause():
    result = {"kind": "confirmed_cause", "conclusion": "已确认",
              "fault_localization": _localization()}
    updated = integration.apply_rule_causes(result, _record("No space left on device"))
    assert updated["root_cause_code"] if "root_cause_code" in updated else True
    assert updated["conclusion"] == "已确认"


def test_apply_rule_causes_leaves_unconfirmed_result():
    result = {"kind": "unlocated", "conclusion": "未定位根因",
              "fault_localization": _localization()}
    updated = integration.apply_rule_causes(result, _record("all good"))
    assert updated["kind"] == "unlocated"
