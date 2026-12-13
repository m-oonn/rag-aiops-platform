"""缓存（Redis）证据采集：走 docker exec redis-cli INFO，只读。

为什么用容器内 CLI：本机与容器部署两种形态都能用，且不需要引入 redis 客户端
依赖；诊断链路只读 INFO，不写入、不删除键。

采样两次（默认间隔 2 秒）以得到窗口增量：淘汰数、命中率下滑都是速率型事实，
单次累计值无法判断"现在是否在恶化"。
"""

from __future__ import annotations

import time
from typing import Any

from src.agent.aiops.collectors.docker import DockerUnavailable, collect_containers, exec_read
from src.settings import settings


def _parse_info(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, _, value = line.partition(":")
        values[key.strip()] = value.strip()
    return values


def _number(values: dict[str, str], key: str) -> float | None:
    try:
        return float(values[key])
    except (KeyError, TypeError, ValueError):
        return None


def _ratio(numerator: float | None, denominator: float | None) -> float | None:
    if numerator is None or denominator is None or denominator <= 0:
        return None
    return numerator / denominator


def _sample(container: str) -> dict[str, str]:
    return _parse_info(exec_read(container, ["redis-cli", "--no-raw", "INFO"], timeout=10))


def _bigkey_bytes(container: str, sample: int) -> float | None:
    """单次 exec 内 SCAN 抽样并逐个 MEMORY USAGE，返回最大键体积。"""
    if sample <= 0:
        return None
    script = (f"redis-cli SCAN 0 COUNT {max(sample * 2, 100)} | tail -n +2 | "
              f"head -n {sample} | while IFS= read -r k; do "
              'redis-cli MEMORY USAGE "$k" 2>/dev/null; done | '
              'grep -E "^[0-9]+$" | sort -n | tail -1')
    try:
        text = exec_read(container, ["sh", "-c", script], timeout=20).strip()
    except DockerUnavailable:
        return None
    return float(text) if text.isdigit() else None


def redis_containers() -> list[str]:
    """从运行中的容器里挑出 Redis 实例（按镜像名判断）。"""
    rows, error = collect_containers()
    if error:
        return []
    return [row["name"] for row in rows
            if row.get("state") == "running" and "redis" in str(row.get("image", "")).lower()]


def collect_redis(container: str, *, interval_seconds: float = 0.5) -> tuple[dict[str, Any], list[str]]:
    """返回 (字段, 说明)。字段名与规则包 x.cache.* 对齐。

    两次采样间隔默认 0.5 秒：够判断"当前是否在淘汰/命中率下滑"，又不会让诊断
    收尾多等 2 秒。需要更稳的窗口时由调用方显式调大。
    """
    notes: list[str] = []
    try:
        first = _sample(container)
        time.sleep(max(0.2, min(interval_seconds, 5.0)))
        second = _sample(container)
    except DockerUnavailable as exc:
        return {}, [f"Redis 采集失败({container}): {exc}"]

    values: dict[str, Any] = {}
    hits1, miss1 = _number(first, "keyspace_hits"), _number(first, "keyspace_misses")
    hits2, miss2 = _number(second, "keyspace_hits"), _number(second, "keyspace_misses")
    ratio1 = _ratio(hits1, None if hits1 is None or miss1 is None else hits1 + miss1)
    ratio2 = _ratio(hits2, None if hits2 is None or miss2 is None else hits2 + miss2)
    if ratio2 is not None:
        values["x.cache.hit_ratio"] = ratio2
    if ratio1 is not None and ratio2 is not None and ratio1 > ratio2:
        values["x.cache.hit_drop"] = ratio1 - ratio2

    evicted1, evicted2 = _number(first, "evicted_keys"), _number(second, "evicted_keys")
    if evicted1 is not None and evicted2 is not None:
        values["x.cache.evicted_delta"] = evicted2 - evicted1

    connected = _number(second, "connected_clients")
    maxclients = _number(second, "maxclients")
    conn_ratio = _ratio(connected, maxclients)
    if conn_ratio is not None:
        values["x.cache.conn_used_ratio"] = conn_ratio
    rejected = _number(second, "rejected_connections")
    if rejected is not None:
        values["x.cache.rejected_connections"] = rejected

    used, maxmemory = _number(second, "used_memory"), _number(second, "maxmemory")
    if used is not None and maxmemory:
        values["x.cache.memory_used_ratio"] = used / maxmemory

    biggest = _bigkey_bytes(container, int(settings.REDIS_BIGKEY_SAMPLE or 0))
    if biggest is not None:
        values["x.cache.value_bytes"] = biggest

    role = second.get("role")
    if role == "slave":
        lag = _number(second, "master_last_io_seconds_ago")
        if lag is not None:
            values["x.cache.repl_lag_sec"] = max(0.0, lag)

    if second.get("cluster_enabled") == "1":
        if second.get("cluster_state"):
            values["x.cache.cluster_state"] = second["cluster_state"]
        try:
            nodes = exec_read(container, ["redis-cli", "--no-raw", "CLUSTER", "NODES"],
                              timeout=10)
        except DockerUnavailable:
            nodes = ""
        if nodes.strip():
            # 迁移中的槽位在 CLUSTER NODES 里表现为 [slot->-nodeid] / [slot-<-nodeid]
            values["x.cache.migrating"] = any(
                "[" in line and ("->-" in line or "-<-" in line)
                for line in nodes.splitlines())
    if not values:
        notes.append(f"Redis 未返回可解析的 INFO 字段({container})")
    return values, notes
