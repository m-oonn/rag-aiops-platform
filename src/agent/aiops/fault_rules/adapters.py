"""把已有证据与外部采集结果映射成规则可用的字段快照。

三类来源：
- 主机 Probe 证据记录（probe_target / site_probe）：进程、端口、服务状态、依赖探测、配置快照；
- 日志文本：把本轮 raw_evidence 里的文本拼成 l.evidence.text，供正则/contains 规则使用；
- 指标与容器采集：Prometheus 标量/序列、docker inspect 结果。

映射只做"字段 → 值"，不做判定；判定全部交给规则引擎。
"""

from __future__ import annotations

import json
from typing import Any, Iterable, Mapping

from src.agent.aiops.fault_rules.model import Fact, Snapshot

PROBE_SOURCE = "probe"
DOCKER_SOURCE = "docker"
METRIC_SOURCE = "prometheus"


def _normalize_mount(value: Any) -> str:
    return str(value or "").replace("\\", "/").rstrip("/").lower()


def _now_iso() -> str | None:
    return None


def _decode(row: Any) -> dict | None:
    """证据记录可能是 {"payload": "<整个原始证据的 JSON>"}，也可能是原始字典。"""
    if not isinstance(row, dict):
        return None
    raw = row.get("raw") if isinstance(row.get("raw"), dict) else row
    payload = raw.get("payload")
    if isinstance(payload, str):
        try:
            parsed = json.loads(payload)
        except ValueError:
            return None
        if not isinstance(parsed, dict):
            return None
        # 记录层还可能带 provenance/truncated 等元数据，一并补全
        return {**parsed, **{k: v for k, v in raw.items() if k != "payload"}}
    if isinstance(payload, dict):
        return raw
    return None


def _put(snapshot: Snapshot, field: str, value: Any, evidence_id: str | None,
         observed_at: str | None, source: str = PROBE_SOURCE) -> None:
    evidence = (evidence_id,) if evidence_id else ()
    snapshot.add(Fact(field=field, value=value, evidence_ids=evidence,
                      observed_at=observed_at, source=source))


def _alias_default(snapshot: Snapshot, field: str, name: str, *,
                   evidence_id: str | None, observed_at: str | None) -> None:
    """单服务/单依赖场景下额外写一份 {default} 别名，规则不必写死服务名。"""
    template = field.replace("{" + name + "}", "{default}")
    if template == field:
        return
    fact = snapshot.get(field)
    if fact is not None and fact.value is not None:
        _put(snapshot, template, fact.value, evidence_id, observed_at)


