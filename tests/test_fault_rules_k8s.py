"""K8s 只读采集与规则命中（模拟 kubectl 输出，不依赖真实集群）。"""

import json

import pytest

from src.agent.aiops.collectors import k8s
from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs


def _items(*items):
    return json.dumps({"items": list(items)}, ensure_ascii=False)


PODS = _items(
    {"metadata": {"namespace": "shop", "name": "order-1"}, "status": {
        "phase": "Running", "containerStatuses": [{
            "ready": False, "restartCount": 5,
            "state": {"waiting": {"reason": "CrashLoopBackOff"}},
            "lastState": {"terminated": {"reason": "Error"}}}]}},
    {"metadata": {"namespace": "shop", "name": "pay-1"}, "status": {
        "phase": "Running", "containerStatuses": [{
            "ready": True, "restartCount": 0,
            "state": {"running": {}},
            "lastState": {"terminated": {"reason": "OOMKilled"}}}]}},
    {"metadata": {"namespace": "shop", "name": "batch-1"}, "status": {
        "phase": "Failed", "reason": "Evicted", "containerStatuses": []}},
)

EVENTS = _items(
    {"reason": "FailedScheduling", "message": "0/3 nodes are available: Insufficient cpu",
     "lastTimestamp": "2026-12-11T09:00:00Z"},
    {"reason": "Failed", "message": 'Failed to pull image "shop/api:v2": 401 Unauthorized',
     "lastTimestamp": "2026-12-11T09:01:00Z"},
    {"reason": "FailedMount", "message": "MountVolume.SetUp failed for volume data",
     "lastTimestamp": "2026-12-11T09:02:00Z"},
    {"reason": "CreateContainerConfigError", "message": "configmap app-config not found",
     "lastTimestamp": "2026-12-11T09:03:00Z"},
    {"reason": "FailedCreate", "message": "pods \"x\" is forbidden: exceeded quota",
     "lastTimestamp": "2026-12-11T09:04:00Z"},
    {"reason": "Unhealthy", "message": "Liveness probe failed: HTTP probe failed with 503",
     "lastTimestamp": "2026-12-11T09:05:00Z"},
)

NODES = _items(
    {"metadata": {"name": "node-1"}, "status": {"conditions": [
        {"type": "Ready", "status": "False"},
        {"type": "MemoryPressure", "status": "True"},
        {"type": "DiskPressure", "status": "False"},
        {"type": "PIDPressure", "status": "False"}]}},
)

SERVICES = _items(
    {"metadata": {"namespace": "shop", "name": "order"}, "spec": {"selector": {"app": "order"}}},
)

ENDPOINTS = _items(
    {"metadata": {"namespace": "shop", "name": "order"}, "subsets": []},
)

POD_LABELS = PODS

PVC = _items({"metadata": {"namespace": "shop", "name": "data"},
              "status": {"phase": "Lost"}})

COREDNS = _items({"metadata": {"namespace": "kube-system", "name": "coredns-1",
                               "labels": {"k8s-app": "kube-dns"}},
                  "status": {"containerStatuses": [{"ready": False}]}})

HPA = _items({"metadata": {"namespace": "shop", "name": "order-hpa"},
              "spec": {"minReplicas": 1, "maxReplicas": 5},
              "status": {"currentReplicas": 2, "desiredReplicas": 2,
                         "conditions": [{"type": "ScalingActive", "status": "False",
                                         "reason": "FailedGetResourceMetric"}]}})

INGRESS = _items({"metadata": {"namespace": "shop", "name": "shop-ing"},
                  "spec": {"rules": [{"host": "shop.example.com", "http": {"paths": [
                      {"path": "/api", "pathType": "Prefix",
                       "backend": {"service": {"name": "order", "port": {"number": 80}}}}]}}]}})


def _fake_kubectl(monkeypatch):
    def fake_run(args, timeout=None):
        args = list(args)
        joined = " ".join(args)
        if joined.startswith("get pods -n kube-system"):
            return COREDNS
        if joined.startswith("get pods"):
            return PODS
        if joined.startswith("get events"):
            return EVENTS
        if joined.startswith("get nodes"):
            return NODES
        if joined.startswith("get endpoints"):
            return ENDPOINTS
        if joined.startswith("get services"):
            return SERVICES
        if joined.startswith("get pvc"):
            return PVC
        if joined.startswith("get hpa"):
            return HPA
        if joined.startswith("get ingress"):
            return INGRESS
        raise AssertionError(f"未预期的 kubectl 调用: {joined}")

    monkeypatch.setattr(k8s, "_run", fake_run)

    class Completed:
        returncode = 1
        stdout = "[-]etcd failed"
        stderr = ""

    monkeypatch.setattr(k8s.subprocess, "run", lambda *args, **kwargs: Completed())


