"""注册中心（M37）：Consul / Nacos 只读健康与实例数。"""

from unittest.mock import patch

from src.agent.aiops.collectors import registry
from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs
from src.settings import settings


def _enable(monkeypatch, kind="consul", service=""):
    monkeypatch.setattr(settings, "REGISTRY_EVIDENCE_ENABLED", True)
    monkeypatch.setattr(settings, "REGISTRY_URL", "http://consul:8500")
    monkeypatch.setattr(settings, "REGISTRY_KIND", kind)
    monkeypatch.setattr(settings, "REGISTRY_SERVICE", service)
    monkeypatch.setattr(settings, "REGISTRY_TOKEN", "")


def _ids(values):
    snapshot = build_snapshot(metrics=values)
    return {finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings}


def _routes(table):
    def fake_get(url, timeout, token=""):
        for suffix, answer in table.items():
            if suffix in url:
                if isinstance(answer, Exception):
                    raise answer
                return answer
        raise AssertionError(url)
    return fake_get


def test_consul_healthy_with_instances(monkeypatch):
    _enable(monkeypatch, service="order")
    fake = _routes({"/v1/status/leader": (200, '"127.0.0.1:8300"'),
                    "/v1/health/service/order": (200, '[{"Node": {"Node": "n1"}}]')})
    monkeypatch.setattr(registry, "_get", fake)
    values, notes = registry.collect_registry()

    assert notes == []
    assert values["x.registry.healthy"] is True
    assert values["x.registry.instance_count"] == 1.0
    assert "M37" not in _ids(values)


def test_no_leader_hits_m37(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr(registry, "_get", _routes({"/v1/status/leader": (200, '""')}))
    values, notes = registry.collect_registry()

    assert notes == []
    assert values["x.registry.healthy"] is False
    assert "M37" in _ids(values)


def test_no_passing_instance_hits_m37(monkeypatch):
    _enable(monkeypatch, service="order")
    fake = _routes({"/v1/status/leader": (200, '"127.0.0.1:8300"'),
                    "/v1/health/service/order": (200, "[]")})
    monkeypatch.setattr(registry, "_get", fake)
    values, _ = registry.collect_registry()

    assert values["x.registry.instance_count"] == 0.0
    assert "M37" in _ids(values)


def test_service_not_configured_keeps_count_unknown(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr(registry, "_get",
                        _routes({"/v1/status/leader": (200, '"127.0.0.1:8300"')}))
    values, _ = registry.collect_registry()
    assert "x.registry.instance_count" not in values


def test_instance_query_failure_keeps_health(monkeypatch):
    _enable(monkeypatch, service="order")
    fake = _routes({"/v1/status/leader": (200, '"127.0.0.1:8300"'),
                    "/v1/health/service/order": OSError("timeout")})
    monkeypatch.setattr(registry, "_get", fake)
    values, notes = registry.collect_registry()

    assert values["x.registry.healthy"] is True
    assert "x.registry.instance_count" not in values
    assert notes and "实例列表查询失败" in notes[0]


def test_unreachable_registry_is_unhealthy(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr(registry, "_get", _routes({"/v1/status/leader": OSError("refused")}))
    values, notes = registry.collect_registry()

    assert values["x.registry.healthy"] is False
    assert notes and "健康查询失败" in notes[0]


def test_nacos_readiness_and_instances(monkeypatch):
    _enable(monkeypatch, kind="nacos", service="order")
    fake = _routes({"/nacos/v1/console/health/readiness": (200, "ok"),
                    "/nacos/v1/ns/instance/list": (200, '{"hosts": [{"ip": "1.1.1.1"}, {"ip": "1.1.1.2"}]}')})
    monkeypatch.setattr(registry, "_get", fake)
    values, notes = registry.collect_registry()

    assert notes == []
    assert values["x.registry.healthy"] is True
    assert values["x.registry.instance_count"] == 2.0


def test_registry_disabled_returns_nothing(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr(settings, "REGISTRY_EVIDENCE_ENABLED", False)
    assert registry.collect_registry() == ({}, [])


def test_registry_fields_attributed_to_registry(monkeypatch):
    _enable(monkeypatch)
    snapshot = build_snapshot(metrics={"x.registry.healthy": True})
    assert snapshot.get("x.registry.healthy").source == "registry"