def facts_from_records(records: Mapping[str, Any]) -> Snapshot:
    """从本轮已落盘的主机/站点探测证据提取字段。"""
    snapshot = Snapshot()
    texts: list[tuple[str, str]] = []
    dependency_errors: list[tuple[str, str]] = []
    services_seen: set[str] = set()
    dependencies_seen: set[str] = set()
    expected_mounts: dict[str, list[str]] = {}
    disk_mounts: list[tuple[str, str | None, str | None]] = []

    for key, row in (records or {}).items():
        raw = _decode(row)
        if not raw:
            continue
        operation = str(raw.get("operation") or "")
        body = raw.get("payload") or {}
        if not isinstance(body, dict):
            continue
        evidence_id = str(raw.get("evidence_id") or key)
        collected = raw.get("collected_at")

        if operation == "services":
            service = str(body.get("service") or "default")
            services_seen.add(service)
            state = body.get("state")
            if isinstance(state, str):
                _put(snapshot, f"h.service.state{{{service}}}", state, evidence_id, collected)
                _put(snapshot, f"h.service.running{{{service}}}", state == "running", evidence_id, collected)
                _alias_default(snapshot, f"h.service.state{{{service}}}", service,
                               evidence_id=evidence_id, observed_at=collected)
                _alias_default(snapshot, f"h.service.running{{{service}}}", service,
                               evidence_id=evidence_id, observed_at=collected)

        elif operation == "processes":
            service = str(body.get("service") or "default")
            services_seen.add(service)
            processes = body.get("processes")
            if isinstance(processes, list):
                present = bool(processes) and not body.get("error")
                _put(snapshot, f"h.process.present{{{service}}}", present, evidence_id, collected)
                _put(snapshot, f"h.process.count{{{service}}}", len(processes), evidence_id, collected)
                _alias_default(snapshot, f"h.process.present{{{service}}}", service,
                               evidence_id=evidence_id, observed_at=collected)
                _alias_default(snapshot, f"h.process.count{{{service}}}", service,
                               evidence_id=evidence_id, observed_at=collected)

        elif operation == "ports":
            ports = body.get("ports")
            if isinstance(ports, list):
                listening_ports = {
                    row.get("local", {}).get("port")
                    for row in ports
                    if isinstance(row, dict) and row.get("status") == "LISTEN"
                }
                local_port = body.get("local_port")
                if isinstance(local_port, int):
                    _put(snapshot, f"h.port.listening{{{local_port}}}", local_port in listening_ports,
                         evidence_id, collected)
                _put(snapshot, "h.port.listening.any", bool(listening_ports), evidence_id, collected)

        elif operation == "dependency_probe":
            dependency = str(body.get("dependency") or "default")
            dependencies_seen.add(dependency)
            tcp = body.get("tcp")
            if isinstance(tcp, str):
                _put(snapshot, f"p.dep.tcp{{{dependency}}}", tcp, evidence_id, collected)
                _alias_default(snapshot, f"p.dep.tcp{{{dependency}}}", dependency,
                               evidence_id=evidence_id, observed_at=collected)
            error = body.get("tcp_error")
            if isinstance(error, str) and error:
                _put(snapshot, f"p.dep.tcp_error{{{dependency}}}", error, evidence_id, collected)
                dependency_errors.append((dependency, error))
                _alias_default(snapshot, f"p.dep.tcp_error{{{dependency}}}", dependency,
                               evidence_id=evidence_id, observed_at=collected)
            http = body.get("http")
            if isinstance(http, dict):
                if isinstance(http.get("status"), int):
                    _put(snapshot, f"p.dep.http_status{{{dependency}}}", http["status"], evidence_id, collected)
                    _alias_default(snapshot, f"p.dep.http_status{{{dependency}}}", dependency,
                                   evidence_id=evidence_id, observed_at=collected)
                if isinstance(http.get("error"), str):
                    _put(snapshot, f"p.dep.http_error{{{dependency}}}", http["error"], evidence_id, collected)
            if isinstance(body.get("query"), str):
                _put(snapshot, f"p.dep.query{{{dependency}}}", body["query"], evidence_id, collected)
            if isinstance(body.get("elapsed_ms"), (int, float)):
                _put(snapshot, f"p.dep.elapsed_ms{{{dependency}}}", float(body["elapsed_ms"]),
                     evidence_id, collected)

        elif operation == "resources":
            if isinstance(body.get("cpu_percent"), (int, float)):
                _put(snapshot, "h.resource.cpu_percent", float(body["cpu_percent"]), evidence_id, collected)
            memory = body.get("memory")
            if isinstance(memory, dict) and isinstance(memory.get("percent"), (int, float)):
                _put(snapshot, "h.resource.memory_percent", float(memory["percent"]), evidence_id, collected)
            disks = body.get("disks")
            if isinstance(disks, list):
                percents = [float(disk["percent"]) for disk in disks
                            if isinstance(disk, dict) and isinstance(disk.get("percent"), (int, float))]
                if percents:
                    _put(snapshot, "h.resource.disk_max_percent", max(percents), evidence_id, collected)
                for disk in disks:
                    if isinstance(disk, dict) and disk.get("mountpoint"):
                        disk_mounts.append((str(disk["mountpoint"]), evidence_id, collected))

        elif operation == "inventory":
            services = body.get("configured_services")
            if isinstance(services, dict):
                for name, cfg in services.items():
                    if not isinstance(cfg, dict):
                        continue
                    destinations = cfg.get("static_mount_destinations")
                    if isinstance(destinations, list) and destinations:
                        expected_mounts[str(name)] = [str(dest) for dest in destinations
                                                      if str(dest).strip()]

        elif operation == "configuration":
            values = body.get("values")
            if isinstance(values, dict):
                _put(snapshot, "h.config.values", values, evidence_id, collected)
            if isinstance(body.get("missing_keys"), list):
                _put(snapshot, "h.config.missing_keys", body["missing_keys"], evidence_id, collected)

        elif operation == "text_logs":
            lines = body.get("lines")
            if isinstance(lines, list):
                texts.append((evidence_id, "\n".join(str(line) for line in lines)))

        elif operation == "event_logs":
            events = body.get("events")
            if isinstance(events, list):
                texts.append((evidence_id, "\n".join(
                    json.dumps(event, ensure_ascii=False) for event in events)))

    # 期望挂载点（Probe 配置）× 实际磁盘挂载点（resources）→ h.mount.state。
    # 多个期望挂载点时不写聚合字段，避免把不同服务的挂载错配到一起。
    if expected_mounts and disk_mounts:
        mounted_points = {_normalize_mount(point) for point, _, _ in disk_mounts}
        evidence_id, collected = disk_mounts[0][1], disk_mounts[0][2]
        states: list[str] = []
        for destinations in expected_mounts.values():
            for destination in destinations:
                state = ("mounted" if _normalize_mount(destination) in mounted_points
                         else "missing")
                _put(snapshot, f"h.mount.state{{{destination}}}", state, evidence_id, collected)
                states.append(state)
        if len(states) == 1:
            _put(snapshot, "h.mount.state", states[0], evidence_id, collected)

    # {default} 别名只在"本轮只有一个服务/依赖"时成立。多对象场景下必须删除，
    # 否则后写入的对象会顶替前面的对象，把定位错配到错误对象上。
    if len(services_seen) > 1 or len(dependencies_seen) > 1:
        snapshot.facts = {name: fact for name, fact in snapshot.facts.items()
                          if "{default}" not in name}

    if dependency_errors:
        failed = any(error and "Refused" not in error for _, error in dependency_errors) or bool(dependency_errors)
        snapshot.add(Fact(field="p.dep.any_tcp_failed", value=failed,
                          observed_at=None, source=PROBE_SOURCE))
        joined = "；".join(f"{dep}:{error}" for dep, error in dependency_errors)
        snapshot.add(Fact(field="p.tcp.error", value=joined, source=PROBE_SOURCE))
        snapshot.add(Fact(field="p.tcp.connected", value=False, source=PROBE_SOURCE))
        dns_failed = any("gaierror" in error.lower() or "name or service" in error.lower()
                         for _, error in dependency_errors)
        if dns_failed:
            snapshot.add(Fact(field="p.dns.resolve_ok", value=False, source=PROBE_SOURCE))
            snapshot.add(Fact(field="p.dns.err", value=joined, source=PROBE_SOURCE))
    else:
        tcp_states = [fact.value for name, fact in snapshot.facts.items()
                      if name.startswith("p.dep.tcp{")]
        if tcp_states:
            snapshot.add(Fact(field="p.tcp.connected", value=all(state == "ok" for state in tcp_states),
                              source=PROBE_SOURCE))

    if texts:
        snapshot.extend(facts_from_texts(texts))
        snapshot.extend(http_facts_from_texts(texts))
    return snapshot


