"""规则包完整性校验：与台账 249 条、字段规格的证据等级逐条对齐。

这不是"规则能命中"的测试，而是"规则没有漏项、等级没有漂移"的结构测试：
台账里每一条故障都必须有一条规则可执行，等级与规格一致。
"""

import re
from pathlib import Path

import pytest

from src.agent.aiops.fault_rules import Fact, Snapshot, diagnose, load_packs

ROOT = Path(__file__).resolve().parents[1]
LEDGER = ROOT / "docs" / "fault-taxonomy-20261211.md"
SPEC = ROOT / "docs" / "fault-taxonomy-fields-20261211.md"
ID_ROW = re.compile(r"^\| ([A-Z]{1,3}\d{2}) \|", re.M)


def ledger_ids() -> set[str]:
    text = LEDGER.read_text(encoding="utf-8")
    return set(ID_ROW.findall(text))


def spec_levels() -> dict[str, str]:
    levels: dict[str, str] = {}
    for line in SPEC.read_text(encoding="utf-8").splitlines():
        match = ID_ROW.match(line)
        if not match:
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 5 or cells[-1] == "可得性":
            continue
        levels[match.group(1)] = cells[-2]
    return levels


def test_ledger_has_249_ids():
    assert len(ledger_ids()) == 249


def test_every_ledger_fault_has_a_rule():
    rules = load_packs()
    missing = ledger_ids() - {rule.id for rule in rules}
    assert not missing, f"台账中有 {len(missing)} 条没有规则: {sorted(missing)[:10]}"
    extra = {rule.id for rule in rules} - ledger_ids()
    assert not extra, f"规则包存在台账之外的 ID: {sorted(extra)}"


def test_rule_levels_match_field_spec():
    rules = {rule.id: rule for rule in load_packs()}
    expected = spec_levels()
    mismatched = {fault_id: (rules[fault_id].level, expected[fault_id])
                  for fault_id in rules if fault_id in expected
                  and rules[fault_id].level != expected[fault_id]}
    assert not mismatched, f"{len(mismatched)} 条证据等级与规格不一致: {mismatched}"


@pytest.mark.parametrize("facts, expected", [
    ({"o.smart.health": "failed"}, "H02"),
    ({"o.psu.state": "failed"}, "H07"),
    ({"o.env.water": 1}, "H08"),
    ({"x.storage.quota_used_ratio": 1.0,
      "l.evidence.text": "quota exceeded on write"}, "S05"),
    ({"x.backup.status": "failed"}, "S06"),
    ({"x.cloud_api.status": 429}, "C07"),
    ({"x.region.status": "outage"}, "C10"),
    ({"x.biz.dup_key_count": 3}, "D03"),
    ({"x.migrate.hash_mismatch": True}, "D10"),
    ({"x.auth.fail_count_5m": 80, "x.auth.distinct_user": 20}, "SEC02"),
    ({"x.image_scan.critical": 2}, "SEC09"),
    ({"x.log.ingest_rate": 0}, "OB03"),
    ({"x.topology.has_cycle": True}, "AR11"),
    ({"x.biz.reconcile_diff": 5}, "BIZ05"),
    ({"x.doc.coverage": 0.5}, "HUM04"),
])
def test_new_sections_react_to_their_fields(facts, expected):
    snapshot = Snapshot()
    for field, value in facts.items():
        snapshot.add(Fact(field=field, value=value, source="test"))
    result = diagnose(snapshot, load_packs())
    assert expected in [finding.fault_type_id for finding in result.findings]
