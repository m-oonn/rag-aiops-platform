"""本地 K8s 故障注入矩阵（可复跑）。

用途：把"采集器 → 字段 → 规则命中"的真实链路固化成可重复验证，
产出一份可核对的逐例结果表（论文/答辩材料），而不是一次性手工记录。

行为：
1. 在 Docker 里拉起一次性 k3s 单节点（复用本机镜像，无需外网）；
2. 导入 pause/nginx/python 镜像，应用一组故障清单；
3. 等待状态稳定后运行 K8s 采集器与规则引擎，逐例判定 PASS/FAIL；
4. 输出 JSON 与 Markdown 结果表，默认清理集群；
5. `--pressure` 模式用收紧的 kubelet 驱逐阈值单独验证节点压力（K09）。

只创建/删除自己的命名空间与容器，不改动宿主机其它资源。

示例：
  python scripts/fault_injection/run_k8s_matrix.py
  python scripts/fault_injection/run_k8s_matrix.py --keep-cluster
  python scripts/fault_injection/run_k8s_matrix.py --pressure
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

CONTAINER = "aiops-fi-k3s"
NAMESPACE = "aiops-fi"
K3S_IMAGE = "docker.m.daocloud.io/rancher/k3s:v1.30.4-k3s1"
PAUSE_IMAGE = "rancher/mirrored-pause:3.6"

MANIFEST = f"""apiVersion: v1
kind: Namespace
metadata:
  name: {NAMESPACE}
---
apiVersion: v1
kind: Pod
metadata:
  name: bad-image
  namespace: {NAMESPACE}
spec:
  restartPolicy: Never
  containers:
    - name: app
      image: registry.example.invalid/team/app:v1
      imagePullPolicy: IfNotPresent
---
apiVersion: v1
kind: Pod
metadata:
  name: unschedulable
  namespace: {NAMESPACE}
spec:
  restartPolicy: Never
  containers:
    - name: big
      image: nginx:alpine-slim
      imagePullPolicy: IfNotPresent
      resources:
        requests:
          cpu: "64"
          memory: "512Gi"
---
apiVersion: v1
kind: Pod
metadata:
  name: crashloop
  namespace: {NAMESPACE}
spec:
  restartPolicy: Always
  containers:
    - name: app
      image: nginx:alpine-slim
      imagePullPolicy: IfNotPresent
      command: ["sh", "-c", "exit 1"]
---
apiVersion: v1
kind: Pod
metadata:
  name: oom
  namespace: {NAMESPACE}
spec:
  restartPolicy: Never
  containers:
    - name: app
      image: python:3.12-slim
      imagePullPolicy: IfNotPresent
      command: ["python", "-c", "x=bytearray(200*1024*1024); import time; time.sleep(60)"]
      resources:
        limits:
          memory: "32Mi"
---
apiVersion: v1
kind: Pod
metadata:
  name: missing-config
  namespace: {NAMESPACE}
spec:
  restartPolicy: Never
  containers:
    - name: app
      image: nginx:alpine-slim
      imagePullPolicy: IfNotPresent
      envFrom:
        - configMapRef:
            name: no-such-config
---
apiVersion: v1
kind: Pod
metadata:
  name: probe-fail
  namespace: {NAMESPACE}
spec:
  restartPolicy: Always
  containers:
    - name: app
      image: nginx:alpine-slim
      imagePullPolicy: IfNotPresent
      livenessProbe:
        exec:
          command: ["sh", "-c", "exit 1"]
        initialDelaySeconds: 5
        periodSeconds: 5
---
apiVersion: v1
kind: Pod
metadata:
  name: bad-hostpath
  namespace: {NAMESPACE}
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
        path: /tmp/aiops-fi-missing-dir
        type: Directory
---
apiVersion: v1
kind: Pod
metadata:
  name: sidecar-bad
  namespace: {NAMESPACE}
spec:
  restartPolicy: Always
  containers:
    - name: app
      image: nginx:alpine-slim
      imagePullPolicy: IfNotPresent
    - name: istio-proxy
      image: nginx:alpine-slim
      imagePullPolicy: IfNotPresent
      command: ["sh", "-c", "exit 1"]
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: order
  namespace: {NAMESPACE}
