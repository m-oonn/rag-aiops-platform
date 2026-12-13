"""Kubernetes 只读采集（kubectl CLI）。

为什么走 CLI：与 docker 采集同源同纪律（宿主/开发机都能直接调用、不新增 Python
依赖、不保存 kubeconfig 副本）。只做 get / get --raw /readyz 这类只读动作，
不创建、不删除、不 patch 任何资源。

采集面与台账 K 分区字段对齐（docs/fault-taxonomy-fields-20261211.md）：
- Pods：阶段、就绪比、等待原因、上次终止原因、重启次数、OOMKilled、Evicted；
- Events：镜像拉取失败、调度失败、探针失败、挂载失败、配置对象缺失、配额拒绝；
- Nodes：Ready、MemoryPressure / DiskPressure / PIDPressure；
- Endpoints + Services：空端点与服务选择器不匹配；
- PVC：Lost；CoreDNS：就绪；控制面：/readyz；HPA：扩缩容状态。

拿不到的字段一律不产出（规则判 unknown），不用默认值补。
"""

from __future__ import annotations

import json
import re
import shutil
import ssl
import subprocess
import time
import urllib.request
from typing import Any, Iterable

from src.settings import settings

# 只认这些事件原因（其余事件不参与判定，避免噪声）
_EVENT_REASONS = {
    "FailedScheduling", "FailedMount", "FailedAttachVolume", "CreateContainerConfigError",
    "FailedCreate", "FailedPull", "ErrImagePull", "ImagePullBackOff", "Unhealthy", "Evicted",
    "BackOff", "Failed", "FailedKillPod",
}
_PROBE_MARKERS = ("Liveness probe failed", "Readiness probe failed", "Startup probe failed")
_IMAGE_MARKERS = ("Failed to pull image", "ErrImagePull", "ImagePullBackOff",
                  "manifest unknown", "pull access denied")
_WAITING_PRIORITY = ("CrashLoopBackOff", "CreateContainerConfigError",
                     "ImagePullBackOff", "ErrImagePull", "RunContainerError")
_MAX_MESSAGE = 1500
_SIDECAR_PATTERN = re.compile(r"(istio-proxy|envoy|linkerd-proxy|linkerd-init|consul-sidecar)",
                              re.IGNORECASE)
_CNI_PATTERN = re.compile(r"(calico|flannel|cilium|weave|canal|antrea|kube-router|terway)",
                          re.IGNORECASE)
_INJECTOR_PATTERN = re.compile(r"(istio.*injector|linkerd.*injector|sidecar-injector|vault-agent-injector)",
                               re.IGNORECASE)


class K8sUnavailable(RuntimeError):
    """kubectl 不存在或集群不可达。"""


def _kubectl() -> str:
    return str(settings.K8S_KUBECTL or "kubectl").strip() or "kubectl"


