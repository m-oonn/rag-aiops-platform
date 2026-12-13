"""主机指标采集（Prometheus 直连，字段名与台账规格一致）。

只采集**白名单内的固定表达式**，不接受任意 PromQL：诊断链路需要的是可复现的
字段值，而不是让模型自由发挥查询语句。表达式与
docs/fault-taxonomy-fields-20261211.md 的字段一一对应。

node-exporter 若跑在容器里（本机 docker/prometheus 就是这种），filesystem 类指标
只反映容器内挂载点，此时相应字段会缺失——按规格记为 unknown，不当作正常。
"""

from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from typing import Any

# 字段 → PromQL。键与规则包里的 field 完全一致。
HOST_METRIC_QUERIES: dict[str, str] = {
    "m.cpu.util": '100 - (avg(rate(node_cpu_seconds_total{mode="idle"}[1m])) * 100)',
    "m.mem.avail_ratio": "avg(node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes)",
    "m.fd.used_ratio": "avg(node_filefd_allocated / node_filefd_maximum)",
    "m.ntp.offset_ms": "max(abs(node_timex_offset_seconds) * 1000)",
    "m.disk.util{/}": "max(rate(node_disk_io_time_seconds_total[1m]))",
    "m.disk.io_await{/}": (
        "max(rate(node_disk_io_time_weighted_seconds_total[1m])"
        " / clamp_min(rate(node_disk_reads_completed_total[1m])"
        " + rate(node_disk_writes_completed_total[1m]), 0.001)) * 1000"
    ),
    "m.disk.fs_used_ratio{/}": (
        'max(1 - node_filesystem_avail_bytes{mountpoint="/",fstype!~"tmpfs|overlay|squashfs"}'
        ' / node_filesystem_size_bytes{mountpoint="/",fstype!~"tmpfs|overlay|squashfs"})'
    ),
    "m.disk.inode_used_ratio{/}": (
        'max(1 - node_filesystem_files_free{mountpoint="/",fstype!~"tmpfs|overlay|squashfs"}'
        ' / node_filesystem_files{mountpoint="/",fstype!~"tmpfs|overlay|squashfs"})'
    ),
    "m.mem.oom_kill_delta": "max(increase(node_vmstat_oom_kill[30m]))",
    # 网络栈内部状态（node-exporter netstat/sockstat）
    "m.tcp.timewait_count": "max(node_sockstat_TCP_tw)",
    "m.tcp.listen_overflow": "max(node_netstat_TcpExt_ListenOverflows)",
    "m.tcp.listen_drops": "max(node_netstat_TcpExt_ListenDrops)",
    "m.tcp.curr_estab": "max(node_netstat_Tcp_CurrEstab)",
    "m.tcp.retrans_ratio": (
        "max(rate(node_netstat_Tcp_RetransSegs[1m])"
        " / clamp_min(rate(node_netstat_Tcp_OutSegs[1m]), 0.001))"
    ),
}

LOAD_RATIO_QUERY = (
    'max(node_load1) / max(count by (instance) (node_cpu_seconds_total{mode="idle"}))'
)


def _get(base_url: str, path: str, params: dict, timeout: float) -> dict:
    url = f"{base_url.rstrip('/')}{path}?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(url, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if payload.get("status") != "success":
        raise ValueError(f"Prometheus 返回非成功状态: {payload.get('status')}")
    return payload["data"]


def query_series(base_url: str, expression: str, *, window_minutes: int = 5,
                 step: int = 15, timeout: float = 5.0) -> list[list[float]]:
    """区间查询；多序列按时间戳取均值合并（同一 exporter 被重复抓取时一致）。"""
    now = int(time.time())
    data = _get(base_url, "/api/v1/query_range", {
        "query": expression, "start": now - window_minutes * 60, "end": now, "step": step,
    }, timeout)
    merged: dict[float, list[float]] = {}
    for series in data.get("result", []):
        for timestamp, value in series.get("values", []):
            try:
                merged.setdefault(float(timestamp), []).append(float(value))
            except (TypeError, ValueError):
                continue
    return [[timestamp, sum(values) / len(values)] for timestamp, values in sorted(merged.items())]


def query_scalar(base_url: str, expression: str, *, timeout: float = 5.0) -> float | None:
    data = _get(base_url, "/api/v1/query", {"query": expression}, timeout)
    result = data.get("result") or []
    try:
        return float(result[0]["value"][1])
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def collect_host_metrics(base_url: str, *, window_minutes: int = 5, step: int = 15,
                         timeout: float = 5.0) -> tuple[dict[str, Any], list[str]]:
    """返回 ({字段: {"samples": [...]}}, 采集失败说明)。失败字段直接缺席。"""
    values: dict[str, Any] = {}
    notes: list[str] = []
    if not base_url:
        return values, ["未配置 PROMETHEUS_URL，主机指标未采集"]
    for field, expression in HOST_METRIC_QUERIES.items():
        try:
            samples = query_series(base_url, expression, window_minutes=window_minutes,
                                   step=step, timeout=timeout)
        except Exception as exc:  # 单字段失败不影响其余字段
            notes.append(f"{field} 采集失败: {exc}")
            continue
        if samples:
            values[field] = {"samples": samples}
    try:
        ratio = query_scalar(base_url, LOAD_RATIO_QUERY, timeout=timeout)
    except Exception as exc:
        notes.append(f"m.load.ratio 采集失败: {exc}")
    else:
        if ratio is not None:
            values["m.load.ratio"] = ratio
    return values, notes
