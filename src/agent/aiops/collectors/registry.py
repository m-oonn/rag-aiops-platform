"""注册中心只读核对（M37）：Consul / Nacos。

只读接口：
- Consul：`/v1/status/leader`（leader 为空 = 无主）与
  `/v1/health/service/{name}?passing=true`（只数健康实例）；
- Nacos：`/nacos/v1/console/health/readiness` 与
  `/nacos/v1/ns/instance/list?serviceName=...`。

没配 `REGISTRY_SERVICE` 时只判健康、不数实例——空集群不等于故障。
连不上按"不健康"记录（这正是要发现的故障），但实例数保持 unknown。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

from src.settings import settings


def _get(url: str, timeout: float, token: str = "") -> tuple[int, str]:
    headers = {"X-Consul-Token": token} if token else {}
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read(65536).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, ""


def _consul_leader(base: str, timeout: float, token: str) -> bool:
    status, body = _get(f"{base}/v1/status/leader", timeout, token)
    if status != 200:
        return False
    try:
        return bool(str(json.loads(body) or "").strip())
    except ValueError:
        return False


def _consul_instances(base: str, service: str, timeout: float, token: str) -> float:
    status, body = _get(f"{base}/v1/health/service/{service}?passing=true", timeout, token)
    if status != 200:
        raise RuntimeError(f"实例列表返回 {status}")
    data = json.loads(body)
    if not isinstance(data, list):
        raise RuntimeError("实例列表返回结构异常")
    return float(len(data))


def _nacos_ready(base: str, timeout: float, token: str) -> bool:
    status, body = _get(f"{base}/nacos/v1/console/health/readiness", timeout, token)
    return status == 200 and "down" not in body.lower()


def _nacos_instances(base: str, service: str, timeout: float, token: str) -> float:
    status, body = _get(f"{base}/nacos/v1/ns/instance/list?serviceName={service}", timeout, token)
    if status != 200:
        raise RuntimeError(f"实例列表返回 {status}")
    data = json.loads(body)
    hosts = data.get("hosts") if isinstance(data, dict) else None
    if not isinstance(hosts, list):
        raise RuntimeError("实例列表返回结构异常")
    return float(len(hosts))


def collect_registry() -> tuple[dict[str, Any], list[str]]:
    """返回 (字段, 说明)。字段名与规则包 x.registry.* 对齐。"""
    if not settings.REGISTRY_EVIDENCE_ENABLED:
        return {}, []
    base = str(settings.REGISTRY_URL or "").strip().rstrip("/")
    if not base:
        return {}, ["未配置 REGISTRY_URL，注册中心状态未采集"]
    kind = str(settings.REGISTRY_KIND or "consul").strip().lower()
    if kind not in {"consul", "nacos"}:
        return {}, [f"未支持的注册中心类型: {kind}"]
    timeout = float(settings.REGISTRY_TIMEOUT_SECONDS or 5.0)
    token = str(settings.REGISTRY_TOKEN or "")
    service = str(settings.REGISTRY_SERVICE or "").strip()

    try:
        healthy = (_consul_leader(base, timeout, token) if kind == "consul"
                   else _nacos_ready(base, timeout, token))
    except Exception as exc:
        return {"x.registry.healthy": False}, [f"注册中心健康查询失败: {exc}"]

    values: dict[str, Any] = {"x.registry.healthy": healthy}
    notes: list[str] = []
    if service:
        try:
            count = (_consul_instances(base, service, timeout, token) if kind == "consul"
                     else _nacos_instances(base, service, timeout, token))
        except Exception as exc:
            notes.append(f"注册中心实例列表查询失败: {exc}")
        else:
            values["x.registry.instance_count"] = count
    return values, notes
