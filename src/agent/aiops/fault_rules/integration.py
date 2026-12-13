"""把规则判定接到诊断结果上（最小侵入）。

四件事：
- 用本轮已落盘的证据记录 + 原始工具返回文本构造字段快照；
- 按配置做确定性补采（Prometheus/Docker/Redis/RabbitMQ/MySQL/ES）；
- 采集快照落盘为可引用证据（runtime_collector），规则命中才有编号可引；
- 调规则引擎，把定位结果以 `fault_localization` 挂到 diagnosis 上。

结论层级升级（unlocated → localized_fault → confirmed_cause）都在本模块里，
条件写在对应函数上，缺证据一律不升级。
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Mapping

from src.agent.aiops import run_store
from src.agent.aiops.collectors.docker import collect_containers, collect_logs
from src.agent.aiops.collectors.metrics import collect_host_metrics
from src.agent.aiops.collectors.mysql import collect_mysql, mysql_containers
from src.agent.aiops.collectors.object_store import (
    collect_object_checksum,
    collect_object_storage,
)
from src.agent.aiops.collectors.observability import (
    collect_config_center_health,
    collect_monitor_storage,
    collect_prometheus_targets,
    collect_search_cluster,
)
from src.agent.aiops.collectors.rabbitmq import collect_rabbitmq
from src.agent.aiops.collectors.redis import collect_redis, redis_containers
from src.agent.aiops.collectors.tls import collect_tls, tls_targets
from src.agent.aiops.fault_rules.adapters import (
    _apply_observed_canary,
    build_snapshot,
    facts_from_metrics,
)
from src.agent.aiops.fault_rules.engine import diagnose, summary_markdown
from src.agent.aiops.fault_rules.model import Fact, Snapshot
from src.agent.aiops.fault_rules.pack import load_packs
from src.settings import settings

logger = logging.getLogger(__name__)

_DEFAULT_RULES = None
# 采集结果短时缓存：报告可能被多处渲染，5 秒内复用同一批数据
_COLLECT_TTL_SECONDS = 5.0
_COLLECT_CACHE: dict[str, Any] | None = None

# 字段前缀 → 采集来源；报告与证据落盘都按它归属
_FIELD_SOURCES = (
    ("k.", "docker"),
    ("m.search.", "search"),
    ("x.search.", "search"),
    ("x.log.", "search"),
    ("x.alert.", "alerts"),
    ("x.monitor.", "prometheus"),
    ("x.cache.", "redis"),
    ("x.mq.", "rabbitmq"),
    ("x.db.", "mysql"),
    ("x.audit.", "mysql"),
    ("x.storage.", "object_store"),
    ("x.checksum.", "object_store"),
    ("x.config_center.", "config_center"),
    ("x.registry.", "registry"),
    ("x.volume.", "cloud"),
    ("x.quota.", "cloud"),
    ("x.iam.", "cloud"),
    ("x.kms.", "cloud"),
    ("x.cloud_api.", "cloud"),
    ("x.region.", "cloud"),
    ("x.az.", "cloud"),
    ("x.instance.", "cloud"),
    ("x.hypervisor.", "cloud"),
    ("x.vm.", "cloud"),
    ("p.tls.", "tls"),
    ("m.", "prometheus"),
)


def default_rules():
    """规则包只加载一次：249 条规则、16 个分区，读 YAML 不应每轮重复。"""
    global _DEFAULT_RULES
    if _DEFAULT_RULES is None:
        _DEFAULT_RULES = load_packs()
    return _DEFAULT_RULES


def _source_of(field_name: str) -> str:
    for prefix, source in _FIELD_SOURCES:
        if field_name.startswith(prefix):
            return source
    return ""


def _is_abnormal_container(row: Mapping[str, Any]) -> bool:
    state = row.get("state")
    exit_code = row.get("exit_code")
    return bool(
        row.get("oom_killed")
        or row.get("health") == "unhealthy"
        or state in {"restarting", "dead"}
        or (state == "exited" and isinstance(exit_code, int) and exit_code != 0)
    )


def _abnormal_container_logs(rows: list[dict], limit: int = 2) -> list[tuple[str, str]]:
    """只拉异常容器的日志：状态异常才取证，避免把健康容器的噪声混进证据。"""
    texts: list[tuple[str, str]] = []
    for row in [item for item in rows if _is_abnormal_container(item)][:limit]:
        name = str(row.get("name") or "")
        payload = collect_logs(name, tail=100) if name else {"lines": []}
        lines = payload.get("lines") or []
        if not lines:
            continue
        header = (f"=== 容器 {name}（state={row.get('state')}, exit={row.get('exit_code')}, "
                  f"oom={bool(row.get('oom_killed'))}）===")
        texts.append(("", header + "\n" + "\n".join(str(line) for line in lines)))
    return texts


def _scalar(value: Any) -> Any:
    """落盘摘要只取标量：序列取最后一个采样值。"""
    if isinstance(value, dict) and isinstance(value.get("samples"), list) and value["samples"]:
        try:
            return float(value["samples"][-1][1])
        except (TypeError, ValueError, IndexError):
            return None
    return value


def _summary_lines(source: str, values: Mapping[str, Any], containers: list[dict]) -> list[str]:
    lines: list[str] = []
    if source == "docker":
        for row in containers:
            lines.append(
                f"{row.get('name')}: state={row.get('state')} exit={row.get('exit_code')} "
                f"oom_killed={str(bool(row.get('oom_killed'))).lower()} "
                f"restart_count={row.get('restart_count')} health={row.get('health')}")
        lines.append(f"containers={len(containers)}")
        return lines
    if source == "k8s" and "k.container.oom_killed.any" in values:
        # 与容器快照同格式，原因合同才能逐字命中 oom_killed=true
        lines.append("k8s oom_killed=" + str(bool(values["k.container.oom_killed.any"])).lower())
    for name, value in values.items():
        scalar = _scalar(value)
        if scalar is None:
            continue
        if isinstance(scalar, bool):
            scalar = str(scalar).lower()
        lines.append(f"{name}={scalar}")
    return lines


def _persist_snapshot(source: str, values: Mapping[str, Any], containers: list[dict],
                      runtime: Mapping[str, Any] | None) -> str | None:
    """把采集快照落盘成证据；没有运行上下文或写库失败时返回 None（不伪造编号）。"""
    runtime = runtime or {}
    thread_id = runtime.get("thread_id")
    if not thread_id:
        return None
    payload = {
        "facts": {name: _scalar(value) for name, value in values.items()},
        "summary_lines": _summary_lines(source, values, containers),
    }
    raw = {
        "data_source": "runtime_collector",
        "source": source,
        "target_id": runtime.get("target_id") or settings.PROBE_TARGET_ID,
        "collected_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "payload": payload,
    }
    # 证据读取端会校验 payload 哈希，必须与落盘时一致
    from src.probe.protocol import raw_hash
    raw["raw_hash"] = raw_hash(payload)
    kind = f"collect:{source}"
    try:
        recent = run_store.list_evidence(thread_id, runtime.get("user_id"))
        for row in recent:
            if (row.get("source") == "runtime_collector" and row.get("kind") == kind
                    and row.get("fresh")):
                return row["evidence_id"]
        return run_store.add_evidence(
            thread_id, runtime.get("user_id"), raw["target_id"], kind, raw,
            source="runtime_collector")
    except Exception as exc:  # 采集落盘失败要可见，但不能中断诊断
        logger.warning("采集证据落盘失败(%s): %s", source, exc)
        return None


def _persist_lines(source: str, lines: list[str], runtime: Mapping[str, Any] | None) -> str | None:
    """把文本类采集（线程转储等）落盘成证据，供规则引用与报告核验。"""
    runtime = runtime or {}
    thread_id = runtime.get("thread_id")
    if not thread_id or not lines:
        return None
    payload = {"facts": {}, "summary_lines": lines[:200]}
    raw = {
        "data_source": "runtime_collector",
        "source": source,
        "target_id": runtime.get("target_id") or settings.PROBE_TARGET_ID,
        "collected_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "payload": payload,
    }
    from src.probe.protocol import raw_hash
    raw["raw_hash"] = raw_hash(payload)
    try:
        recent = run_store.list_evidence(thread_id, runtime.get("user_id"))
        for row in recent:
            if (row.get("source") == "runtime_collector"
                    and row.get("kind") == f"collect:{source}" and row.get("fresh")):
                return row["evidence_id"]
        return run_store.add_evidence(
            thread_id, runtime.get("user_id"), raw["target_id"],
            f"collect:{source}", raw, source="runtime_collector")
    except Exception as exc:
        logger.warning("文本证据落盘失败(%s): %s", source, exc)
        return None


def _literal_value(text: str):
    import ast
    try:
        return ast.literal_eval(text)
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return None


def _walk_observation_dicts(value, depth: int = 0):
    """遍历观测原文里的全部 dict（含列表与嵌套字符串中的结构）。"""
    if depth > 8:
        return
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _walk_observation_dicts(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_observation_dicts(item, depth + 1)
    elif isinstance(value, str):
        stripped = value.strip()
        if stripped[:1] in ('{', '[', "'"):
            parsed = _literal_value(stripped)
            if parsed is not None:
                yield from _walk_observation_dicts(parsed, depth + 1)


def _iter_observation_dicts(text: str):
    """把工具返回原文解析成结构化观测：兼容 JSON、Python repr 与嵌套列表。"""
    stripped = str(text or "").strip()
    if not stripped:
        return
    parsed = _literal_value(stripped)
    if parsed is None:
        return
    yield from _walk_observation_dicts(parsed)


def _match_existing_record_id(raw_text: str,
                              records: Mapping[str, Any] | None,
                              runtime: Mapping[str, Any] | None = None) -> str | None:
    """工具返回原文若已在证据台账里（探针证据），复用该编号。

    同一份观测不应在台账存两份：探针侧已落盘的证据直接复用，只有台账里没有
    的原文才补一条 `collect:tool_output`。历史回放时证据已过期（fresh=False），
    所以除内存 records 外，还要按 (target_id, operation) 回查台账。
    """
    observations = list(_iter_observation_dicts(raw_text))
    if not observations:
        return None
    for observed in observations:
        payload = observed.get("payload")
        for evidence_id, stored in (records or {}).items():
            candidate = stored.get("payload") if isinstance(stored, dict) and "payload" in stored else stored
            if not isinstance(candidate, dict):
                continue
            if candidate == observed or (payload is not None and candidate == payload):
                return str(evidence_id)
    thread_id = (runtime or {}).get("thread_id")
    if not thread_id:
        return None
    try:
        rows = run_store.list_evidence(thread_id, (runtime or {}).get("user_id"))
    except Exception:
        return None
    for observed in observations:
        if observed.get("data_source") != "probe_target":
            continue
        target_id = str(observed.get("target_id") or "")
        operation = str(observed.get("operation") or "")
        if not (target_id and operation):
            continue
        for row in rows:
            if (str(row.get("target_id") or "") == target_id
                    and str(row.get("kind") or "") == operation):
                return str(row.get("evidence_id") or "") or None
    return None


_OBSERVATION_KEYS = frozenset({
    "data_source", "payload", "operation", "target_id", "logs", "changes", "results",
    "items", "message", "metrics", "containers", "healthy", "ports", "url", "host",
})


def _looks_like_observation(text: str) -> bool:
    """判断原文是不是"现场观测"，而不是时间戳/工具就绪核对/助手转述。

    只有落到证据台账的观测才需要编号；时间戳、计划回显、`tool_execution`
    就绪核对、助手总结都不该变成一条 `collect:tool_output` 证据。
    """
    for observed in _iter_observation_dicts(text):
        source = str(observed.get("data_source") or "")
        if source in {"tool_execution", "knowledge_base", "unavailable"}:
            return False
        if any(key in observed for key in _OBSERVATION_KEYS):
            return True
    return False


def _persist_observed_text(text: str, runtime: Mapping[str, Any] | None,
                           *, source: str = "tool_output") -> str | None:
    """把本轮实际观测到的工具返回原文落盘为可引用证据。

    工具返回（日志/变更）原本只作为 raw_evidence 的文本存在，第一项是任务描述而不是
    证据编号；不落盘就永远过不了"证据编号可核对"这一关。按 raw_hash 去重，避免同一次
    诊断重复写库；落盘失败返回 None，调用方保留原任务文本（不伪造编号、不升级结论）。
    """
    runtime = runtime or {}
    thread_id = runtime.get("thread_id")
    text = str(text or "")
    if not thread_id or not text:
        return None
    payload = {"facts": {}, "summary_lines": [text[:8000]]}
    from src.probe.protocol import raw_hash
    digest = raw_hash(payload)
    raw = {
        "data_source": "runtime_collector",
        "source": source,
        "target_id": runtime.get("target_id") or settings.PROBE_TARGET_ID,
        "collected_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "payload": payload,
        "raw_hash": digest,
    }
    kind = f"collect:{source}"
    try:
        for row in run_store.list_evidence(thread_id, runtime.get("user_id")):
            if (row.get("source") == "runtime_collector" and row.get("kind") == kind
                    and row.get("fresh") and row.get("raw_hash") == digest):
                return row["evidence_id"]
        return run_store.add_evidence(
            thread_id, runtime.get("user_id"), raw["target_id"], kind, raw,
            source="runtime_collector")
    except Exception as exc:  # 落盘失败只影响可引用性，不能中断诊断
        logger.warning("工具返回原文落盘失败: %s", exc)
        return None


def _collect_cache() -> tuple[dict[str, Any], list[str]]:
    """Redis 内部指标：先发现运行中的 Redis 容器，再读 INFO。"""
    names = redis_containers()
    if not names:
        return {}, ["未发现运行中的 Redis 容器，缓存内部指标未采集"]
    values: dict[str, Any] = {}
    notes: list[str] = []
    for name in names[:3]:
        sample, sample_notes = collect_redis(name)
        values.update(sample)
        notes.extend(sample_notes)
    return values, notes


def _collect_messaging() -> tuple[dict[str, Any], list[str]]:
    if not settings.RABBITMQ_MGMT_URL:
        return {}, ["未配置 RABBITMQ_MGMT_URL，队列积压未采集"]
    return collect_rabbitmq(settings.RABBITMQ_MGMT_URL,
                            settings.RABBITMQ_USER, settings.RABBITMQ_PASSWORD)


def _collect_database() -> tuple[dict[str, Any], list[str]]:
    names = mysql_containers()
    if not names:
        return {}, ["未发现运行中的 MySQL 容器，数据库内部指标未采集"]
    values: dict[str, Any] = {}
    notes: list[str] = []
    for name in names[:3]:
        sample, sample_notes = collect_mysql(name)
        values.update(sample)
        notes.extend(sample_notes)
    return values, notes


def _collect_tls() -> tuple[dict[str, Any], list[str]]:
    values: dict[str, Any] = {}
    notes: list[str] = []
    for host, port in tls_targets(settings.TLS_EVIDENCE_TARGETS)[:5]:
        sample, sample_notes = collect_tls(host, port)
        values.update(sample)
        notes.extend(sample_notes)
    return values, notes


def collect_evidence(force: bool = False, runtime: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """按配置确定性补采，并尽量把每个来源落盘为可引用证据。

    返回 {metrics, containers, k8s, notes, container_logs, evidence}；
    evidence 是 来源 → 证据编号 的映射（落盘不可用时为空，规则命中就不带编号）。
    5 秒内重复调用复用上一次结果，避免同一份报告被多处渲染时数值不一致。
    """
    global _COLLECT_CACHE
    now = time.monotonic()
    cached = _COLLECT_CACHE
    if not force and cached and now - cached["at"] < _COLLECT_TTL_SECONDS:
        return {key: cached[key] for key in
                ("metrics", "containers", "k8s", "notes", "container_logs", "evidence")}

    metrics: dict[str, Any] = {}
    containers: list[dict] = []
    k8s_values: dict[str, Any] = {}
    container_logs: list[tuple[str, str]] = []
    notes: list[str] = []
    evidence: dict[str, str] = {}
    prometheus_values: dict[str, Any] = {}

    if settings.METRICS_EVIDENCE_ENABLED and settings.PROMETHEUS_URL:
        prometheus_values, metric_notes = collect_host_metrics(
            settings.PROMETHEUS_URL,
            timeout=float(settings.PROMETHEUS_TIMEOUT_SECONDS or 5.0),
        )
        notes.extend(metric_notes)
        target_values, target_notes = collect_prometheus_targets(
            settings.PROMETHEUS_URL,
            timeout=float(settings.PROMETHEUS_TIMEOUT_SECONDS or 5.0),
        )
        prometheus_values.update(target_values)
        notes.extend(target_notes)
        monitor_values, monitor_notes = collect_monitor_storage(
            settings.PROMETHEUS_URL,
            timeout=float(settings.PROMETHEUS_TIMEOUT_SECONDS or 5.0),
        )
        prometheus_values.update(monitor_values)
        notes.extend(monitor_notes)
        metrics.update(prometheus_values)

    if settings.CONTAINER_EVIDENCE_ENABLED:
        rows, error = collect_containers()
        if error:
            notes.append(f"容器状态采集失败: {error}")
        containers = rows
        container_logs = _abnormal_container_logs(rows)

    if settings.K8S_EVIDENCE_ENABLED:
        from src.agent.aiops.collectors.k8s import collect_k8s
        k8s_values, k8s_notes = collect_k8s()
        notes.extend(k8s_notes)

    cloud_values: dict[str, Any] = {}
    if settings.CLOUD_EVIDENCE_ENABLED:
        from src.agent.aiops.collectors.cloud import collect_cloud
        cloud_values, cloud_notes = collect_cloud()
        notes.extend(cloud_notes)
        metrics.update(cloud_values)

    alert_values: dict[str, Any] = {}
    if settings.ALERT_EVIDENCE_ENABLED:
        from src.agent.aiops.collectors.alerts import collect_alerts
        alert_values, alert_notes = collect_alerts()
        notes.extend(alert_notes)
        metrics.update(alert_values)

    if settings.JVM_EVIDENCE_ENABLED:
        from src.agent.aiops.collectors.jvm import collect_thread_dump, jvm_containers
        for name in jvm_containers(settings.JVM_EVIDENCE_TARGETS):
            dump = collect_thread_dump(name)
            lines = dump.get("lines") or []
            if not lines:
                continue
            evidence_id = _persist_lines("jvm", lines, runtime)
            header = f"=== JVM 线程转储 {name} ==="
            container_logs.append((evidence_id or "", header + "\n" + "\n".join(lines)))

    source_values: dict[str, tuple[dict[str, Any], list[dict]]] = {}
    if settings.MIDDLEWARE_EVIDENCE_ENABLED:
        cache_values, cache_notes = _collect_cache()
        metrics.update(cache_values)
        notes.extend(cache_notes)
        source_values["redis"] = (cache_values, [])
        mq_values, mq_notes = _collect_messaging()
        metrics.update(mq_values)
        notes.extend(mq_notes)
        source_values["rabbitmq"] = (mq_values, [])
        if settings.CLS_ES_URL:
            search_values, search_notes = collect_search_cluster(
                settings.CLS_ES_URL, timeout=float(settings.CLS_TIMEOUT_SECONDS or 5.0),
                log_ingest_index=(settings.LOG_INGEST_INDEX_PATTERN
                                  if settings.LOG_INGEST_ENABLED else ""),
                log_ingest_field=settings.LOG_INGEST_TIME_FIELD,
                log_ingest_window_minutes=settings.LOG_INGEST_WINDOW_MINUTES)
            metrics.update(search_values)
            notes.extend(search_notes)
            source_values["search"] = (search_values, [])
        if settings.CONFIG_CENTER_HEALTH_URL:
            center_values, center_notes = collect_config_center_health(
                settings.CONFIG_CENTER_HEALTH_URL, settings.CONFIG_CENTER_TOKEN,
                timeout=float(settings.CLS_TIMEOUT_SECONDS or 5.0))
            metrics.update(center_values)
            notes.extend(center_notes)
            source_values["config_center"] = (center_values, [])
        if settings.REGISTRY_EVIDENCE_ENABLED:
            from src.agent.aiops.collectors.registry import collect_registry
            registry_values, registry_notes = collect_registry()
            metrics.update(registry_values)
            notes.extend(registry_notes)
            source_values["registry"] = (registry_values, [])
    if settings.DB_EVIDENCE_ENABLED:
        db_values, db_notes = _collect_database()
        metrics.update(db_values)
        notes.extend(db_notes)
        source_values["mysql"] = (db_values, [])

    storage_values: dict[str, Any] = {}
    if settings.OBJECT_STORAGE_HEALTH_ENABLED:
        storage_values, storage_notes = collect_object_storage()
        notes.extend(storage_notes)
    if settings.OBJECT_STORAGE_CHECKSUM_ENABLED:
        checksum_values, checksum_notes = collect_object_checksum()
        storage_values.update(checksum_values)
        notes.extend(checksum_notes)
    if settings.STORAGE_QUOTA_ENABLED:
        from src.agent.aiops.collectors.storage_quota import collect_storage_quota
        quota_values, quota_notes = collect_storage_quota()
        storage_values.update(quota_values)
        notes.extend(quota_notes)
    if storage_values:
        metrics.update(storage_values)

    if settings.TLS_EVIDENCE_ENABLED and settings.TLS_EVIDENCE_TARGETS:
        tls_values, tls_notes = _collect_tls()
        metrics.update(tls_values)
        notes.extend(tls_notes)
        if tls_values:
            source_values["tls"] = (tls_values, [])

    if prometheus_values:
        source_values["prometheus"] = (prometheus_values, [])
    if containers:
        source_values["docker"] = ({}, containers)
    if k8s_values:
        source_values["k8s"] = (k8s_values, [])
    if cloud_values:
        source_values["cloud"] = (cloud_values, [])
    if alert_values:
        source_values["alerts"] = (alert_values, [])
    if storage_values:
        source_values["object_store"] = (storage_values, [])

    for source, (values, rows) in source_values.items():
        evidence_id = _persist_snapshot(source, values, rows, runtime)
        if evidence_id:
            evidence[source] = evidence_id

    _COLLECT_CACHE = {"at": now, "metrics": metrics, "containers": containers,
                      "k8s": k8s_values, "notes": notes, "container_logs": container_logs,
                      "evidence": evidence}
    return {"metrics": metrics, "containers": containers, "k8s": k8s_values,
            "notes": notes, "container_logs": container_logs, "evidence": evidence}


def load_runtime_records(state: Mapping[str, Any]) -> dict[str, Any]:
    """读取本轮已落盘的采集证据，供规则引用与报告核验。"""
    thread_id = state.get("thread_id")
    if not thread_id:
        return {}
    try:
        rows = run_store.list_evidence(thread_id, state.get("user_id"))
    except Exception:
        return {}
    records: dict[str, Any] = {}
    for row in rows:
        if row.get("source") != "runtime_collector" or not row.get("fresh"):
            continue
        try:
            data = run_store.get_evidence(thread_id, row["evidence_id"],
                                          state.get("user_id"), include_raw=True)
        except Exception:
            continue
        raw = (data or {}).get("raw")
        if not isinstance(raw, dict):
            continue
        records[row["evidence_id"]] = {
            "payload": json.dumps(raw, ensure_ascii=False),
            "provenance": {"operation": row.get("kind"), "data_source": "runtime_collector",
                           "collected_at": raw.get("collected_at"),
                           "target_id": raw.get("target_id")},
        }
    return records


def _attach_evidence(snapshot: Snapshot, evidence: Mapping[str, str]) -> Snapshot:
    """给直采字段补上落盘证据编号；已有编号（probe/日志）不覆盖。"""
    if not evidence:
        return snapshot
    for name, fact in list(snapshot.facts.items()):
        if fact.evidence_ids:
            continue
        evidence_id = evidence.get(_source_of(name))
        if not evidence_id:
            continue
        snapshot.facts[name] = Fact(field=fact.field, value=fact.value,
                                    evidence_ids=(evidence_id,),
                                    observed_at=fact.observed_at, source=fact.source)
    return snapshot


def catalog_dependencies() -> dict[str, list[str]]:
    """目标目录里的"服务 → 依赖服务"映射，仅用于发布顺序核对。

    只读参考：解析失败、结构不符一律返回空，不授权任何采集或执行。
    """
    raw = str(settings.DIAGNOSTIC_TARGET_CATALOG or "").strip()
    if not raw.startswith("{"):
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    services = value.get("services") if isinstance(value, dict) else None
    if not isinstance(services, dict):
        return {}
    result: dict[str, list[str]] = {}
    for name, item in services.items():
        if not isinstance(item, dict) or not isinstance(item.get("dependencies"), list):
            continue
        deps = [str(dep).strip().lower() for dep in item["dependencies"] if str(dep).strip()]
        if deps:
            result[str(name).strip().lower()] = deps
    return result


def _collect_canary(snapshot: Snapshot, service: str,
                    runtime: Mapping[str, Any] | None) -> tuple[dict[str, Any], list[str]]:
    """补采实测流量比例并合并进快照；未配置或无数据时返回空值/说明。"""
    from src.agent.aiops.collectors.canary import collect_canary_traffic

    values, notes = collect_canary_traffic(service)
    if values:
        snapshot.extend(facts_from_metrics(values, source="canary"))
        _apply_observed_canary(snapshot)
    return values, notes


def fault_localization(state: Mapping[str, Any], records: Mapping[str, Any] | None,
                       rules=None, *, collect: bool = True) -> dict | None:
    """返回可挂到 diagnosis 的结构化定位；没有可用字段时返回 None。"""
    raw_evidence = state.get("raw_evidence") or []
    runtime = {"thread_id": state.get("thread_id"), "user_id": state.get("user_id"),
               "target_id": state.get("target_id") or settings.PROBE_TARGET_ID}
    # 工具返回原文先落盘，字段才能带上可核对的 ev 编号；落盘失败沿用任务文本
    texts: list[tuple[str, str]] = []
    for item in raw_evidence:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        label, raw_text = str(item[0]), str(item[1] or "")
        if not raw_text.strip():
            continue
        # 知识库/手册是参考资料，不是现场证据；落进台账会让"每条计划证据一条记录"失真
        if any(str(item.get("data_source") or "") == "knowledge_base"
               for item in _iter_observation_dicts(raw_text)):
            continue
        evidence_id = (_match_existing_record_id(raw_text, records, runtime)
                       or (_persist_observed_text(raw_text, runtime)
                           if _looks_like_observation(raw_text) else None))
        texts.append((evidence_id or label, raw_text))
    metrics: dict[str, Any] = {}
    containers: list[dict] = []
    k8s_values: dict[str, Any] = {}
    notes: list[str] = []
    evidence: dict[str, str] = {}
    collected_ids: set[str] = set()
    if collect:
        collected = collect_evidence(runtime=runtime)
        metrics = collected["metrics"]
        containers = collected["containers"]
        k8s_values = collected.get("k8s") or {}
        notes = collected["notes"]
        evidence = collected["evidence"]
        texts = [*texts, *collected["container_logs"]]
        collected_ids = {eid for eid in evidence.values() if eid}
        collected_ids |= {eid for eid, _ in collected["container_logs"] if eid}
    snapshot = build_snapshot(records=records or {}, texts=texts,
                              metrics=metrics, containers=containers,
                              k8s=k8s_values, k8s_evidence_id=evidence.get("k8s"),
                              dependencies=catalog_dependencies())
    _attach_evidence(snapshot, evidence)
    # 灰度实测流量比例：只在显式配置且有服务名时补采；没有就保持 unknown
    canary_service = snapshot.value("c.change.service")
    if canary_service:
        canary_values, canary_notes = _collect_canary(snapshot, str(canary_service), runtime)
        notes.extend(canary_notes)
        if canary_values:
            evidence_id = _persist_snapshot("canary", canary_values, [], runtime)
            if evidence_id:
                for name in canary_values:
                    fact = snapshot.get(name)
                    if fact and not fact.evidence_ids:
                        snapshot.facts[name] = Fact(
                            field=name, value=fact.value, evidence_ids=(evidence_id,),
                            observed_at=fact.observed_at, source=fact.source)
    if not snapshot.facts and not notes:
        return None
    result = diagnose(snapshot, rules if rules is not None else default_rules())
    payload = result.as_dict()
    payload["summary"] = summary_markdown(result).strip()
    payload["evaluated_facts"] = len(snapshot.facts)
    if notes:
        # 采集失败必须可见：缺字段按 unknown 处理，不当作"正常"
        payload["collection_notes"] = notes
    _prune_uncited_collection(payload, collected_ids, runtime)
    return payload


def _prune_uncited_collection(payload: dict, collected_ids: set[str],
                              runtime: Mapping[str, Any]) -> None:
    """本次定位没有引用到的采集证据不进台账。

    现场补采会连真实 Prometheus/容器/mysql/search；若把每一份都写进证据台账，
    台账条数就取决于本机后端是否在线，历史回放与计数断言都会被污染。
    口径：台账只保留本次诊断真正引用/产出的证据。
    """
    thread_id = (runtime or {}).get("thread_id")
    if not thread_id or not collected_ids:
        return
    cited = json.dumps(payload, ensure_ascii=False, default=str)
    unused = [eid for eid in collected_ids if eid not in cited]
    if not unused:
        return
    try:
        run_store.delete_evidence(thread_id, unused, source="runtime_collector")
    except Exception as exc:  # 清理失败不影响诊断结论
        logger.warning("清理未引用采集证据失败: %s", exc)


FAULT_SECTION_HEADER = "## 故障类型定位"


def _traceable_findings(localization: Mapping[str, Any], records: Mapping[str, Any] | None):
    """只认 D 级、且证据编号能在本轮落盘证据里找到的命中。"""
    known = set((records or {}).keys())
    findings = []
    for finding in (localization.get("findings") or []):
        if finding.get("level") != "D":
            continue
        refs = finding.get("evidence_ids") or []
        if refs and set(refs) <= known:
            findings.append(finding)
    return findings


def apply_rule_localization(result: dict, records: Mapping[str, Any] | None) -> dict:
    """把规则命中接进结论层级：unlocated → localized_fault。"""
    if not isinstance(result, dict) or result.get("kind") != "unlocated":
        return result
    localization = result.get("fault_localization") or {}
    findings = _traceable_findings(localization, records)
    if not findings:
        return result
    primary = findings[0]
    result["kind"] = "localized_fault"
    result["conclusion"] = (
        f"已定位故障类型：{primary.get('fault_type_id', '')} {primary.get('name', '')}"
        f"（{primary.get('conclusion', '')}）；直接原因尚未确认。")
    result["localization_source"] = "rules"
    result["localized_fault_type"] = {
        "fault_type_id": primary.get("fault_type_id", ""),
        "name": primary.get("name", ""),
        "level": primary.get("level", ""),
        "evidence_ids": list(primary.get("evidence_ids") or []),
    }
    result["fault_type_candidates"] = [
        {"fault_type_id": finding.get("fault_type_id", ""),
         "name": finding.get("name", ""),
         "level": finding.get("level", "")}
        for finding in findings
    ]
    return result


def apply_rule_causes(result: dict, records: Mapping[str, Any] | None,
                      contracts=None) -> dict:
    """规则原因合同：证据原文可逐字核对时，把定位升级为 confirmed_cause。"""
    if not isinstance(result, dict) or result.get("kind") == "confirmed_cause":
        return result
    from src.agent.aiops.fault_rules.causes import confirm

    localization = result.get("fault_localization") or {}
    confirmed = confirm(localization, records, contracts)
    if not confirmed:
        return result
    primary = confirmed[0]
    result["kind"] = "confirmed_cause"
    result["root_cause_code"] = primary.code
    result["cause_subject"] = primary.subject
    result["conclusion"] = primary.conclusion
    result["localization_source"] = "rules"
    merged = list(result.get("evidence") or [])
    seen = {(item.get("evidence_id"), item.get("quote")) for item in merged if isinstance(item, dict)}
    for citation in primary.citations:
        key = (citation.get("evidence_id"), citation.get("quote"))
        if key not in seen:
            merged.append(citation)
            seen.add(key)
    result["evidence"] = merged
    result["confirmed_rule_cause"] = primary.as_dict()
    result["fault_type_candidates"] = [
        {"fault_type_id": item.fault_type, "cause_code": item.code, "level": "D"}
        for item in confirmed
    ]
    if primary.recommendation:
        result["recommendations"] = [
            *list(result.get("recommendations") or []),
            {**primary.recommendation, "evidence": primary.citations},
        ]
    note = ("该结论由规则证据链确认：命中规则与证据原文同源；"
            "变更者、变更动机及其他历史仍未知。")
    limitations = list(result.get("limitations") or [])
    if note not in limitations:
        limitations.append(note)
    result["limitations"] = limitations
    return result


def append_fault_section(response: str, state: Mapping[str, Any]) -> str:
    """把规则定位追加到用户可见报告正文；只追加命中项，未命中不打扰读者。"""
    if not isinstance(response, str) or not response.strip():
        return response
    if FAULT_SECTION_HEADER in response:
        return response
    diagnosis = state.get("diagnosis") or {}
    localization = diagnosis.get("fault_localization") if isinstance(diagnosis, dict) else None
    summary = str((localization or {}).get("summary") or "")
    findings = (localization or {}).get("findings") or []
    if not summary:
        try:
            # 报告渲染只做只读判定：现场补采属于调查阶段，渲染时再采集会
            # 让报告依赖"渲染那一刻本机后端是否在线"（草稿/重放都会被污染）。
            localization = fault_localization(state, None, collect=False)
        except Exception:  # 规则异常不得吞掉报告本身
            logger.exception("故障类型规则定位失败，报告保持原样")
            return response
        summary = str((localization or {}).get("summary") or "")
        findings = (localization or {}).get("findings") or []
    if not findings or not summary:
        return response
    note = ("> 以下为规则引擎按现场证据与台账判定表达式得到的定位；"
            "若与上文描述不一致，以本节列出的证据为准。\n")
    return response.rstrip() + "\n\n" + note + summary + "\n"
