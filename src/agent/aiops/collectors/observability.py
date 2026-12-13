"""可观测性自身的健康采集：Prometheus 抓取目标 + 搜索集群分片状态。

为什么需要这一层：监控链路自己坏掉时，其它证据会"看起来正常"——抓取全挂、
分片未分配，都会让诊断得出错误的"健康"结论。这两项都只读公开状态接口。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any


def _get_json(url: str, timeout: float) -> Any:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _search_totals(base_url: str, timeout: float) -> tuple[float, float] | None:
    """集群各节点查询次数与累计耗时（毫秒）之和。"""
    body = _get_json(base_url.rstrip("/") + "/_nodes/stats/indices/search", timeout)
    if not isinstance(body, dict):
        return None
    total = 0.0
    millis = 0.0
    found = False
    for node in (body.get("nodes") or {}).values():
        search = ((node or {}).get("indices") or {}).get("search") or {}
        try:
            total += float(search["query_total"])
            millis += float(search["query_time_in_millis"])
        except (KeyError, TypeError, ValueError):
            continue
        found = True
    return (total, millis) if found else None


def _search_latency(base_url: str, timeout: float,
                    interval: float = 1.0) -> tuple[dict[str, Any], list[str]]:
    """两次累计值的增量 → 窗口平均查询耗时（M35）。

    搜索延迟没有现成分位数接口，只能用累计 query_time/query_total 的窗口增量；
    窗口内没有新查询（空闲集群）时保持未知，不用累计均值顶上。空括号返回静默，
    因为"这段时间没人查"是常态，不是采集失败。
    """
    try:
        first = _search_totals(base_url, timeout)
        if first is None:
            return {}, ["搜索耗时统计返回结构异常"]
        time.sleep(max(0.2, min(interval, 3.0)))
        second = _search_totals(base_url, timeout)
    except Exception as exc:
        return {}, [f"搜索耗时统计失败: {exc}"]
    if second is None:
        return {}, ["搜索耗时统计返回结构异常"]
    queries = second[0] - first[0]
    millis = second[1] - first[1]
    if queries <= 0 or millis < 0:
        return {}, []
    return {"x.search.query_avg_ms": millis / queries}, []


def _es_count(base_url: str, index: str, field: str, start: str, end: str,
              timeout: float) -> int | None:
    payload = json.dumps({"query": {"range": {field: {"gte": start, "lt": end}}}}).encode("utf-8")
    request = urllib.request.Request(
        f"{base_url}/{index}/_count", data=payload, method="POST",
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = json.loads(response.read().decode("utf-8"))
    count = data.get("count") if isinstance(data, dict) else None
    return int(count) if isinstance(count, int) else None


def _log_ingest(base_url: str, index: str, field: str, window_minutes: int,
                timeout: float) -> tuple[dict[str, Any], list[str]]:
    """前后两个窗口的日志条数 → 摄取速率；上一窗口为 0 时不判定（空闲期不算中断）。"""
    window = timedelta(minutes=max(1, int(window_minutes)))
    now = datetime.now(timezone.utc)
    try:
        current = _es_count(base_url, index, field,
                            (now - window).isoformat(), now.isoformat(), timeout)
        previous = _es_count(base_url, index, field,
                             (now - window * 2).isoformat(), (now - window).isoformat(), timeout)
    except Exception as exc:
        return {}, [f"日志摄取统计失败: {exc}"]
    if current is None or previous is None:
        return {}, ["日志摄取统计返回结构异常"]
    if previous <= 0:
        return {}, ["前后窗口均无日志，摄取速率按未知处理（避免空闲期误报）"]
    return {"x.log.ingest_rate": current / window.total_seconds(),
            "x.log.ingest_window_count": float(current),
            "x.log.ingest_prev_count": float(previous)}, []


def collect_prometheus_targets(base_url: str, timeout: float = 5.0) -> tuple[dict[str, Any], list[str]]:
    """抓取目标健康：有目标不可用时 m.scrape.up=0，并给出不可用数量。"""
    if not base_url:
        return {}, ["未配置 PROMETHEUS_URL，抓取目标状态未采集"]
    try:
        body = _get_json(base_url.rstrip("/") + "/api/v1/targets", timeout)
    except Exception as exc:
        return {}, [f"Prometheus 抓取目标查询失败: {exc}"]
    if not isinstance(body, dict) or body.get("status") != "success":
        return {}, ["Prometheus 抓取目标返回非成功状态"]
    targets = ((body.get("data") or {}).get("activeTargets")) or []
    if not isinstance(targets, list):
        return {}, ["Prometheus 抓取目标返回结构异常"]
    down = [item for item in targets
            if isinstance(item, dict) and item.get("health") not in {"up", None}]
    return {
        "m.scrape.targets": float(len(targets)),
        "m.scrape.down_count": float(len(down)),
        "m.scrape.up": 0.0 if down else 1.0,
    }, []


def collect_search_cluster(es_url: str, timeout: float = 5.0, *,
                           log_ingest_index: str = "", log_ingest_field: str = "@timestamp",
                           log_ingest_window_minutes: int = 5) -> tuple[dict[str, Any], list[str]]:
    """搜索集群健康与未分配分片；主分片未分配才算故障，副本未分配（单节点黄）不算。

    传入 log_ingest_index 时额外统计日志摄取速率（OB03）；索引留空则跳过。
    """
    if not es_url:
        return {}, ["未配置 CLS_ES_URL，搜索集群状态未采集"]
    base = es_url.rstrip("/")
    try:
        health = _get_json(base + "/_cluster/health", timeout)
        shards = _get_json(base + "/_cat/shards?format=json&h=index,prirep,state", timeout)
    except Exception as exc:
        return {}, [f"搜索集群状态查询失败: {exc}"]
    if not isinstance(health, dict):
        return {}, ["搜索集群健康接口返回结构异常"]
    values: dict[str, Any] = {}
    if isinstance(health.get("status"), str):
        values["m.search.cluster_state"] = health["status"]
    unassigned_primary = 0
    unassigned_total = 0
    if isinstance(shards, list):
        for row in shards:
            if not isinstance(row, dict) or row.get("state") != "UNASSIGNED":
                continue
            unassigned_total += 1
            if row.get("prirep") == "p":
                unassigned_primary += 1
    values["m.search.unassigned_primary"] = float(unassigned_primary)
    values["m.search.unassigned_shards"] = float(unassigned_total)
    try:
        nodes = _get_json(base + "/_cat/nodes?format=json&h=name,master", timeout)
    except Exception:
        nodes = None
    if isinstance(nodes, list):
        masters = sum(1 for row in nodes
                      if isinstance(row, dict) and str(row.get("master") or "").strip() == "*")
        if masters:
            values["x.search.master_count"] = float(masters)
    notes: list[str] = []
    latency_values, latency_notes = _search_latency(base, timeout)
    values.update(latency_values)
    notes.extend(latency_notes)
    if log_ingest_index:
        ingest_values, ingest_notes = _log_ingest(
            base, log_ingest_index, log_ingest_field, log_ingest_window_minutes, timeout)
        values.update(ingest_values)
        notes.extend(ingest_notes)
    return values, notes


def collect_monitor_storage(prometheus_url: str,
                            timeout: float = 5.0) -> tuple[dict[str, Any], list[str]]:
    """监控自身存储（OB07）：TSDB 块占用比与 WAL 写失败。

    这些是 Prometheus 自监控指标，要求它的抓取配置里包含自身（默认 `job: prometheus`）。
    `prometheus_tsdb_retention_limit_bytes` 只有在按大小保留时才非 0，未配置时
    存储水位保持未知（不拿磁盘总量瞎除）；WAL 写失败取 5 分钟增量，代表"现在在写失败"，
    不是历史上曾经失败过。
    """
    if not prometheus_url:
        return {}, ["未配置 PROMETHEUS_URL，监控存储状态未采集"]
    from src.agent.aiops.collectors.metrics import query_scalar

    try:
        blocks = query_scalar(prometheus_url, "prometheus_tsdb_storage_blocks_bytes",
                              timeout=timeout)
        limit = query_scalar(prometheus_url, "prometheus_tsdb_retention_limit_bytes",
                             timeout=timeout)
        failed = query_scalar(prometheus_url,
                              "increase(prometheus_tsdb_wal_writes_failed_total[5m])",
                              timeout=timeout)
    except Exception as exc:
        return {}, [f"监控存储状态查询失败: {exc}"]
    values: dict[str, Any] = {}
    if blocks is not None and limit:
        values["x.monitor.storage_used_ratio"] = blocks / limit
    if failed is not None:
        values["x.monitor.write_error"] = failed
    if not values:
        return {}, ["Prometheus 未暴露 TSDB 存储指标，监控存储状态未采集"]
    return values, []


def collect_config_center_health(base_url: str, token: str = "",
                                 timeout: float = 5.0) -> tuple[dict[str, Any], list[str]]:
    """配置中心健康端点（M36）：HTTP 200 且响应未声明 DOWN 视为健康。

    通用实现：Nacos 的 readiness、Apollo 的 health、etcd 的 `/health` 都是"200=可用"
    的只读端点；连不上按不可用记录（这正是要发现的故障），不默认成健康。
    """
    url = str(base_url or "").strip()
    if not url:
        return {}, ["未配置 CONFIG_CENTER_HEALTH_URL，配置中心健康未采集"]
    headers = {"Authorization": str(token)} if token else {}
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = response.status
            body = response.read(2048).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        status, body = exc.code, ""
    except Exception as exc:
        return {"x.config_center.healthy": False}, [f"配置中心健康端点不可达: {exc}"]
    return {"x.config_center.healthy": status == 200 and "down" not in body.lower()}, []