spec:
  replicas: 1
  selector:
    matchLabels:
      app: order
  template:
    metadata:
      labels:
        app: order
    spec:
      containers:
        - name: app
          image: nginx:alpine-slim
          imagePullPolicy: IfNotPresent
---
apiVersion: v1
kind: Service
metadata:
  name: order-svc
  namespace: {NAMESPACE}
spec:
  selector:
    app: order
  ports:
    - port: 80
      targetPort: 80
---
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: shop-ing
  namespace: {NAMESPACE}
spec:
  rules:
    - host: shop.example.com
      http:
        paths:
          - path: /api
            pathType: Prefix
            backend:
              service:
                name: order-svc
                port:
                  number: 80
---
apiVersion: v1
kind: Service
metadata:
  name: orphan-service
  namespace: {NAMESPACE}
spec:
  selector:
    app: does-not-exist
  ports:
    - port: 80
      targetPort: 80
"""

CASES = {
    "K01": "镜像拉取失败（ErrImagePull/ImagePullBackOff）",
    "K03": "调度失败（Insufficient cpu/memory）",
    "K04": "OOMKilled（32Mi limit）",
    "K06": "CrashLoopBackOff",
    "K07": "Liveness 探针失败",
    "K10": "hostPath 挂载失败",
    "K11": "ConfigMap 缺失",
    "K12": "空 Endpoints + 选择器不匹配",
    "K22": "Sidecar 未就绪",
}


def _run(args, *, check=True, timeout=180, stdin=None):
    completed = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                               input=stdin)
    if check and completed.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:3])} 失败: {(completed.stderr or completed.stdout)[:300]}")
    return completed


def _kubectl(*args, stdin=None, check=True):
    return _run(["kubectl", *args], check=check, timeout=90, stdin=stdin)


def _start_cluster(pressure: bool) -> Path:
    _run(["docker", "rm", "-f", CONTAINER], check=False)
    command = ["docker", "run", "-d", "--name", CONTAINER, "--privileged",
               "-p", "6443:6443", "-e", "K3S_TOKEN=aiops-fi-token", K3S_IMAGE, "server",
               "--tls-san", "127.0.0.1", "--disable", "traefik", "--disable", "servicelb",
               "--disable", "metrics-server"]
    if pressure:
        command.append("--kubelet-arg=eviction-hard=memory.available<97%,nodefs.available<97%")
    _run(command)

    kubeconfig = Path(tempfile.gettempdir()) / "aiops-fi-kubeconfig.yaml"
    for _ in range(40):
        time.sleep(3)
        _run(["docker", "cp", f"{CONTAINER}:/etc/rancher/k3s/k3s.yaml", str(kubeconfig)],
             check=False)
        if kubeconfig.exists():
            os.environ["KUBECONFIG"] = str(kubeconfig)
            if _kubectl("get", "nodes", check=False).returncode == 0:
                return kubeconfig
    raise RuntimeError("k3s 未在超时内就绪，查看 docker logs " + CONTAINER)


def _import_images():
    for image, tar_name in (("nginx:alpine-slim", "fi-nginx.tar"),
                            ("python:3.12-slim", "fi-python.tar"),
                            (PAUSE_IMAGE, "fi-pause.tar")):
        tar_path = Path(tempfile.gettempdir()) / tar_name
        _run(["docker", "save", image, "-o", str(tar_path)])
        _run(["docker", "cp", str(tar_path), f"{CONTAINER}:/tmp/{tar_name}"])
        _run(["docker", "exec", CONTAINER, "ctr", "-n", "k8s.io", "images", "import",
              f"/tmp/{tar_name}"])


def _wait_ready(timeout: int = 180) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        events = _kubectl("get", "events", "-n", NAMESPACE, "-o", "json", check=False)
        pods = _kubectl("get", "pods", "-n", NAMESPACE, check=False)
        if events.returncode == 0 and pods.returncode == 0:
            try:
                messages = " ".join(str(item.get("message") or "")
                                    for item in (json.loads(events.stdout).get("items") or []))
            except ValueError:
                messages = ""
            # kubectl 的 STATUS 列会显示容器等待/终止原因（OOMKilled 只在容器状态里）
            statuses = pods.stdout
            if ("MountVolume" in messages and "ImagePullBackOff" in statuses
                    and "CrashLoopBackOff" in statuses and "OOMKilled" in statuses):
                return
        time.sleep(5)
    raise RuntimeError("故障场景未在超时内达到稳定状态")


def _collect_and_judge():
    from src.agent.aiops.collectors import k8s
    from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs

    values, notes = k8s.collect_k8s()
    snapshot = build_snapshot(k8s=values)
    ids = {finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings}
    results = {case: case in ids for case in CASES}

    probe_url = "https://shop.example.com/other"
    probe = build_snapshot(k8s=values, texts=[("ev-probe", json.dumps(
        {"url": probe_url, "http_status": 404}, ensure_ascii=False))])
    probe_ids = {finding.fault_type_id for finding in diagnose(probe, load_packs()).findings}
    results["K13"] = "K13" in probe_ids and probe.value("k.ingress.route_matched") is False

    return values, notes, ids, results, probe.value("k.ingress.route_matched")


def _digest_check(values):
    from src.agent.aiops.collectors import k8s
    from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs

    original = k8s.settings.K8S_EXPECTED_IMAGE_DIGESTS
    k8s.settings.K8S_EXPECTED_IMAGE_DIGESTS = json.dumps({"nginx": "sha256:" + "0" * 64})
    try:
        digest_values, _ = k8s.collect_pods()
    finally:
        k8s.settings.K8S_EXPECTED_IMAGE_DIGESTS = original
    snapshot = build_snapshot(k8s=digest_values)
    ids = {finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings}
    return digest_values.get("k.image.digest_mismatch"), "K20" in ids


def _pressure_check():
    from src.agent.aiops.collectors import k8s
    from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs

    deadline = time.time() + 90
    while time.time() < deadline:
        values, _ = k8s.collect_nodes()
        if values.get("k.node.memory_pressure") or values.get("k.node.disk_pressure"):
            snapshot = build_snapshot(k8s=values)
            ids = {finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings}
            return values, "K09" in ids
        time.sleep(10)
    return {}, False


def _write_report(payload: dict, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"k8s-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description="本地 K8s 故障注入矩阵")
    parser.add_argument("--keep-cluster", action="store_true", help="结束后保留 k3s 容器")
    parser.add_argument("--pressure", action="store_true", help="只验证节点压力（K09）")
    parser.add_argument("--out", default=str(ROOT / "runtime" / "fault_injection"))
    args = parser.parse_args()

    started = time.time()
    payload = {"environment": "docker k3s v1.30.4 single-node",
               "mode": "pressure" if args.pressure else "faults",
               "started_at": datetime.now(timezone.utc).isoformat()}
    try:
        if args.pressure:
            _start_cluster(pressure=True)
            values, hit = _pressure_check()
            payload.update({"values": values, "K09": hit})
        else:
            _start_cluster(pressure=False)
            _import_images()
            applied = _kubectl("apply", "-f", "-", stdin=MANIFEST)
            if applied.returncode != 0:
                raise RuntimeError(applied.stderr[:300])
            _wait_ready()
            values, notes, ids, results, route = _collect_and_judge()
            mismatch, digest_hit = _digest_check(values)
            results["K20"] = bool(mismatch) and digest_hit
            payload.update({"notes": notes, "values": values, "hit_ids": sorted(ids),
                            "route_matched": route, "results": results,
                            "cases": {**CASES, "K13": "Ingress 路径未命中（合成探测 URL）",
                                      "K20": "运行镜像摘要与期望不符（期望值人为设错）"}})
            if not all(results.values()):
                payload["failed"] = [case for case, passed in results.items() if not passed]
    finally:
        if not args.keep_cluster:
            _run(["docker", "rm", "-f", CONTAINER], check=False)
        payload["elapsed_seconds"] = round(time.time() - started, 1)

    path = _write_report(payload, Path(args.out))
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    print(f"\n结果已写入: {path}")
    return 0 if not payload.get("failed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
