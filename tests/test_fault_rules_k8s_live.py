"""真实 Kubernetes 集群验证（k3s / kind / minikube 均可）。

没有可用集群时跳过，不伪造通过。验证两件事：
1. 采集器能从真实 API 取到 Pod/事件/节点/Endpoints 字段；
2. 这些字段能带 `ev-` 编号进入规则判定，并触发定位与原因确认。
"""

import json
import shutil
import subprocess
import time
import uuid

import pytest

from src.agent.aiops.collectors import k8s
from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs
from src.agent.aiops.fault_rules import integration


@pytest.mark.integration
def test_live_cluster_fields_and_rules(monkeypatch):
    if not k8s.available():
        pytest.skip("kubectl 不可用或无集群连接")

    monkeypatch.setattr(integration.settings, "K8S_EVIDENCE_ENABLED", True)
    monkeypatch.setattr(integration.settings, "CONTAINER_EVIDENCE_ENABLED", False)
    monkeypatch.setattr(integration.settings, "MIDDLEWARE_EVIDENCE_ENABLED", False)
    monkeypatch.setattr(integration.settings, "DB_EVIDENCE_ENABLED", False)
    monkeypatch.setattr(integration.settings, "TLS_EVIDENCE_ENABLED", False)
    monkeypatch.setattr(integration.settings, "JVM_EVIDENCE_ENABLED", False)
    monkeypatch.setattr(integration.settings, "METRICS_EVIDENCE_ENABLED", False)
    monkeypatch.setattr(integration, "_COLLECT_CACHE", None)

    thread_id = f"live-k8s-{uuid.uuid4().hex[:8]}"
    state = {"thread_id": thread_id, "user_id": None, "raw_evidence": []}
    localization = integration.fault_localization(state, {})
    assert localization, "真实集群采集应产出字段"

    found = {finding["fault_type_id"] for finding in localization["findings"]}
    expected = {"K01", "K03", "K04", "K06", "K07", "K11", "K12"}
    missing = expected - found
    assert not missing, f"真实集群未命中: {sorted(missing)}；实际命中 {sorted(found)}"

    # 采集快照必须落盘成可引用证据，否则结论不能升级
    records = integration.load_runtime_records(state)
    assert records
    cited = [finding for finding in localization["findings"]
             if finding["fault_type_id"] in expected and finding.get("evidence_ids")]
    assert cited, "K8s 命中应带证据编号"

    result = {"kind": "unlocated", "conclusion": "未定位根因",
              "fault_localization": localization}
    result = integration.apply_rule_localization(result, records)
    assert result["kind"] == "localized_fault"
    result = integration.apply_rule_causes(result, records)
    assert result["kind"] == "confirmed_cause"
    assert result["root_cause_code"] == "container_oom_killed"


def _kubectl(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    binary = shutil.which("kubectl") or "kubectl"
    return subprocess.run([binary, *args], capture_output=True, text=True,
                          input=stdin, timeout=90, check=False)


@pytest.mark.integration
def test_live_hostpath_mount_failure_hits_k10():
    """自建命名空间注入 hostPath 挂载失败，验证 K10 与 PVC 字段。

    只创建/删除自己的命名空间；集群不可用或无权创建时跳过。
    """
    if not k8s.available():
        pytest.skip("kubectl 不可用或无集群连接")

    suffix = uuid.uuid4().hex[:6]
    namespace = f"k8s-live-{suffix}"
    manifest = f"""apiVersion: v1
kind: Namespace
metadata:
  name: {namespace}
---
apiVersion: v1
kind: Pod
metadata:
  name: bad-hostpath
  namespace: {namespace}
spec:
  restartPolicy: Never
  containers:
    - name: app
      image: nginx:alpine-slim
      imagePullPolicy: IfNotPresent
      volumeMounts:
        - name: data
          mountPath: /data
  volumes:
    - name: data
      hostPath:
        path: /tmp/aiops-missing-dir-{suffix}
        type: Directory
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: unbound-pvc
  namespace: {namespace}
spec:
  accessModes: ["ReadWriteOnce"]
  storageClassName: no-such-storage-class
  resources:
    requests:
      storage: 1Gi
"""
    applied = _kubectl("apply", "-f", "-", stdin=manifest)
    if applied.returncode != 0:
        pytest.skip(f"无法创建测试命名空间: {applied.stderr[:200]}")

    try:
        deadline = time.time() + 120
        mount_message = ""
        while time.time() < deadline and not mount_message:
            events = _kubectl("get", "events", "-n", namespace, "-o", "json")
            if events.returncode == 0:
                try:
                    items = json.loads(events.stdout).get("items") or []
                except ValueError:
                    items = []
                for event in items:
                    message = str(event.get("message") or "")
                    if "MountVolume" in message or "hostPath type check" in message:
                        mount_message = message
                        break
            if not mount_message:
                time.sleep(5)
        assert mount_message, "未观察到 FailedMount 事件（集群可能未运行 kubelet 挂载）"

        values, notes = k8s.collect_k8s()
        assert not notes, f"采集说明不应有失败项: {notes}"
        assert values.get("k.pvc.status") == "Pending"

        snapshot = build_snapshot(k8s=values)
        ids = {finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings}
        assert "K10" in ids, f"实际命中 {sorted(ids)}"
    finally:
        _kubectl("delete", "namespace", namespace, "--wait=false")

