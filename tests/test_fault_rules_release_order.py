"""阶段 3：同一批次内按依赖关系核对发布先后（CH11）。"""

import json
from datetime import datetime, timedelta, timezone

from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs
from src.agent.aiops.fault_rules.causes import confirm


def _iso(minutes_ago: float) -> str:
    moment = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return moment.isoformat().replace("+00:00", "Z")


def _deploy(service: str, step, minutes_ago: float, *, depends_on=None,
            batch: str = "batch-1", change_id: str | None = None) -> dict:
    change = {
        "change_id": change_id or f"chg-{service}",
        "service": service,
        "change_type": "deploy",
        "created_at": _iso(minutes_ago),
        "release_batch_id": batch,
        "release_step": step,
        "rollout_strategy": "full",
    }
    if depends_on:
        change["depends_on"] = list(depends_on)
    return change


def _snapshot(changes, *, dependencies=None, extra_text: str = ""):
    payload = json.dumps({"changes": list(changes)}, ensure_ascii=False) + extra_text
    return build_snapshot(texts=[("ev-batch", payload)], dependencies=dependencies)


def test_dependent_service_released_before_dependency_is_violation():
    snapshot = _snapshot([
        _deploy("order-service", 1, 30, depends_on=["user-service"]),
        _deploy("user-service", 3, 10),
    ])
    assert snapshot.value("c.deploy.order_checked") is True
    assert snapshot.value("c.deploy.order_violated") is True
    assert "order-service" in snapshot.value("c.deploy.order_detail")


def test_correct_order_is_not_violation():
    snapshot = _snapshot([
        _deploy("user-service", 1, 30),
        _deploy("order-service", 3, 10, depends_on=["user-service"]),
    ])
    assert snapshot.value("c.deploy.order_checked") is True
    assert snapshot.value("c.deploy.order_violated") is False


def test_dependencies_fall_back_to_target_catalog():
    catalog = {"order-service": ["user-service"]}
    snapshot = _snapshot([
        _deploy("order-service", 2, 30),
        _deploy("user-service", 4, 10),
    ], dependencies=catalog)
    assert snapshot.value("c.deploy.order_violated") is True


def test_missing_steps_fall_back_to_timestamps():
    snapshot = _snapshot([
        _deploy("order-service", None, 30, depends_on=["user-service"]),
        _deploy("user-service", None, 10),
    ])
    assert snapshot.value("c.deploy.order_violated") is True


def test_missing_step_and_timestamp_leaves_order_unknown():
    # 步骤与时间都缺失时判不了先后，必须保持 unknown，不能默认判违例
    changes = [
        {k: v for k, v in _deploy("order-service", None, 30,
                                  depends_on=["user-service"]).items()
         if k != "created_at"},
        {k: v for k, v in _deploy("user-service", None, 10).items() if k != "created_at"},
    ]
    snapshot = _snapshot(changes)
    assert snapshot.get("c.deploy.order_violated") is None
    assert snapshot.get("c.deploy.order_detail") is None


def test_ch11_hits_and_confirms_release_order_cause():
    changes = [
        _deploy("order-service", 1, 30, depends_on=["user-service"]),
        _deploy("user-service", 3, 10),
    ]
    payload = json.dumps({"changes": changes}, ensure_ascii=False)
    log = "Application failed to start: waiting for dependency user-service"
    snapshot = _snapshot(changes, extra_text="\n" + log)
    assert "CH11" in [finding.fault_type_id
                      for finding in diagnose(snapshot, load_packs()).findings]

    localization = diagnose(snapshot, load_packs()).as_dict()
    confirmed = confirm(localization, {"ev-batch": {"payload": payload + "\n" + log}})
    assert [item.code for item in confirmed] == ["release_order_violated"]
    assert confirmed[0].witness_token == "failed to start"