def _values(monkeypatch) -> dict:
    _fake_kubectl(monkeypatch)
    values, notes = k8s.collect_k8s()
    assert notes == []
    return values


def test_pods_fields_cover_oom_crashloop_evicted(monkeypatch):
    values = _values(monkeypatch)
    assert values["k.pod.waiting_reason"] == "CrashLoopBackOff"
    assert values["k.container.oom_killed.any"] is True
    assert values["k.container.terminated_reason"] == "OOMKilled"
    assert values["k.container.last_exit_reason"] == "OOMKilled"
    assert values["k.container.restart_count"] == 5.0
    assert values["k.pod.reason"] == "Evicted"
    assert values["k.pod.not_ready_count"] == 1.0


def test_events_fields_cover_image_scheduling_mount_quota(monkeypatch):
    values = _values(monkeypatch)
    message = values["k.pod.event.message"]
    assert "Insufficient cpu" in message
    assert "Failed to pull image" in message
    assert "MountVolume.SetUp failed" in message
    assert "configmap app-config not found" in message
    assert "exceeded quota" in message
    assert values["k.image.pull_status"] == "unauthorized"
    assert values["k.pod.event.reason"]  # 最近一条事件的原因


def test_nodes_endpoints_pvc_coredns_hpa_fields(monkeypatch):
    values = _values(monkeypatch)
    assert values["k.node.ready"] is False
    assert values["k.node.memory_pressure"] is True
    assert values["k.node.disk_pressure"] is False
    assert values["k.endpoints.count"] == 0.0
    assert values["k.service.selector_mismatch"] is True
    assert values["k.pvc.status"] == "Lost"
    assert values["k.coredns.ready"] is False
    assert values["k.controlplane.healthy"] is False
    assert values["k.hpa.status_ok"] is False
    assert values["k.hpa.current_replicas"] == 2.0
    assert values["k.hpa.desired_replicas"] == 2.0
    assert values["k.hpa.not_scaling"] is True
    assert values["k.hpa.failed_reason"] == "FailedGetResourceMetric"
    assert values["k.hpa.min_replicas"] == 1.0
    assert values["k.hpa.max_replicas"] == 5.0
    # 该 fixture 的后端 Endpoints 为空 → 后端异常（记录在规则结构里，按命中路径派生）
    assert values["k.ingress.backend_broken"] == ["shop/order"]
    assert values["k.ingress.hosts"] == ["shop.example.com"]
    assert values["k.ingress.rule_count"] == 1.0


def _patch_run(monkeypatch, mapping):
    def fake_run(args, timeout=None):
        joined = " ".join(list(args))
        for prefix, payload in mapping.items():
            if joined.startswith(prefix):
                return payload
        raise AssertionError(f"未预期的 kubectl 调用: {joined}")

    monkeypatch.setattr(k8s, "_run", fake_run)


def _healthy_ingress():
    return INGRESS


def _healthy_services():
    return _items(
        {"metadata": {"namespace": "shop", "name": "order"}, "spec": {"selector": {"app": "order"}}},
    )


def _healthy_endpoints():
    return _items({"metadata": {"namespace": "shop", "name": "order"},
                   "subsets": [{"addresses": [{"ip": "10.0.0.8"}]}]})


def _probe(url: str, status: int) -> str:
    return json.dumps({"url": url, "http_status": status}, ensure_ascii=False)