def facts_from_texts(pairs: Iterable[tuple[str, str]], limit: int = 2_000_000) -> list[Fact]:
    """把多段日志拼成单一文本字段；证据编号保留全部来源，便于报告引用。"""
    ids: list[str] = []
    chunks: list[str] = []
    total = 0
    for evidence_id, text in pairs:
        if not text:
            continue
        if total + len(text) > limit:
            text = text[: max(0, limit - total)]
        chunks.append(text)
        total += len(text)
        if evidence_id and evidence_id not in ids:
            ids.append(evidence_id)
    if not chunks:
        return []
    return [Fact(field="l.evidence.text", value="\n".join(chunks),
                 evidence_ids=tuple(ids), source="logs")]


def _json_payloads(text: str) -> list:
    """从工具返回里取出 JSON 对象：支持整体 JSON、逐行 JSON 与 ToolMessage 数组外壳。"""
    text = (text or "").strip()
    if not text:
        return []
    candidates: list = []
    try:
        candidates.append(json.loads(text))
    except ValueError:
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith(("{", "[")):
                continue
            try:
                candidates.append(json.loads(line))
            except ValueError:
                continue
    payloads: list = []
    for item in candidates:
        items = item if isinstance(item, list) else [item]
        for sub in items:
            if not isinstance(sub, dict):
                continue
            if isinstance(sub.get("text"), str) and (sub.get("type") == "text" or "text" in sub):
                try:
                    payloads.append(json.loads(sub["text"]))
                except ValueError:
                    continue
            else:
                payloads.append(sub)
    return payloads