def _run(args: Iterable[str], timeout: int | None = None) -> str:
    binary = _kubectl()
    if shutil.which(binary) is None:
        raise K8sUnavailable(f"未找到 {binary} 命令")
    resolved = shutil.which(binary) or binary
    try:
        completed = subprocess.run(
            [resolved, *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            timeout=timeout or int(settings.K8S_TIMEOUT_SECONDS or 15), check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise K8sUnavailable(f"{binary} 调用失败: {exc}") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()[:300]
        raise K8sUnavailable(f"{binary} {' '.join(args)} 返回 {completed.returncode}: {detail}")
    return completed.stdout


def available() -> bool:
    try:
        return bool(_run(["version", "--request-timeout=5s"]).strip())
    except K8sUnavailable:
        return False


def _scope_args() -> list[str]:
    """命名空间过滤：空 = 全部命名空间。"""
    namespace = str(settings.K8S_NAMESPACE or "").strip()
    return ["-n", namespace] if namespace else ["--all-namespaces"]


def _items(raw: str, kind: str) -> list[dict]:
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise K8sUnavailable(f"{kind} 输出不是合法 JSON: {exc}") from exc
    items = payload.get("items")
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _meta(item: dict) -> tuple[str, str, dict]:
    meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    namespace = str(meta.get("namespace") or "")
    name = str(meta.get("name") or "")
    return namespace, name, meta


def _terminated_reason(container_status: dict) -> str | None:
    state = container_status.get("state") if isinstance(container_status.get("state"), dict) else {}
    terminated = state.get("terminated") if isinstance(state.get("terminated"), dict) else {}
    if terminated.get("reason"):
        return str(terminated["reason"])
    last = container_status.get("lastState") if isinstance(container_status.get("lastState"), dict) else {}
    last_terminated = last.get("terminated") if isinstance(last.get("terminated"), dict) else {}
    return str(last_terminated["reason"]) if last_terminated.get("reason") else None


def _waiting_reason(container_status: dict) -> str | None:
    state = container_status.get("state") if isinstance(container_status.get("state"), dict) else {}
    waiting = state.get("waiting") if isinstance(state.get("waiting"), dict) else {}
    return str(waiting["reason"]) if waiting.get("reason") else None


def _last_exit_reason(reasons: Iterable[str]) -> str | None:
    mapped = []
    for reason in reasons:
        if reason == "OOMKilled":
            return "OOMKilled"
        if reason in {"Error", "RunContainerError"}:
            mapped.append("Error")
        elif reason:
            mapped.append(reason)
    for candidate in ("Error", "ContainerCannotRun", "Completed"):
        if candidate in mapped:
            return candidate
    return mapped[0] if mapped else None


def collect_pods() -> tuple[dict[str, Any], list[str]]:
    values: dict[str, Any] = {}
    notes: list[str] = []
    try:
        items = _items(_run(["get", "pods", *_scope_args(), "-o", "json"]), "pods")
    except K8sUnavailable as exc:
        return values, [f"K8s Pods 采集失败: {exc}"]
    if not items:
        return values, ["K8s 未返回 Pod，集群可能为空或无权限"]

    terminated: list[str] = []
    restart_max = 0
    waiting: list[str] = []
    not_ready = 0
    evicted = False
    network_flags: list[bool] = []
    sidecar_flags: list[bool] = []
    expected_digests = _expected_digests()
    for pod in items:
        namespace, name, _ = _meta(pod)
        key = f"{namespace}/{name}" if namespace else name
        status = pod.get("status") if isinstance(pod.get("status"), dict) else {}
        phase = str(status.get("phase") or "")
        if phase:
            values[f"k.pod.phase{{{key}}}"] = phase
        if str(status.get("reason") or "") == "Evicted":
            evicted = True
            values[f"k.pod.reason{{{key}}}"] = "Evicted"
        conditions = status.get("conditions")
        conditions = conditions if isinstance(conditions, list) else []
        by_type = {str(cond.get("type")): str(cond.get("status"))
                   for cond in conditions if isinstance(cond, dict)}
        # 网络就绪用 kubelet 的 PodReadyToStartContainers 条件（1.29+）；没有该条件时保持未知
        if "PodReadyToStartContainers" in by_type:
            network_ready = by_type["PodReadyToStartContainers"] == "True"
            values[f"k.pod.network_ready{{{key}}}"] = network_ready
            network_flags.append(network_ready)
        containers = status.get("containerStatuses")
        containers = containers if isinstance(containers, list) else []
        ready = sum(1 for item_status in containers
                    if isinstance(item_status, dict) and item_status.get("ready") is True)
        if containers:
            values[f"k.pod.ready_ratio{{{key}}}"] = ready / len(containers)
            if ready < len(containers):
                not_ready += 1
        sidecars = [item_status for item_status in containers
                    if isinstance(item_status, dict)
                    and _SIDECAR_PATTERN.search(str(item_status.get("name") or ""))]
        if sidecars:
            sidecar_ready = all(item.get("ready") is True for item in sidecars)
            values[f"k.pod.sidecar_ready{{{key}}}"] = sidecar_ready
            sidecar_flags.append(sidecar_ready)
        for container_status in containers:
            if not isinstance(container_status, dict):
                continue
            restart_count = container_status.get("restartCount")
            if isinstance(restart_count, int) and not isinstance(restart_count, bool):
                values[f"k.container.restart_count{{{key}}}"] = float(restart_count)
                restart_max = max(restart_max, restart_count)
            reason = _terminated_reason(container_status)
            if reason:
                terminated.append(reason)
                values[f"k.container.terminated_reason{{{key}}}"] = reason
            pending = _waiting_reason(container_status)
            if pending:
                waiting.append(pending)
                values[f"k.pod.waiting_reason{{{key}}}"] = pending
            if expected_digests:
                _compare_digest(values, container_status, expected_digests)

    no_oom = [reason for reason in terminated if reason == "OOMKilled"]
    if no_oom:
        values["k.container.oom_killed.any"] = True
        values["k.container.terminated_reason"] = no_oom[0]
    elif terminated:
        values["k.container.oom_killed.any"] = False
        values["k.container.terminated_reason"] = terminated[0]
    last_exit = _last_exit_reason(terminated)
    if last_exit:
        values["k.container.last_exit_reason"] = last_exit
    if restart_max:
        values["k.container.restart_count"] = float(restart_max)
    if waiting:
        priority = next((reason for reason in _WAITING_PRIORITY if reason in waiting),
                        waiting[0])
        values["k.pod.waiting_reason"] = priority
    if not_ready:
        values["k.pod.not_ready_count"] = float(not_ready)
    if network_flags:
        values["k.pod.network_ready"] = all(network_flags)
    if sidecar_flags:
        values["k.pod.sidecar_ready"] = all(sidecar_flags)
    if evicted:
        values["k.pod.reason"] = "Evicted"
    return values, notes


def _expected_digests() -> dict[str, str]:
    raw = str(settings.K8S_EXPECTED_IMAGE_DIGESTS or "").strip()
    if not raw.startswith("{"):
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(value, dict):
        return {}
    return {str(key): str(digest) for key, digest in value.items()
            if str(key).strip() and str(digest).strip()}


def _image_digest(container_status: dict) -> tuple[str, str | None]:
    """返回 (镜像引用, sha256 摘要)；imageID 可能是裸 sha256、repo@sha256 两种形态。"""
    image = str(container_status.get("image") or "")
    image_id = str(container_status.get("imageID") or "").strip()
    if image_id.startswith("sha256:"):
        return image, image_id.split("sha256:", 1)[1].strip()
    for source in (image_id, image):
        if "@sha256:" in source:
            return image, source.split("@sha256:", 1)[1].strip()
    return image, None


def _image_repo(image: str) -> str:
    ref = image.split("@")[0]
    last = ref.rsplit("/", 1)[-1]
    if ":" in last:
        ref = ref.rsplit(":", 1)[0]
    return ref


def _repo_matches(image: str, key: str) -> bool:
    repo = _image_repo(image)
    if repo == key or repo.startswith(key + "/") or repo.endswith("/" + key):
        return True
    # 期望表允许只写镜像短名（如 nginx），此时用仓库最后一段比对
    return repo.rsplit("/", 1)[-1] == key


def _compare_digest(values: dict[str, Any], container_status: dict,
                    expected: dict[str, str]) -> None:
    image, digest = _image_digest(container_status)
    if not image or not digest:
        return
    for repo, expected_value in expected.items():
        if not _repo_matches(image, repo):
            continue
        expected_digest = expected_value.split("sha256:", 1)[-1].strip()
        values[f"k.image.digest{{{repo}}}"] = f"sha256:{digest}"
        if expected_digest and expected_digest != digest:
            values["k.image.digest_mismatch"] = True
            values["k.image.digest_detail"] = f"{repo}: 运行 {digest[:12]} ≠ 期望 {expected_digest[:12]}"
        else:
            values.setdefault("k.image.digest_mismatch", False)
        return


def _event_message(event: dict) -> str:
    message = str(event.get("message") or "").strip()
    note = str(event.get("note") or "").strip()
    if note and note not in message:
        message = f"{message}；{note}" if message else note
    return message


def _event_order(event: dict) -> str:
    for key in ("lastTimestamp", "eventTime", "firstTimestamp"):
        value = str(event.get(key) or "").strip()
        if value:
            return value
    series = event.get("series")
    if isinstance(series, dict):
        return str(series.get("lastObservedTime") or "")
    return ""


def collect_events() -> tuple[dict[str, Any], list[str]]:
    values: dict[str, Any] = {}
    try:
        items = _items(_run(["get", "events", *_scope_args(), "-o", "json"]), "events")
    except K8sUnavailable as exc:
        return values, [f"K8s Events 采集失败: {exc}"]
    abnormal = []
    for event in items:
        reason = str(event.get("reason") or "")
        message = _event_message(event)
        if reason not in _EVENT_REASONS and not any(marker in message for marker in
                                                   (*_PROBE_MARKERS, *_IMAGE_MARKERS)):
            continue
        abnormal.append({"reason": reason, "message": message, "at": _event_order(event)})
    if not abnormal:
        return values, []
    abnormal.sort(key=lambda item: item["at"])
    latest = abnormal[-1]
    if latest["reason"]:
        values["k.pod.event.reason"] = latest["reason"]

    # 按类别保留每类最新一条：事件多时（如集群自身镜像拉取失败刷屏）不能把
    # 调度/探针/配额类消息挤出截断窗口，否则规则会误判为 unknown。
    def category(item: dict) -> int:
        reason, message = item["reason"], item["message"]
        if reason == "FailedScheduling":
            return 0
        if reason == "CreateContainerConfigError" or "configmap" in message or "secret" in message:
            return 1
        if reason in {"FailedMount", "FailedAttachVolume"} or "MountVolume" in message:
            return 2
        if any(marker in message for marker in _PROBE_MARKERS):
            return 3
        if "exceeded quota" in message or "LimitRange" in message:
            return 4
        if any(marker in message for marker in _IMAGE_MARKERS):
            return 5
        return 6

    newest_by_category: dict[int, str] = {}
    for item in abnormal:  # 升序遍历，同类后写覆盖前写 → 每类保留最新
        if item["message"]:
            newest_by_category[category(item)] = item["message"]
    messages = [newest_by_category[key] for key in sorted(newest_by_category)]
    if messages:
        values["k.pod.event.message"] = "；".join(messages)[:_MAX_MESSAGE]
    joined = " ".join(messages)
    if any(marker in joined for marker in ("401", "403", "unauthorized",
                                           "authentication required")):
        values["k.image.pull_status"] = "unauthorized"
    return values, []


def collect_nodes() -> tuple[dict[str, Any], list[str]]:
    values: dict[str, Any] = {}
    try:
        items = _items(_run(["get", "nodes", "-o", "json"]), "nodes")
    except K8sUnavailable as exc:
        return values, [f"K8s Nodes 采集失败: {exc}"]
    if not items:
        return values, []
    ready_flags: list[bool] = []
    runtime_versions: list[str] = []
    for node in items:
        status = node.get("status") if isinstance(node.get("status"), dict) else {}
        conditions = status.get("conditions")
        conditions = conditions if isinstance(conditions, list) else []
        by_type = {str(cond.get("type")): str(cond.get("status"))
                   for cond in conditions if isinstance(cond, dict)}
        ready_message = next((str(cond.get("message") or "") for cond in conditions
                              if isinstance(cond, dict) and cond.get("type") == "Ready"), "")
        if "Ready" in by_type:
            ready_flags.append(by_type["Ready"] == "True")
        runtime_version = str((status.get("nodeInfo") or {}).get("containerRuntimeVersion") or "")
        if runtime_version:
            runtime_versions.append(runtime_version)
        # 只在有明确证据（NotReady 且消息指向运行时）时判运行时异常，避免把网络/磁盘问题算成运行时
        lowered = ready_message.lower()
        if by_type.get("Ready") == "False" and any(
                marker in lowered for marker in ("container runtime", "runc", "containerd",
                                                 "cri", "runtime not ready")):
            values["k.runtime.healthy"] = False
            values["k.runtime.status"] = ready_message[:200]
        if by_type.get("MemoryPressure") == "True":
            values["k.node.memory_pressure"] = True
        if by_type.get("DiskPressure") == "True":
            values["k.node.disk_pressure"] = True
        if by_type.get("PIDPressure") == "True":
            values["k.node.pid_pressure"] = True
    if ready_flags:
        values.setdefault("k.node.ready", all(ready_flags))
        values.setdefault("k.node.memory_pressure", False)
        values.setdefault("k.node.disk_pressure", False)
        values.setdefault("k.node.pid_pressure", False)
    if runtime_versions and "k.runtime.status" not in values:
        values["k.runtime.status"] = runtime_versions[0]
    return values, []


def collect_endpoints() -> tuple[dict[str, Any], list[str]]:
    values: dict[str, Any] = {}
    notes: list[str] = []
    try:
        endpoints = _items(_run(["get", "endpoints", *_scope_args(), "-o", "json"]), "endpoints")
        services = _items(_run(["get", "services", *_scope_args(), "-o", "json"]), "services")
        pods = _items(_run(["get", "pods", *_scope_args(), "-o", "json"]), "pods")
    except K8sUnavailable as exc:
        return values, [f"K8s Endpoints 采集失败: {exc}"]

    counts = []
    for item in endpoints:
        subsets = item.get("subsets")
        subsets = subsets if isinstance(subsets, list) else []
        addresses = sum(len(subset.get("addresses") or []) for subset in subsets
                        if isinstance(subset, dict))
        not_ready = sum(len(subset.get("notReadyAddresses") or []) for subset in subsets
                        if isinstance(subset, dict))
        counts.append(addresses + not_ready)
    if counts:
        values["k.endpoints.count"] = float(min(counts))

    pod_labels: dict[str, list[dict]] = {}
    for pod in pods:
        namespace, _, meta = _meta(pod)
        labels = meta.get("labels") if isinstance(meta.get("labels"), dict) else {}
        pod_labels.setdefault(namespace, []).append(labels)

    mismatch = False
    for service in services:
        spec = service.get("spec") if isinstance(service.get("spec"), dict) else {}
        selector = spec.get("selector") if isinstance(spec.get("selector"), dict) else {}
        if not selector:
            continue  # ExternalName / 无选择器的服务不参与判定
        namespace, name, _ = _meta(service)
        endpoints_for_service = next(
            (item for item in endpoints
             if _meta(item)[0] == namespace and _meta(item)[1] == name), None)
        if endpoints_for_service is None:
            continue
        subsets = endpoints_for_service.get("subsets")
        subsets = subsets if isinstance(subsets, list) else []
        has_address = any((subset.get("addresses") or []) for subset in subsets
                          if isinstance(subset, dict))
        if has_address:
            continue
        labels = pod_labels.get(namespace, [])
        matched = any(all(candidate.get(key) == value for key, value in selector.items())
                      for candidate in labels if isinstance(candidate, dict))
        if not matched:
            mismatch = True
            break
    if mismatch:
        values["k.service.selector_mismatch"] = True
    return values, notes


def collect_pvc() -> tuple[dict[str, Any], list[str]]:
    values: dict[str, Any] = {}
    try:
        items = _items(_run(["get", "pvc", *_scope_args(), "-o", "json"]), "pvc")
    except K8sUnavailable as exc:
        return values, [f"K8s PVC 采集失败: {exc}"]
    phases: list[str] = []
    for item in items:
        namespace, name, _ = _meta(item)
        phase = str((item.get("status") or {}).get("phase") or "")
        if phase:
            phases.append(phase)
            key = f"{namespace}/{name}" if namespace else name
            values[f"k.pvc.status{{{key}}}"] = phase
    if "Lost" in phases:
        values["k.pvc.status"] = "Lost"
    elif "Pending" in phases:
        values["k.pvc.status"] = "Pending"
    elif phases:
        values["k.pvc.status"] = "Bound"
    return values, []


def collect_ingress() -> tuple[dict[str, Any], list[str]]:
    """Ingress 规则（host/路径）与逐路径后端服务健康。

    `k.ingress.route_matched` / `k.ingress.backend_ok` 需要"请求 URL"与"规则"两侧
    信息，由快照层按命中路径派生（adapters._apply_ingress_route）；这里只提供规则
    结构与每个后端的健康事实，避免把别的 Ingress 的后端异常算到本次请求头上。
    """
    values: dict[str, Any] = {}
    try:
        items = _items(_run(["get", "ingress", *_scope_args(), "-o", "json"]), "ingress")
    except K8sUnavailable:
        return values, []  # 无 Ingress 资源类型或无权限 → 未知，不报错
    if not items:
        return values, []

    raw_rules: list[dict[str, Any]] = []
    backends: set[str] = set()
    for item in items:
        namespace, _, _ = _meta(item)
        spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}
        for rule in spec.get("rules") or []:
            if not isinstance(rule, dict):
                continue
            http_part = rule.get("http") if isinstance(rule.get("http"), dict) else {}
            paths: list[dict[str, str]] = []
            for path_item in http_part.get("paths") or []:
                if not isinstance(path_item, dict):
                    continue
                backend = path_item.get("backend")
                service = backend.get("service") if isinstance(backend, dict) else {}
                name = str((service or {}).get("name") or "")
                ref = f"{namespace}/{name}" if name else ""
                paths.append({"path": str(path_item.get("path") or "/"), "backend": ref})
                if ref:
                    backends.add(ref)
            raw_rules.append({"host": str(rule.get("host") or ""),
                              "paths": paths or [{"path": "/", "backend": ""}]})
        default_backend = spec.get("defaultBackend") or spec.get("backend")
        if isinstance(default_backend, dict):
            service = default_backend.get("service")
            name = str((service or {}).get("name") or "")
            if name:
                backends.add(f"{namespace}/{name}")

    services: set[str] = set()
    serving: dict[str, bool] = {}
    if backends:
        try:
            services = {f"{_meta(row)[0]}/{_meta(row)[1]}"
                        for row in _items(_run(["get", "services", *_scope_args(), "-o", "json"]), "services")}
            for endpoint in _items(_run(["get", "endpoints", *_scope_args(), "-o", "json"]), "endpoints"):
                namespace, name, _ = _meta(endpoint)
                subsets = endpoint.get("subsets") if isinstance(endpoint.get("subsets"), list) else []
                serving[f"{namespace}/{name}"] = any(
                    (subset.get("addresses") or []) for subset in subsets
                    if isinstance(subset, dict))
        except K8sUnavailable:
            # 后端健康拿不到就不给 backend_ok，保持 unknown
            services, serving = set(), {}

    rules: list[dict[str, Any]] = []
    broken: list[str] = []
    for rule in raw_rules:
        paths = []
        for path_entry in rule["paths"]:
            ref = path_entry["backend"]
            backend_ok = None
            if ref and services:
                backend_ok = ref in services and bool(serving.get(ref))
                if not backend_ok:
                    broken.append(ref)
            paths.append({"path": path_entry["path"], "backend": ref,
                          "backend_ok": backend_ok})
        rules.append({"host": rule["host"], "paths": paths})

    values["k.ingress.rules"] = rules
    values["k.ingress.rule_count"] = float(len(rules))
    hosts = sorted({str(rule["host"]) for rule in rules if rule["host"]})
    if hosts:
        values["k.ingress.hosts"] = hosts
    if broken:
        values["k.ingress.backend_broken"] = sorted(set(broken))
    return values, []


def collect_coredns() -> tuple[dict[str, Any], list[str]]:
    values: dict[str, Any] = {}
    try:
        items = _items(_run(["get", "pods", "-n", "kube-system", "-o", "json"]), "pods")
    except K8sUnavailable as exc:
        return values, []  # 无权限看 kube-system 时按未知处理，不报错
    targets = []
    for pod in items:
        _, name, meta = _meta(pod)
        labels = meta.get("labels") if isinstance(meta.get("labels"), dict) else {}
        if labels.get("k8s-app") == "kube-dns" or "coredns" in name:
            targets.append(pod)
    if not targets:
        return values, []
    ready = True
    for pod in targets:
        status = pod.get("status") if isinstance(pod.get("status"), dict) else {}
        statuses = status.get("containerStatuses")
        statuses = statuses if isinstance(statuses, list) else []
        if not statuses or any(not (item.get("ready") is True) for item in statuses
                               if isinstance(item, dict)):
            ready = False
    values["k.coredns.ready"] = ready
    return values, []


def collect_controlplane() -> tuple[dict[str, Any], list[str]]:
    values: dict[str, Any] = {}
    binary = _kubectl()
    if shutil.which(binary) is None:
        return values, []
    try:
        completed = subprocess.run(
            [binary, "get", "--raw", "/readyz"], capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            timeout=int(settings.K8S_TIMEOUT_SECONDS or 15), check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return values, []
    body = (completed.stdout or "").strip()
    if completed.returncode == 0 and body.startswith("ok"):
        values["k.controlplane.healthy"] = True
    elif completed.returncode != 0 and ("[-]" in body or "failed" in body.lower()):
        values["k.controlplane.healthy"] = False
    return values, []


def collect_hpa() -> tuple[dict[str, Any], list[str]]:
    values: dict[str, Any] = {}
    try:
        items = _items(_run(["get", "hpa", *_scope_args(), "-o", "json"]), "hpa")
    except K8sUnavailable:
        return values, []
    if not items:
        return values, []
    status_ok = True
    failed_reason = ""
    current: list[float] = []
    desired: list[float] = []
    minimum: list[float] = []
    maximum: list[float] = []
    for item in items:
        status = item.get("status") if isinstance(item.get("status"), dict) else {}
        spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}
        replicas = status.get("currentReplicas", status.get("replicas"))
        if isinstance(replicas, int) and not isinstance(replicas, bool):
            current.append(float(replicas))
        if isinstance(status.get("desiredReplicas"), int):
            desired.append(float(status["desiredReplicas"]))
        if isinstance(spec.get("minReplicas"), int):
            minimum.append(float(spec["minReplicas"]))
        if isinstance(spec.get("maxReplicas"), int):
            maximum.append(float(spec["maxReplicas"]))
        for condition in status.get("conditions") or []:
            if not isinstance(condition, dict):
                continue
            if condition.get("status") != "False":
                continue
            if condition.get("type") in {"ScalingActive", "AbleToScale"}:
                status_ok = False
                failed_reason = failed_reason or str(
                    condition.get("reason") or condition.get("type") or "")
    values["k.hpa.status_ok"] = status_ok
    if current:
        values["k.hpa.current_replicas"] = max(current)
    if desired:
        values["k.hpa.desired_replicas"] = max(desired)
    if current and desired and max(current) == max(desired):
        values["k.hpa.not_scaling"] = True
    if failed_reason:
        values["k.hpa.failed_reason"] = failed_reason
    if minimum:
        values["k.hpa.min_replicas"] = max(minimum)
    if maximum:
        values["k.hpa.max_replicas"] = max(maximum)
    return values, []


def _kube_system_pods() -> list[tuple[str, dict]]:
    try:
        items = _items(_run(["get", "pods", "-n", "kube-system", "-o", "json"]), "pods")
    except K8sUnavailable:
        return []
    rows: list[tuple[str, dict]] = []
    for pod in items:
        _, name, meta = _meta(pod)
        if name:
            rows.append((name, meta))
    return rows


def _tail_logs(name: str, tail: int = 80) -> str:
    try:
        return _run(["logs", "-n", "kube-system", name, f"--tail={tail}"])
    except K8sUnavailable:
        return ""


def collect_component_logs() -> tuple[dict[str, Any], list[str]]:
    """CNI / 网格注入器日志（默认关闭，只读 kubectl logs）。"""
    values: dict[str, Any] = {}
    if not settings.K8S_COMPONENT_LOGS_ENABLED:
        return values, []
    rows = _kube_system_pods()
    if not rows:
        return values, []
    cni_pods = [name for name, _ in rows if _CNI_PATTERN.search(name)]
    injector_pods = [name for name, _ in rows if _INJECTOR_PATTERN.search(name)]
    cni_logs = [text for name in cni_pods[:2] if (text := _tail_logs(name))]
    if cni_logs:
        values["k.cni.log"] = "\n".join(cni_logs)[-_MAX_MESSAGE:]
    injector_logs = [text for name in injector_pods[:2] if (text := _tail_logs(name))]
    if injector_logs:
        values["k.injector.log"] = "\n".join(injector_logs)[-_MAX_MESSAGE:]
    return values, []


def _metric_value(text: str, name: str) -> float | None:
    pattern = re.compile(
        rf"^{re.escape(name)}(?:\{{[^}}]*\}})?\s+([0-9.eE+-]+)$", re.MULTILINE)
    match = pattern.search(text)
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def _metric_quantile(text: str, name: str, quantile: str = "0.99") -> float | None:
    pattern = re.compile(
        rf"^{re.escape(name)}\{{[^}}]*quantile=\"{re.escape(quantile)}\"[^}}]*\}}\s+([0-9.eE+-]+)$",
        re.MULTILINE)
    match = pattern.search(text)
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def collect_etcd() -> tuple[dict[str, Any], list[str]]:
    """可选 etcd 指标：两次抓取求 leader 变化量，fsync 取 p99。

    只读 HTTP；未配置端点时返回空，规则保持 unknown。
    """
    url = str(settings.K8S_ETCD_METRICS_URL or "").strip()
    if not url:
        return {}, []

    def fetch() -> str:
        request = urllib.request.Request(url)
        token = str(settings.K8S_ETCD_TOKEN or "").strip()
        if token:
            request.add_header("Authorization", f"Bearer {token}")
        context = None if settings.K8S_ETCD_VERIFY_TLS else ssl._create_unverified_context()
        with urllib.request.urlopen(
                request, timeout=float(settings.K8S_TIMEOUT_SECONDS or 15),
                context=context) as response:
            return response.read().decode("utf-8", "replace")

    try:
        first = fetch()
        leader_first = _metric_value(first, "etcd_server_leader_changes_seen_total")
        fsync = _metric_quantile(first, "etcd_disk_wal_fsync_duration_seconds", "0.99")
        started = time.time()
        time.sleep(3)
        second = fetch()
        leader_second = _metric_value(second, "etcd_server_leader_changes_seen_total")
        finished = time.time()
    except Exception as exc:
        return {}, [f"etcd 指标采集失败: {exc}"]

    values: dict[str, Any] = {}
    if leader_first is not None and leader_second is not None:
        values["k.etcd.leader_changes"] = {
            "samples": [[started, leader_first], [finished, leader_second]]}
    if fsync is not None:
        values["k.etcd.fsync_ms"] = fsync * 1000
    return values, []


def collect_k8s() -> tuple[dict[str, Any], list[str]]:
    """汇总各子采集；单项失败只记说明，不丢弃其余结果。"""
    values: dict[str, Any] = {}
    notes: list[str] = []
    for collector in (collect_pods, collect_events, collect_nodes, collect_endpoints,
                      collect_pvc, collect_ingress, collect_coredns, collect_controlplane,
                      collect_hpa, collect_component_logs, collect_etcd):
        sub_values, sub_notes = collector()
        values.update(sub_values)
        notes.extend(sub_notes)
    return values, notes