def test_ingress_route_match_by_path_and_wildcard(monkeypatch):
    _patch_run(monkeypatch, {"get ingress": _healthy_ingress(),
                             "get services": _healthy_services(),
                             "get endpoints": _healthy_endpoints()})
    values, notes = k8s.collect_ingress()
    assert notes == []
    assert "k.ingress.backend_broken" not in values

    hit = build_snapshot(k8s=values, texts=[("ev-probe", _probe(
        "https://shop.example.com/api/orders", 404))])
    assert hit.value("k.ingress.route_matched") is True
    assert hit.value("k.ingress.backend_ok") is True
    assert "K13" not in {f.fault_type_id for f in diagnose(hit, load_packs()).findings}

    miss = build_snapshot(k8s=values, texts=[("ev-probe", _probe(
        "https://shop.example.com/other", 404))])
    assert miss.value("k.ingress.route_matched") is False
    assert miss.get("k.ingress.backend_ok") is None
    assert "K13" in {f.fault_type_id for f in diagnose(miss, load_packs()).findings}

    # 请求主机不在任何规则内 → 不判定（避免误报）
    outside = build_snapshot(k8s=values, texts=[("ev-probe", _probe(
        "https://unknown.example.org/api/orders", 404))])
    assert outside.get("k.ingress.route_matched") is None
    assert outside.get("k.ingress.backend_ok") is None
    assert "K13" not in {f.fault_type_id for f in diagnose(outside, load_packs()).findings}


def test_ingress_backend_broken_hits_k13(monkeypatch):
    _patch_run(monkeypatch, {"get ingress": _healthy_ingress(),
                             "get services": _healthy_services(),
                             "get endpoints": _items()})
    values, _ = k8s.collect_ingress()
    assert values["k.ingress.backend_broken"] == ["shop/order"]

    snapshot = build_snapshot(k8s=values, texts=[("ev-probe", _probe(
        "https://shop.example.com/api/orders", 502))])
    assert snapshot.value("k.ingress.backend_ok") is False
    ids = {f.fault_type_id for f in diagnose(snapshot, load_packs()).findings}
    assert "K13" in ids


def test_hpa_fields_drive_k14(monkeypatch):
    _patch_run(monkeypatch, {"get hpa": HPA})
    values, _ = k8s.collect_hpa()
    snapshot = build_snapshot(k8s=values,
                              metrics={"m.cpu.util": {"samples": [[0.0, 95.0]]}})
    ids = {f.fault_type_id for f in diagnose(snapshot, load_packs()).findings}
    assert "K14" in ids
    assert snapshot.value("k.hpa.not_scaling") is True


def _pod(name: str, *, network_ready, sidecar_ready=None, image="nginx:alpine-slim",
         image_id="docker.io/library/nginx@sha256:bbbbbbbbbbbbbbbb") -> dict:
    statuses = [{"name": "app", "ready": True, "restartCount": 0,
                 "image": image, "imageID": image_id}]
    if sidecar_ready is not None:
        statuses.append({"name": "istio-proxy", "ready": sidecar_ready,
                         "restartCount": 0, "image": "istio/proxyv2:1.20",
                         "imageID": "docker.io/istio/proxyv2@sha256:cccc"})
    conditions = [{"type": "PodReadyToStartContainers",
                   "status": "True" if network_ready else "False"}]
    return {"metadata": {"namespace": "shop", "name": name},
            "status": {"phase": "Running", "conditions": conditions,
                       "containerStatuses": statuses}}


def test_pod_network_and_sidecar_fields(monkeypatch):
    _patch_run(monkeypatch, {"get pods": _items(
        _pod("ok", network_ready=True, sidecar_ready=True),
        _pod("broken", network_ready=False, sidecar_ready=False))})
    values, notes = k8s.collect_pods()
    assert notes == []
    assert values["k.pod.network_ready"] is False
    assert values["k.pod.sidecar_ready"] is False

    snapshot = build_snapshot(k8s=values)
    ids = {f.fault_type_id for f in diagnose(snapshot, load_packs()).findings}
    assert "K15" in ids
    assert "K22" in ids


def test_digest_mismatch_hits_k20(monkeypatch):
    monkeypatch.setattr(k8s.settings, "K8S_EXPECTED_IMAGE_DIGESTS",
                        '{"nginx": "sha256:aaaaaaaaaaaaaaaa"}')
    _patch_run(monkeypatch, {"get pods": _items(_pod("app-1", network_ready=True))})
    values, _ = k8s.collect_pods()
    assert values["k.image.digest_mismatch"] is True
    snapshot = build_snapshot(k8s=values)
    assert "K20" in {f.fault_type_id for f in diagnose(snapshot, load_packs()).findings}

    monkeypatch.setattr(k8s.settings, "K8S_EXPECTED_IMAGE_DIGESTS",
                        '{"nginx": "sha256:bbbbbbbbbbbbbbbb"}')
    values, _ = k8s.collect_pods()
    assert values["k.image.digest_mismatch"] is False