def _probe_target_kind(url: str) -> str:
    """从 PROBE_TARGET_KINDS 里按 host:port / host / URL 前缀识别目标类型。

    目标类型是"这个入口是什么系统"的登记信息，探测结果本身推不出来（403 和 503
    都可能来自对象存储）。没登记就返回空串，规则按 unknown 处理，不猜。
    """
    try:
        from src.settings import settings
        mapping = json.loads(settings.PROBE_TARGET_KINDS or "{}")
    except (ImportError, TypeError, ValueError):
        return ""
    if not isinstance(mapping, dict):
        return ""
    from urllib.parse import urlsplit

    parts = urlsplit(url if "://" in url else "http://" + url)
    netloc = (parts.netloc or "").lower()
    host = (parts.hostname or "").lower()
    for key, kind in mapping.items():
        text = str(key or "").strip().lower()
        if not text or not isinstance(kind, str) or not kind.strip():
            continue
        if text in {netloc, host}:
            return kind.strip()
        if text.startswith("http") and url.lower().startswith(text):
            return kind.strip()
    return ""


def http_facts_from_texts(pairs: Iterable[tuple[str, str]]) -> list[Fact]:
    """站点/接口探测结果 → p.http.* 字段。

    只认带 url 且有 http_status/response_ms 的对象，避免把其它工具的 JSON 误当探测结果。
    """
    facts: list[Fact] = []
    for evidence_id, text in pairs:
        for payload in _json_payloads(text):
            if not isinstance(payload, dict) or "url" not in payload:
                continue
            ids = (evidence_id,) if evidence_id else ()
            url = payload.get("url")
            if isinstance(url, str) and url.strip():
                facts.append(Fact(field="p.http.url", value=url.strip(),
                                  evidence_ids=ids, source="probe"))
            kind = _probe_target_kind(url) if isinstance(url, str) and url.strip() else ""
            if kind:
                facts.append(Fact(field="p.http.target_kind", value=kind,
                                  evidence_ids=ids, source="probe"))
            status = payload.get("http_status")
            if isinstance(status, int) and 100 <= status <= 599:
                facts.append(Fact(field="p.http.status", value=status,
                                  evidence_ids=ids, source="probe"))
            elapsed = payload.get("response_ms")
            if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool):
                facts.append(Fact(field="p.http.elapsed_ms", value=float(elapsed),
                                  evidence_ids=ids, source="probe"))
    return facts


def _threshold(name: str, default: float) -> float:
    """灰度容差等参数与 thresholds.yaml 同源；缺键时回退工程初值。"""
    try:
        from src.agent.aiops.fault_rules.thresholds import load_thresholds
        value = load_thresholds().get(name)
    except Exception:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return float(value)


def _change_moment(change: Mapping[str, Any]) -> float | None:
    """变更时间 → epoch 秒；支持毫秒时间戳与 ISO8601（带 Z 或不带时区）。"""
    from datetime import datetime, timezone

    stamp = change.get("created_at") or change.get("timestamp") or change.get("time")
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
        return stamp / 1000.0 if stamp > 10_000_000_000 else float(stamp)
    if isinstance(stamp, str) and stamp:
        try:
            parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.timestamp() if parsed.tzinfo else parsed.replace(
            tzinfo=timezone.utc).timestamp()
    return None


