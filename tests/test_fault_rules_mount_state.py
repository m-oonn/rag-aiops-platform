"""Probe 期望挂载点 × 实际磁盘挂载 → h.mount.state（S03 / C03 的前置字段）。"""

import json

from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs

COLLECTED = "2026-12-11T10:00:00Z"


def _record(evidence_id: str, operation: str, payload: dict) -> dict:
    return {evidence_id: {"payload": json.dumps({
        "operation": operation, "data_source": "probe_target",
        "collected_at": COLLECTED, "evidence_id": evidence_id,
        "payload": payload,
    }, ensure_ascii=False)}}


def _inventory(destinations):
    return _record("ev-inv", "inventory", {"configured_services": {
        "localapp": {"static_mount_destinations": destinations}}})


def _resources(mountpoints):
    return _record("ev-res", "resources", {"disks": [
        {"mountpoint": point, "percent": 42.0} for point in mountpoints]})


def _ids(snapshot):
    return {finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings}


def test_expected_mount_present_is_mounted():
    snapshot = build_snapshot(records={**_inventory(["D:\\data"]),
                                       **_resources(["C:\\", "D:\\data"])})
    assert snapshot.value("h.mount.state") == "mounted"
    assert "S03" not in _ids(snapshot)


def test_missing_expected_mount_hits_s03():
    snapshot = build_snapshot(records={**_inventory(["D:\\data"]),
                                       **_resources(["C:\\"])})
    assert snapshot.value("h.mount.state") == "missing"
    assert "S03" in _ids(snapshot)


def test_multiple_expected_mounts_do_not_aggregate():
    snapshot = build_snapshot(records={
        **_inventory(["D:\\data", "E:\\backup"]),
        **_resources(["D:\\data"])})
    assert snapshot.value("h.mount.state{D:\\data}") == "mounted"
    assert snapshot.value("h.mount.state{E:\\backup}") == "missing"
    # 多种期望挂载时不写聚合字段，避免跨对象错配
    assert snapshot.get("h.mount.state") is None
    assert "S03" not in _ids(snapshot)