def test_runtime_error_evidence_hits_k19(monkeypatch):
    nodes = _items({"metadata": {"name": "node-1"}, "status": {
        "conditions": [{"type": "Ready", "status": "False",
                        "message": "container runtime not ready: rpc error"}],
        "nodeInfo": {"containerRuntimeVersion": "containerd://1.7.0"}}})
    _patch_run(monkeypatch, {"get nodes": nodes})
    values, _ = k8s.collect_nodes()
    assert values["k.runtime.healthy"] is False
    snapshot = build_snapshot(k8s=values)
    assert "K19" in {f.fault_type_id for f in diagnose(snapshot, load_packs()).findings}


def test_etcd_metrics_emit_leader_delta_and_fsync(monkeypatch):
    monkeypatch.setattr(k8s.settings, "K8S_ETCD_METRICS_URL", "http://etcd.local/metrics")
    monkeypatch.setattr(k8s.settings, "K8S_ETCD_VERIFY_TLS", True)
    monkeypatch.setattr(k8s.time, "sleep", lambda seconds: None)

    bodies = [
        '# HELP etcd_server_leader_changes_seen_total\n'
        'etcd_server_leader_changes_seen_total 5\n'
        'etcd_disk_wal_fsync_duration_seconds{quantile="0.99"} 0.25\n',
        'etcd_server_leader_changes_seen_total 6\n'
        'etcd_disk_wal_fsync_duration_seconds{quantile="0.99"} 0.25\n',
    ]

    class FakeResponse:
        def __init__(self, text):
            self._text = text

        def read(self):
            return self._text.encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(k8s.urllib.request, "urlopen",
                        lambda *args, **kwargs: FakeResponse(bodies.pop(0)))
    values, notes = k8s.collect_etcd()
    assert notes == []
    assert values["k.etcd.fsync_ms"] == 250.0
    samples = values["k.etcd.leader_changes"]["samples"]
    assert [sample[1] for sample in samples] == [5.0, 6.0]

    snapshot = build_snapshot(k8s=values)
    assert "K17" in {f.fault_type_id for f in diagnose(snapshot, load_packs()).findings}


def test_component_logs_collected_when_enabled(monkeypatch):
    monkeypatch.setattr(k8s.settings, "K8S_COMPONENT_LOGS_ENABLED", True)
    _patch_run(monkeypatch, {
        "get pods -n kube-system": _items(
            {"metadata": {"namespace": "kube-system", "name": "calico-node-1"}}),
        "logs -n kube-system calico-node-1": "failed to allocate pod IP: CNI plugin error\n",
    })
    values, notes = k8s.collect_component_logs()
    assert notes == []
    assert "failed to allocate" in values["k.cni.log"]


def test_collected_fields_drive_container_rules(monkeypatch):
    values = _values(monkeypatch)
    snapshot = build_snapshot(k8s=values)
    ids = {finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings}
    expected = {"K01", "K02", "K03", "K04", "K05", "K06", "K07",
                "K08", "K09", "K10", "K11", "K12", "K16", "K18", "K21"}
    assert expected <= ids


def test_missing_kubectl_is_reported_not_faked(monkeypatch):
    monkeypatch.setattr(k8s.shutil, "which", lambda name: None)
    values, notes = k8s.collect_k8s()
    assert values == {}
    assert any("未找到" in note for note in notes)


def test_k8s_summary_supports_oom_contract_witness(monkeypatch):
    values = _values(monkeypatch)
    from src.agent.aiops.fault_rules.integration import _summary_lines

    lines = _summary_lines("k8s", values, [])
    assert any("oom_killed=true" in line for line in lines)


@pytest.mark.integration
def test_live_cluster_smoke():
    """有真实集群时验证字段真实可取；没有集群则跳过，不伪造通过。"""
    if not k8s.available():
        pytest.skip("kubectl 不可用或无集群连接")
    values, notes = k8s.collect_k8s()
    assert isinstance(values, dict)
    assert isinstance(notes, list)