def _step_value(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _change_entries(pairs: Iterable[tuple[str, str]]) -> list[dict]:
    """把所有工具返回里的变更记录汇总成一份，按 change_id 去重。"""
    entries: list[dict] = []
    seen: set[str] = set()
    for evidence_id, text in pairs:
        for payload in _json_payloads(text):
            if not isinstance(payload, dict):
                continue
            changes = payload.get("changes")
            if changes is None and payload.get("found") is True and isinstance(payload.get("change"), dict):
                changes = [payload["change"]]
            if not isinstance(changes, list):
                continue
            for change in changes:
                if not isinstance(change, dict):
                    continue
                key = str(change.get("change_id") or "")
                if key:
                    if key in seen:
                        continue
                    seen.add(key)
                entries.append({"change": change, "moment": _change_moment(change),
                                "evidence_id": evidence_id})
    return entries


def _newest(entries: Iterable[dict]) -> dict | None:
    items = list(entries)
    if not items:
        return None
    return max(items, key=lambda entry: entry["moment"]
               if entry["moment"] is not None else float("-inf"))


def _entry_ids(entry: dict | None) -> tuple[str, ...]:
    if not entry or not entry.get("evidence_id"):
        return ()
    return (str(entry["evidence_id"]),)


def _is_canary(change: Mapping[str, Any], strategies: set[str]) -> bool:
    strategy = str(change.get("rollout_strategy") or "").strip().lower()
    return strategy in strategies or isinstance(change.get("canary"), dict)


def _order_facts(entries: list[dict], dependencies: Mapping[str, list[str]]) -> list[Fact]:
    """同一批次内按依赖关系核对发布先后。

    优先用变更记录自带的 release_step，缺失时退到时间戳；两者都缺则该对不做判定。
    """
    def norm(name: Any) -> str:
        return str(name or "").strip().lower()

    batches: dict[str, list[dict]] = {}
    for entry in entries:
        change = entry["change"]
        batch = str(change.get("release_batch_id") or "").strip()
        service = norm(change.get("service"))
        if batch and service:
            batches.setdefault(batch, []).append(entry)

    facts: list[Fact] = []
    checked = False
    violations: list[str] = []
    involved: list[dict] = []
    for batch, items in batches.items():
        latest_by_service: dict[str, dict] = {}
        for entry in items:
            service = norm(entry["change"].get("service"))
            if service:
                latest_by_service[service] = _newest(
                    [current for current in [latest_by_service.get(service), entry] if current])
        if len(latest_by_service) < 2:
            continue
        for service, entry in latest_by_service.items():
            change = entry["change"]
            declared = [norm(dep) for dep in (change.get("depends_on") or [])
                        if isinstance(dep, str) and norm(dep)]
            fallback = [norm(dep) for dep in (dependencies or {}).get(service, [])
                        if norm(dep)]
            for dep in declared or fallback:
                if dep == service or dep not in latest_by_service:
                    continue
                dep_entry = latest_by_service[dep]
                step = _step_value(change.get("release_step"))
                dep_step = _step_value(dep_entry["change"].get("release_step"))
                if step is not None and dep_step is not None:
                    checked = True
                    involved.extend([entry, dep_entry])
                    if step <= dep_step:
                        violations.append(
                            f"{service}(step {step:g}) 不晚于依赖 {dep}(step {dep_step:g})")
                    continue
                moment, dep_moment = entry["moment"], dep_entry["moment"]
                if moment is not None and dep_moment is not None:
                    checked = True
                    involved.extend([entry, dep_entry])
                    if moment < dep_moment:
                        violations.append(f"{service} 早于依赖 {dep} 发布")
    if checked:
        ids = tuple(dict.fromkeys(
            str(item["evidence_id"]) for item in involved if item.get("evidence_id")))
        facts.append(Fact(field="c.deploy.order_checked", value=True,
                          evidence_ids=ids, source="changes"))
        facts.append(Fact(field="c.deploy.order_violated", value=bool(violations),
                          evidence_ids=ids, source="changes"))
        if violations:
            facts.append(Fact(field="c.deploy.order_detail", value="；".join(violations[:3]),
                              evidence_ids=ids, source="changes"))
    return facts


def change_facts_from_texts(pairs: Iterable[tuple[str, str]], *, window_hours: float = 6.0,
                            now: float | None = None,
                            dependencies: Mapping[str, list[str]] | None = None) -> list[Fact]:
    """变更/发布工具结果 → c.* / x.canary.* / x.canary.* 字段。

    先把所有工具返回里的变更汇总（按 change_id 去重），再统一派生：
    同一字段取"最近一条"变更，避免旧记录覆盖新记录。灰度比例、批次步骤、依赖关系
    按平台实际返回值透传；平台没给的字段保持缺失（规则判 unknown），不臆造。
    """
    import time as _time

    current = now if now is not None else _time.time()
    kind_map = {"config": "config", "deploy": "deploy", "release": "deploy",
                "scale": "deploy", "rollback": "rollback"}
    canary_strategies = {"canary", "gray", "grayscale", "灰度"}
    entries = _change_entries(pairs)
    facts: list[Fact] = []
    if not entries:
        return facts

    def add(field: str, value: Any, entry: dict | None = None) -> None:
        facts.append(Fact(field=field, value=value, evidence_ids=_entry_ids(entry),
                          source="changes"))

    recent = [entry for entry in entries if entry["moment"] is not None
              and current - entry["moment"] <= window_hours * 3600]
    if recent:
        add("c.change.recent", True, _newest(recent))

    kinds = [(entry, kind_map.get(str(entry["change"].get("change_type") or "").lower()))
             for entry in entries]
    kinds = [(entry, kind) for entry, kind in kinds if kind]
    if kinds:
        newest_kind = _newest([entry for entry, _ in kinds])
        kind = next(kind for entry, kind in kinds if entry is newest_kind)
        add("c.change.kind", kind, newest_kind)

    rolled_back = any(kind_map.get(str(entry["change"].get("change_type") or "").lower()) == "rollback"
                      for entry in entries)
    rollback_entry = _newest([entry for entry in entries
                              if kind_map.get(str(entry["change"].get("change_type") or "").lower()) == "rollback"])
    add("c.rollback.done", rolled_back, rollback_entry or _newest(entries))
    add("c.deploy.rolled_back", rolled_back, rollback_entry or _newest(entries))

    with_service = _newest([entry for entry in entries
                            if str(entry["change"].get("service") or "").strip()])
    if with_service:
        add("c.change.service", str(with_service["change"]["service"]), with_service)

    canary_entry = _newest([entry for entry in entries
                            if _is_canary(entry["change"], canary_strategies)])
    if canary_entry:
        change = canary_entry["change"]
        add("c.change.canary", True, canary_entry)
        canary = change.get("canary") if isinstance(change.get("canary"), dict) else {}
        plan_ratio = _ratio(canary.get("plan_ratio"))
        actual_ratio = _ratio(canary.get("actual_ratio"))
        if plan_ratio is not None:
            add("x.canary.plan_ratio", plan_ratio, canary_entry)
        if actual_ratio is not None:
            add("x.canary.actual_ratio", actual_ratio, canary_entry)
        settle_minutes = _threshold("canary_settle_minutes", 10.0)
        age_minutes = None
        if canary_entry["moment"] is not None:
            age_minutes = max(0.0, (current - canary_entry["moment"]) / 60.0)
            add("x.canary.age_minutes", age_minutes, canary_entry)
            add("x.canary.settled", age_minutes >= settle_minutes, canary_entry)
        if plan_ratio is not None and actual_ratio is not None:
            delta = abs(plan_ratio - actual_ratio)
            add("x.canary.ratio_delta", delta, canary_entry)
            # 未到沉淀窗口时不给比值结论，避免"刚发布就判放量错误"
            if age_minutes is not None and age_minutes >= settle_minutes:
                add("x.canary.ratio_match", delta <= _threshold("canary_ratio_tolerance", 0.1),
                    canary_entry)

    with_strategy = _newest([entry for entry in entries
                             if str(entry["change"].get("rollout_strategy") or "").strip()])
    if with_strategy:
        add("c.change.strategy", str(with_strategy["change"]["rollout_strategy"]).strip().lower(),
            with_strategy)

    with_batch = _newest([entry for entry in entries
                          if str(entry["change"].get("release_batch_id") or "").strip()])
    if with_batch:
        add("c.change.batch_id", str(with_batch["change"]["release_batch_id"]), with_batch)

    with_step = _newest([entry for entry in entries
                         if _step_value(entry["change"].get("release_step")) is not None])
    if with_step:
        add("c.change.release_step", _step_value(with_step["change"]["release_step"]), with_step)

    with_deps = _newest([entry for entry in entries
                         if isinstance(entry["change"].get("depends_on"), list)
                         and entry["change"]["depends_on"]])
    if with_deps:
        add("c.deploy.depends_on",
            [str(item) for item in with_deps["change"]["depends_on"] if str(item).strip()],
            with_deps)

    facts.extend(_order_facts(entries, dependencies or {}))
    return facts


def _ratio(value: Any) -> float | None:
    """比例归一化：0.1 / "10%" / 10 统一成 0–1；非法返回 None。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("%"):
            try:
                return max(0.0, min(float(text[:-1]) / 100.0, 1.0))
            except ValueError:
                return None
        try:
            value = float(text)
        except ValueError:
            return None
    if isinstance(value, (int, float)):
        number = float(value)
        if number > 1:
            number /= 100.0
        return max(0.0, min(number, 1.0))
    return None


def facts_from_metrics(values: Mapping[str, Any], evidence_id: str | None = None,
                       observed_at: str | None = None,
                       source: str = METRIC_SOURCE) -> list[Fact]:
    """exporter/Prometheus 采集结果：键为字段名，值可为标量或 {"samples": [...]}。"""
    return [Fact(field=str(name), value=value,
                 evidence_ids=(evidence_id,) if evidence_id else (),
                 observed_at=observed_at, source=source)
            for name, value in values.items()]


def _metric_source(field: str) -> str:
    """按字段前缀标注真实来源，报告里不能把 Redis/MQ/DB/云的读数写成 Prometheus。"""
    if field.startswith("x.cache."):
        return "redis"
    if field.startswith("x.mq."):
        return "rabbitmq"
    if field.startswith("x.db."):
        return "mysql"
    if field.startswith("x.audit."):
        return "mysql"
    if field.startswith(("x.search.", "x.log.")):
        return "search"
    if field.startswith("x.alert."):
        return "alerts"
    if field.startswith("x.storage."):
        return "object_store"
    if field.startswith("x.checksum."):
        return "object_store"
    if field.startswith("x.config_center."):
        return "config_center"
    if field.startswith("x.registry."):
        return "registry"
    if field.startswith(("x.volume.", "x.quota.", "x.iam.", "x.kms.", "x.cloud_api.",
                         "x.region.", "x.az.", "x.instance.", "x.hypervisor.", "x.vm.")):
        return "cloud"
    return METRIC_SOURCE


def facts_from_docker(containers: Iterable[Mapping[str, Any]]) -> Snapshot:
    """docker inspect 精简结果 → 容器层字段。

    期望每项含 name/state/exit_code/oom_killed/restart_count/health。
    """
    snapshot = Snapshot()
    states: list[str] = []
    oom_flags: list[bool] = []
    restarts: list[float] = []
    exit_reasons: list[str] = []
    for item in containers or []:
        name = str(item.get("name") or "unknown")
        state = str(item.get("state") or "")
        exit_code = item.get("exit_code")
        oom_killed = bool(item.get("oom_killed"))
        restart_count = item.get("restart_count")
        health = item.get("health")

        if state:
            _put(snapshot, f"k.container.state{{{name}}}", state, None, None, DOCKER_SOURCE)
            states.append(state)
        if isinstance(exit_code, int):
            _put(snapshot, f"k.container.exit_code{{{name}}}", exit_code, None, None, DOCKER_SOURCE)
            reason = ("OOMKilled" if oom_killed
                      else "Completed" if exit_code == 0 else "Error")
            _put(snapshot, f"k.container.last_exit_reason{{{name}}}", reason,
                 None, None, DOCKER_SOURCE)
            exit_reasons.append(reason)
        _put(snapshot, f"k.container.oom_killed{{{name}}}", oom_killed, None, None, DOCKER_SOURCE)
        oom_flags.append(oom_killed)
        if isinstance(restart_count, int):
            _put(snapshot, f"k.container.restart_count{{{name}}}", float(restart_count),
                 None, None, DOCKER_SOURCE)
            restarts.append(float(restart_count))
        if isinstance(health, str) and health:
            _put(snapshot, f"k.container.health{{{name}}}", health, None, None, DOCKER_SOURCE)

    if states:
        abnormal = next((state for state in states if state in {"created", "dead"}), "running")
        _put(snapshot, "k.container.state.any", abnormal, None, None, DOCKER_SOURCE)
    if oom_flags:
        _put(snapshot, "k.container.oom_killed.any", any(oom_flags), None, None, DOCKER_SOURCE)
    if exit_reasons:
        abnormal_exit = next((reason for reason in exit_reasons if reason != "Completed"), "Completed")
        _put(snapshot, "k.container.last_exit_reason", abnormal_exit, None, None, DOCKER_SOURCE)
    if restarts:
        peak = max(restarts)
        _put(snapshot, "k.container.restart_delta_10m", {"samples": [[0.0, peak]]},
             None, None, DOCKER_SOURCE)
    return snapshot


def _host_matches(pattern: str, host: str) -> bool:
    pattern = pattern.lower().strip()
    host = host.lower().strip()
    if not pattern:
        return True  # 未写 host 的规则匹配任意主机
    if pattern == host:
        return True
    if pattern.startswith("*."):
        suffix = pattern[1:]
        return host.endswith(suffix) and host != pattern[2:]
    return False


def _path_matches(prefix: str, path: str) -> bool:
    if not prefix or prefix == "/":
        return True
    prefix = prefix.rstrip("/")
    return path == prefix or path.startswith(prefix + "/")


def _path_entry(entry: Any) -> tuple[str, bool | None]:
    """兼容两种规则结构：纯路径字符串，或带后端健康的对象。"""
    if isinstance(entry, dict):
        backend_ok = entry.get("backend_ok")
        return str(entry.get("path") or "/"), backend_ok if isinstance(backend_ok, bool) else None
    return str(entry or "/"), None


def _ingress_match(rules: list, url: str) -> tuple[bool | None, bool | None]:
    """返回 (路由是否命中, 命中路径的后端是否健康)；无法判断时返回 (None, None)。"""
    from urllib.parse import urlsplit

    try:
        parsed = urlsplit(url)
    except ValueError:
        return None, None
    host = (parsed.hostname or "").lower()
    path = parsed.path or "/"
    if not host:
        return None, None
    hosts = [str(rule.get("host") or "") for rule in rules if isinstance(rule, dict)]
    if not any(_host_matches(item, host) for item in hosts):
        # 请求主机不在任何规则覆盖范围内：无法判断这次请求是否本应走 Ingress
        return None, None
    for rule in rules:
        if not isinstance(rule, dict) or not _host_matches(str(rule.get("host") or ""), host):
            continue
        for entry in rule.get("paths") or ["/"]:
            prefix, backend_ok = _path_entry(entry)
            if _path_matches(prefix, path):
                return True, backend_ok
    return False, None


def _apply_ingress_route(snapshot: Snapshot) -> None:
    """有请求 URL 与 Ingress 规则时派生 route_matched / 命中路径的后端健康。

    只对"本次请求命中的那条路径"给 backend_ok，避免把集群里其它 Ingress 的
    后端异常算到当前请求头上。
    """
    url = snapshot.value("p.http.url")
    rules = snapshot.value("k.ingress.rules")
    if not isinstance(url, str) or not isinstance(rules, list) or not rules:
        return
    matched, backend_ok = _ingress_match(rules, url)
    if matched is None:
        return
    snapshot.facts["k.ingress.route_matched"] = Fact(
        field="k.ingress.route_matched", value=matched, source="ingress")
    if backend_ok is not None:
        snapshot.facts["k.ingress.backend_ok"] = Fact(
            field="k.ingress.backend_ok", value=backend_ok, source="ingress")


def build_snapshot(*, records: Mapping[str, Any] | None = None,
                   texts: Iterable[tuple[str, str]] | None = None,
                   metrics: Mapping[str, Any] | None = None,
                   containers: Iterable[Mapping[str, Any]] | None = None,
                   k8s: Mapping[str, Any] | None = None,
                   k8s_evidence_id: str | None = None,
                   dependencies: Mapping[str, list[str]] | None = None,
                   evidence_id: str | None = None,
                   observed_at: str | None = None) -> Snapshot:
    """按来源合并成一个快照；同名字段以更晚的观测时间为准。

    dependencies：目标目录里的"服务 → 依赖服务"映射，仅用于发布顺序核对，
    不授权任何采集或执行。
    """
    snapshot = Snapshot()
    if records:
        snapshot.merge(facts_from_records(records))
    if texts:
        pairs = list(texts)
        snapshot.extend(facts_from_texts(pairs))
        snapshot.extend(http_facts_from_texts(pairs))
        snapshot.extend(change_facts_from_texts(pairs, dependencies=dependencies))
    if metrics:
        for name, value in metrics.items():
            source = _metric_source(str(name))
            snapshot.extend(facts_from_metrics(
                {name: value},
                # 直采字段没有落盘证据编号，不能借用 Prometheus 的合成编号
                evidence_id=evidence_id if source == METRIC_SOURCE else None,
                observed_at=observed_at, source=source))
    if containers:
        snapshot.merge(facts_from_docker(containers))
    if k8s:
        snapshot.extend(facts_from_metrics(k8s, evidence_id=k8s_evidence_id,
                                           source="kubernetes"))
    _apply_ingress_route(snapshot)
    _apply_observed_canary(snapshot)
    return snapshot


def _apply_observed_canary(snapshot: Snapshot) -> None:
    """有独立观测的流量比例时，以观测值为"实际比例"，平台自报值另存。

    没有观测值就保持原样（平台值或缺失），不做任何推算。
    """
    observed = snapshot.value("x.canary.observed_ratio")
    if not isinstance(observed, (int, float)) or isinstance(observed, bool):
        return
    plan = snapshot.value("x.canary.plan_ratio")
    platform = snapshot.value("x.canary.actual_ratio")
    source = "canary"
    if platform is not None:
        snapshot.facts["x.canary.platform_ratio"] = Fact(
            field="x.canary.platform_ratio", value=platform, source="changes")
    snapshot.facts["x.canary.actual_ratio"] = Fact(
        field="x.canary.actual_ratio", value=float(observed), source=source)
    if isinstance(plan, (int, float)) and not isinstance(plan, bool):
        delta = abs(float(plan) - float(observed))
        snapshot.facts["x.canary.ratio_delta"] = Fact(
            field="x.canary.ratio_delta", value=delta, source=source,
            observed_at=snapshot.facts["x.canary.actual_ratio"].observed_at)
        settled = snapshot.value("x.canary.settled")
        if settled is True:
            snapshot.facts["x.canary.ratio_match"] = Fact(
                field="x.canary.ratio_match",
                value=delta <= _threshold("canary_ratio_tolerance", 0.1),
                source=source)

