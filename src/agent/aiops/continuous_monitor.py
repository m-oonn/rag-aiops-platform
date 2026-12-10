"""Opt-in Prometheus service watcher with durable incidents and no remediation."""

import asyncio
import json
import logging
import math
import os
from contextlib import aclosing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from src.database.models import AiopsRun, OpsWatchIncident, OpsWatchServiceState
from src.database.sql_session import SessionLocal
from src.probe.protocol import redact
from src.settings import settings

logger = logging.getLogger(__name__)

FAILURE_THRESHOLD = 3
RECOVERY_THRESHOLD = 2
_MAX_EVIDENCE_SAMPLES = 20


def classify_up_samples(payload: dict[str, Any], now: datetime, stale_after_seconds: int):
    """Classify fresh binary health samples; the original signal stays attached."""
    source = payload.get("data_source") if isinstance(payload, dict) else None
    samples = payload.get("samples") if isinstance(payload, dict) else None
    if source not in {"prometheus", "windows_probe"}:
        detail = payload.get("error") if isinstance(payload, dict) else None
        reason = redact(detail)[:240] if isinstance(detail, str) and detail.strip() else "collection source unavailable"
        return "unknown", [], reason
    if not isinstance(samples, list) or not samples:
        return "unknown", [], "no matching Prometheus samples"

    now = now.astimezone(timezone.utc)
    normalized = []
    seen = {}
    for sample in samples:
        if not isinstance(sample, dict):
            return "unknown", [], "invalid Prometheus sample"
        try:
            timestamp = float(sample["sample_time_unix"])
            value = float(sample["value"])
        except (KeyError, TypeError, ValueError):
            return "unknown", [], "sample is missing a timestamp or value"
        if not math.isfinite(timestamp) or value not in (0.0, 1.0):
            return "unknown", [], "sample value or timestamp is invalid"
        series_key = str(sample.get("series_key") or sample.get("instance") or "").strip()
        if not series_key:
            return "unknown", [], "sample is missing a stable series identity"
        age = now.timestamp() - timestamp
        if age < -5:
            return "unknown", [], "sample timestamp is ahead of the monitor clock"
        if age > stale_after_seconds:
            return "unknown", [], "Prometheus sample is stale"
        if series_key in seen:
            if seen[series_key] != (timestamp, value):
                return "unknown", [], "conflicting samples for the same series"
            continue
        seen[series_key] = (timestamp, value)
        normalized.append({
            "instance": str(sample.get("instance", "")),
            "series_key": series_key,
            "value": value,
            "sample_time": datetime.fromtimestamp(timestamp, timezone.utc).isoformat(),
        })

    status = "unhealthy" if any(sample["value"] == 0.0 for sample in normalized) else "healthy"
    return status, normalized, None


def record_observation(db, service_name: str, payload: dict[str, Any], now: datetime,
                       stale_after_seconds: int = 120) -> dict[str, Any]:
    observation, samples, error = classify_up_samples(payload, now, stale_after_seconds)
    state = db.query(OpsWatchServiceState).filter_by(service_name=service_name).one_or_none()
    if state is None:
        state = OpsWatchServiceState(service_name=service_name)
        db.add(state)
        db.flush()

    watermarks = {}
    for signature in state.latest_sample_signature or []:
        key, separator, timestamp = signature.rpartition("|")
        if separator:
            watermarks[key] = timestamp
    if observation != "unknown":
        # Replayed samples cannot change the current signal or the incident's recovery scope.
        samples = [sample for sample in samples
                   if sample["sample_time"] >= watermarks.get(sample["series_key"], "")]
        if not samples:
            state.last_observed_at = now
            db.commit()
            return {"observation": state.latest_observation, "status": state.status, "transition": None,
                    "new_sample": False, "incident_id": state.active_incident_id, "diagnosis_status": None}
        observation = "unhealthy" if any(sample["value"] == 0.0 for sample in samples) else "healthy"

    incident = (db.query(OpsWatchIncident).filter_by(incident_uid=state.active_incident_id).one_or_none()
                if state.active_incident_id else None)
    recovery_baseline = {}
    if incident:
        evidence = dict(incident.evidence or {})
        recovery_baseline.update(evidence.get("failed_series", {}))
        for row in evidence.get("trigger_samples", []) + evidence.get("latest_bad_samples", []):
            for sample in row.get("samples", []):
                if sample.get("value") == 0:
                    key = sample.get("series_key") or sample.get("instance")
                    recovery_baseline[key] = max(recovery_baseline.get(key, ""), sample["sample_time"])
        for sample in samples:
            if sample["value"] == 0:
                key = sample["series_key"]
                recovery_baseline[key] = max(recovery_baseline.get(key, ""), sample["sample_time"])
        # Keep failure identities for the whole incident, beyond the bounded sample tail.
        evidence["failed_series"] = dict(recovery_baseline)
        incident.evidence = evidence
        for row in evidence.get("recovery_samples", []):
            for sample in row.get("samples", []):
                key = sample.get("series_key") or sample.get("instance")
                if key in recovery_baseline:
                    recovery_baseline[key] = max(recovery_baseline[key], sample["sample_time"])
        if observation == "healthy" and not recovery_baseline.keys() <= {s["series_key"] for s in samples}:
            observation, error = "unknown", "previously failing series are missing from the current samples"

    if observation != "unknown":
        new_samples = [sample for sample in samples
                       if sample["series_key"] not in watermarks
                       or sample["sample_time"] > watermarks[sample["series_key"]]]
        if not new_samples:
            state.last_observed_at = now
            db.commit()
            return {"observation": state.latest_observation, "status": state.status, "transition": None,
                    "new_sample": False, "incident_id": state.active_incident_id, "diagnosis_status": None}
        watermarks.update({sample["series_key"]: sample["sample_time"] for sample in new_samples})
        cutoff = now.timestamp() - stale_after_seconds
        state.latest_sample_signature = sorted(f"{key}|{timestamp}" for key, timestamp in watermarks.items()
                                               if datetime.fromisoformat(timestamp).timestamp() >= cutoff)

    previous = state.latest_observation
    last_observed = state.last_observed_at
    if last_observed is not None:
        if last_observed.tzinfo is None:
            last_observed = last_observed.replace(tzinfo=timezone.utc)
        if (now - last_observed).total_seconds() > stale_after_seconds:
            state.breach_count = 0
            state.recovery_count = 0
            state.recent_observations = []
            previous = "unknown"
    state.latest_observation = observation
    state.data_source = payload.get("data_source") if isinstance(payload, dict) else None
    state.last_observed_at = now
    state.latest_sample_at = (max(datetime.fromisoformat(sample["sample_time"]) for sample in samples)
                              if samples else None)
    state.latest_value = min((sample["value"] for sample in samples), default=None)
    state.last_error = error
    transition = None
    recent = list(state.recent_observations or [])
    latest = {"status": observation, "observed_at": now.astimezone(timezone.utc).isoformat(),
              "error": error, "data_source": state.data_source}
    if incident:
        incident.evidence = {**(incident.evidence or {}), "latest_observation": latest}

    # New healthy series cannot clear a still-fresh failing series or recount its failure.
    if observation == "unhealthy" and not any(sample["value"] == 0.0 for sample in new_samples):
        state.recovery_count = 0
        state.status = "alerting" if state.active_incident_id else "suspect"
        db.commit()
        return {"observation": observation, "status": state.status, "transition": None,
                "new_sample": True, "incident_id": state.active_incident_id, "diagnosis_status": None}

    if observation == "unknown":
        state.breach_count = 0
        state.recovery_count = 0
        state.recent_observations = []
        state.status = "alerting" if state.active_incident_id else "unknown"
        if state.active_incident_id:
            incident = db.query(OpsWatchIncident).filter_by(
                incident_uid=state.active_incident_id).one_or_none()
            if incident:
                evidence = dict(incident.evidence or {})
                evidence["recovery_samples"] = []
                incident.evidence = evidence
    else:
        signal = {"data_source": state.data_source, "signal_kind": payload.get("signal_kind", "prometheus_up")}
        if payload.get("evidence"):
            signal.update(evidence=payload["evidence"], rule=payload.get("rule"), measurement=payload.get("measurement"))
        recent = recent + [{
            "status": observation,
            "observed_at": now.astimezone(timezone.utc).isoformat(),
            **signal,
            "samples": samples,
        }] if previous == observation else [{
            "status": observation,
            "observed_at": now.astimezone(timezone.utc).isoformat(),
            **signal,
            "samples": samples,
        }]
        state.recent_observations = recent[-max(FAILURE_THRESHOLD, RECOVERY_THRESHOLD):]

        if observation == "unhealthy":
            state.breach_count = min(state.breach_count + 1, FAILURE_THRESHOLD)
            state.recovery_count = 0
            if state.active_incident_id:
                state.status = "alerting"
                incident = db.query(OpsWatchIncident).filter_by(
                    incident_uid=state.active_incident_id).one_or_none()
                if incident:
                    evidence = dict(incident.evidence or {})
                    evidence["recovery_samples"] = []
                    latest_bad = list(evidence.get("latest_bad_samples", []))
                    latest_bad.extend(recent[-1:])
                    evidence["latest_bad_samples"] = latest_bad[-_MAX_EVIDENCE_SAMPLES:]
                    incident.evidence = evidence
            elif state.breach_count >= FAILURE_THRESHOLD:
                incident_uid = uuid4().hex
                incident = OpsWatchIncident(
                    incident_uid=incident_uid,
                    service_name=service_name,
                    status="open",
                    opened_at=now,
                    evidence={"trigger_samples": recent[-FAILURE_THRESHOLD:], "recovery_samples": [],
                              "latest_observation": latest},
                    diagnosis_status="pending" if settings.OPS_WATCH_AUTO_DIAGNOSE else "disabled",
                )
                db.add(incident)
                state.active_incident_id = incident_uid
                state.status = "alerting"
                transition = "opened"
            else:
                state.status = "suspect"
        else:
            state.breach_count = 0
            if state.active_incident_id:
                # Each failed series must advance since the last counted recovery, even with staggered scrapes.
                current = {sample["series_key"]: sample["sample_time"] for sample in samples}
                if any(current[key] <= timestamp for key, timestamp in recovery_baseline.items()):
                    state.status = "alerting"
                    db.commit()
                    return {"observation": observation, "status": state.status, "transition": None,
                            "new_sample": True, "incident_id": state.active_incident_id, "diagnosis_status": None}
                state.recovery_count = state.recovery_count + 1 if previous == "healthy" else 1
                state.status = "alerting"
                incident = db.query(OpsWatchIncident).filter_by(
                    incident_uid=state.active_incident_id).one_or_none()
                if incident:
                    evidence = dict(incident.evidence or {})
                    prior_recoveries = evidence.get("recovery_samples", []) if state.recovery_count > 1 else []
                    evidence["recovery_samples"] = (prior_recoveries + recent[-1:])[-RECOVERY_THRESHOLD:]
                    incident.evidence = evidence
                if state.recovery_count >= RECOVERY_THRESHOLD:
                    if incident:
                        incident.status = "resolved"
                        incident.resolved_at = now
                    state.active_incident_id = None
                    state.recovery_count = 0
                    state.status = "healthy"
                    transition = "resolved"
            else:
                state.recovery_count = 0
                state.status = "healthy"

    db.commit()
    return {
        "observation": observation,
        "status": state.status,
        "transition": transition,
        "new_sample": observation != "unknown",
        "incident_id": state.active_incident_id or (incident.incident_uid if transition == "resolved" else None),
        "diagnosis_status": (incident.diagnosis_status if transition == "opened" else None),
    }


def _reset_after_restart() -> None:
    with SessionLocal() as db:
        states = db.query(OpsWatchServiceState).all()
        for state in states:
            state.latest_observation = "unknown"
            state.breach_count = 0
            state.recovery_count = 0
            state.recent_observations = []
            state.status = "alerting" if state.active_incident_id else "unknown"
            state.last_error = "monitor worker restarted; waiting for fresh samples"
        for incident in db.query(OpsWatchIncident).filter(
                OpsWatchIncident.diagnosis_status.in_(["pending", "running"])).all():
            if incident.diagnosis_status == "pending" and not incident.diagnosis_thread_id:
                if incident.status != "open":
                    incident.diagnosis_status = "skipped"
                continue
            incident.diagnosis_status = "interrupted"
            _interrupt_linked_run(db, incident.diagnosis_thread_id)
        db.commit()


def _interrupt_linked_run(db, thread_id):
    if thread_id:
        from src.agent.aiops.run_store import _failure_report
        updated = db.query(AiopsRun).filter_by(thread_id=thread_id, user_id=None, status="running").update(
            {"status": "failed", "report": _failure_report("自动诊断已中断，请核对监察事件后重新发起诊断"),
             "updated_at": datetime.now(timezone.utc), "terminal_approval": None})
        if updated:
            report = db.query(AiopsRun.report).filter_by(thread_id=thread_id).scalar()
            db.query(OpsWatchIncident).filter_by(diagnosis_thread_id=thread_id).update({"diagnosis_report": report})


def _diagnosis_trigger_samples(evidence: Any) -> list[dict[str, Any]]:
    """Project persisted trigger observations to a small, label-free model context."""
    if not isinstance(evidence, dict):
        return []
    observations = evidence.get("trigger_samples")
    if not isinstance(observations, list):
        return []

    projected = []
    for observation in observations[-FAILURE_THRESHOLD:]:
        if not isinstance(observation, dict):
            continue
        observed_at = _normalized_timestamp(observation.get("observed_at"))
        source_samples = observation.get("samples")
        if not observed_at or not isinstance(source_samples, list):
            continue
        samples = []
        for sample in source_samples:
            if not isinstance(sample, dict):
                continue
            try:
                value = float(sample["value"])
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            sample_time = _normalized_timestamp(sample.get("sample_time"))
            if value not in (0.0, 1.0) or not sample_time:
                continue
            samples.append({
                "sample_time": sample_time,
                **({"up": int(value)} if observation.get("data_source", "prometheus") == "prometheus" else {"healthy": bool(value)}),
            })
        if samples:
            # Keep the signal that opened the incident when the model context is bounded.
            samples.sort(key=lambda sample: sample.get("up", sample.get("healthy")))
            samples = [{"sample": index, **sample} for index, sample in
                       enumerate(samples[:_MAX_EVIDENCE_SAMPLES], 1)]
            item = {"observed_at": observed_at, "samples": samples,
                    "signal_kind": observation.get("signal_kind", "prometheus_up")}
            if observation.get("data_source") == "windows_probe":
                measurement = observation.get("measurement") or {}
                rule = observation.get("rule") or {}
                if isinstance(measurement, dict) and isinstance(rule, dict):
                    item["measurement"] = {key: value for key, value in measurement.items()
                        if key in {"http_status", "elapsed_ms", "http_error", "error_count", "window_complete", "event_loop_lag_ms"}
                        and (type(value) is bool or (type(value) in (int, float) and math.isfinite(value)))}
                    item["rule"] = {key: value for key, value in rule.items()
                        if key in {"max_elapsed_ms", "max_event_loop_lag_ms"}
                        and type(value) in (int, float) and math.isfinite(value)}
            projected.append(item)
    return projected


def _normalized_timestamp(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    try:
        return parsed.astimezone(timezone.utc).isoformat()
    except OverflowError:
        return None


def _diagnosis_prompt(incident_uid: str, service_name: str, opened_at: str,
                      evidence: Any) -> str:
    trigger_samples = _diagnosis_trigger_samples(evidence)
    sample_context = json.dumps(trigger_samples, ensure_ascii=True, separators=(",", ":"))
    failed = [row for row in trigger_samples if any(
        sample.get("up", sample.get("healthy")) == 0 for sample in row["samples"]
    )]
    if not failed:
        phenomenon = "触发样本缺失或不可读取，当前摘要无法核实异常信号。"
    elif all(row["signal_kind"] == "prometheus_up" for row in failed):
        phenomenon = f"保留的 {len(failed)} 轮样本中，均有至少一个匹配实例的 up 值为 0。"
    else:
        phenomenon = f"保留的 {len(failed)} 轮样本记录了已登记检查的异常。"
    return (
        f"监察器在 {opened_at} 为服务 {service_name} 打开事件。" + phenomenon +
        f"事件 {incident_uid} 持久化的触发样本摘要为 {sample_context}。"
        "这些时间和值只界定观察到的现象，不能单独证明根因；请结合当前已配置的现场只读工具调查，"
        "把现场证据与参考资料分开，区分已确认原因、已定位故障层和未查明事项；"
        "不要把监控现象当成根因，也不要执行修复或变更。"
    )


@contextmanager
def _single_process_lock():
    lock_path = Path(settings.BASE_DIR) / "data" / "ops-watch.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(b"0")
        handle.flush()
    handle.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            unlock = lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            unlock = lambda: fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        handle.close()
        yield False
        return
    try:
        yield True
    finally:
        unlock()
        handle.close()


def _claim_incident_for_diagnosis(incident_uid: str) -> tuple[bool, str | None, Any]:
    """同步：把事件从 pending 抢成 running。返回 (是否继续, opened_at, evidence)。

    抢锁走 CAS（`WHERE diagnosis_status='pending'`）。取消路径可能先于本线程把行写成
    interrupted，此时 CAS 命中 0 行，本线程放弃，不会把终态又盖回 running。
    """
    with SessionLocal() as db:
        incident = db.query(OpsWatchIncident).filter_by(incident_uid=incident_uid).one_or_none()
        if not incident or incident.diagnosis_status != "pending":
            return False, None, None
        if incident.status != "open":
            db.query(OpsWatchIncident).filter_by(
                incident_uid=incident_uid, diagnosis_status="pending",
            ).update({"diagnosis_status": "skipped"})
            db.commit()
            return False, None, None
        opened_at = incident.opened_at.isoformat()
        evidence = incident.evidence
        claimed = db.query(OpsWatchIncident).filter_by(
            incident_uid=incident_uid, diagnosis_status="pending",
        ).update({"diagnosis_status": "running"})
        db.commit()
        if not claimed:
            return False, None, None
        return True, opened_at, evidence


def _bind_incident_thread(incident_uid: str, thread_id: str) -> None:
    """同步：在开始消费诊断前先落主体绑定。"""
    with SessionLocal() as db:
        db.query(OpsWatchIncident).filter_by(incident_uid=incident_uid).update(
            {"diagnosis_thread_id": thread_id})
        db.commit()


def _finalize_incident_diagnosis(incident_uid: str, thread_id: str | None,
                                 status: str, report: str | None,
                                 only_if_active: bool = False) -> None:
    """同步：诊断结束后回写事件状态。

    only_if_active 用于取消路径：抢锁线程可能还没提交（行仍是 pending）也可能刚提交
    running，两种顺序都要收尾；但若抢锁已判 skipped/已由别的路径收尾，就不再覆盖。
    配 `_claim_incident_for_diagnosis` 的 CAS，两种提交顺序收敛到同一结果。
    """
    with SessionLocal() as db:
        incident = db.query(OpsWatchIncident).filter_by(incident_uid=incident_uid).one_or_none()
        if not incident:
            return
        if only_if_active and incident.diagnosis_status not in {"pending", "running"}:
            return
        linked_run = (db.query(AiopsRun).filter_by(thread_id=thread_id, user_id=None).one_or_none()
                      if thread_id else None)
        if linked_run and linked_run.status not in {"running", "approved", "rejected"}:
            status, report = linked_run.status, linked_run.report
        incident.diagnosis_status = status
        incident.diagnosis_thread_id = thread_id
        incident.diagnosis_report = report
        if status == "interrupted":
            _interrupt_linked_run(db, thread_id)
        db.commit()


async def _diagnose_incident(incident_uid: str, service_name: str, semaphore: asyncio.Semaphore):
    from src.agent.aiops import aiops_service

    async with semaphore:
        report = None
        thread_id = None
        status = "failed"
        finalize_needed = False
        finalized = False
        try:
            # SessionLocal 是同步 SQLAlchemy；全部丢到线程池，别堵事件循环。
            # 抢锁放在 try 内：取消可能正好落在这次 await 上，必须由 finally 收尾，
            # 否则行会永久停在 running（线程里的 commit 不受协程取消影响）。
            should_run, opened_at, evidence = await asyncio.to_thread(
                _claim_incident_for_diagnosis, incident_uid
            )
            if not should_run:
                return
            finalize_needed = True

            prompt = _diagnosis_prompt(incident_uid, service_name, opened_at, evidence)
            async with aclosing(aiops_service.execute(
                    user_input=prompt,
                    session_id=f"watch-{incident_uid[:18]}",
                    user_id=None,
                    terminal_enabled=False,
                    persist_run=True,
            )) as events:
                async for event in events:
                    new_thread_id = event.get("thread_id")
                    if new_thread_id and new_thread_id != thread_id:
                        thread_id = new_thread_id
                        # execute yields its status before the planner starts.
                        # Persist the principal binding before consuming that work.
                        await asyncio.to_thread(_bind_incident_thread, incident_uid, thread_id)
                    if event.get("type") == "complete":
                        report = event.get("response", "")
                        status = "completed"
                    elif event.get("type") == "pending_review":
                        report = event.get("draft") or event.get("response") or ""
                        status = "pending_review"
                    elif event.get("type") == "error":
                        report = event.get("response") or event.get("message", "诊断失败")
        except asyncio.CancelledError:
            # 取消可能落在抢锁 await 上（finalize_needed 仍为 False）：线程里的 commit
            # 不受协程取消影响，行可能已经是 running，也可能还是 pending。
            # 两种情况都必须收尾，否则行永久停在 running —— 这正是 flaky 的根因。
            # `_claim_incident_for_diagnosis` 的 CAS 保证：即使线程晚于这里提交，
            # `WHERE diagnosis_status='pending'` 命中 0 行，不会把终态盖回 running。
            status = "interrupted"
            report = "自动诊断已中断，可核对事件后重新发起诊断"
            # 关停路径上不能再 await：`await asyncio.to_thread(...)` 自身会被这次取消打断，
            # 线程里的写入与随后的 raise 形成竞态。这里同步落库，一次 commit 的代价换确定性。
            _finalize_incident_diagnosis(
                incident_uid, thread_id, status, report, only_if_active=True,
            )
            finalized = True
            raise
        except Exception as exc:
            report = f"自动诊断失败（{type(exc).__name__}）"
        finally:
            if finalize_needed and not finalized:
                try:
                    await asyncio.to_thread(
                        _finalize_incident_diagnosis, incident_uid, thread_id, status, report
                    )
                except asyncio.CancelledError:
                    # 收尾的 await 本身被取消：线程可能还没提交，行会停在 running，
                    # 而调用方紧接着就会读库。同步补一次，保持收尾确定性。
                    _finalize_incident_diagnosis(
                        incident_uid, thread_id, status, report, only_if_active=True,
                    )
                    raise


def _record_service_observation(service_name: str, payload: dict, now: datetime) -> None:
    with SessionLocal() as db:
        record_observation(
            db, service_name, payload, now,
            settings.OPS_WATCH_STALE_AFTER_SECONDS,
        )


def _list_pending_incidents(services: list[str]) -> list[tuple[str, str]]:
    with SessionLocal() as db:
        rows = db.query(OpsWatchIncident.incident_uid, OpsWatchIncident.service_name).filter(
            OpsWatchIncident.diagnosis_status == "pending",
            OpsWatchIncident.service_name.in_(services),
        ).order_by(OpsWatchIncident.opened_at, OpsWatchIncident.id).all()
        return [(uid, service_name) for uid, service_name in rows]


async def run_continuous_watch() -> None:
    """Run one durable watcher; repeated unknown samples never count as recovery."""
    if not settings.OPS_WATCH_ENABLED:
        return
    services = list(dict.fromkeys(name.strip() for name in settings.OPS_WATCH_SERVICES.split(",") if name.strip()))
    if not services:
        logger.error("OPS_WATCH_ENABLED is true but OPS_WATCH_SERVICES is empty")
        return
    from src.agent.aiops.watch_signals import parse_checks, poll_probe_check
    try:
        probe_checks = parse_checks(settings.OPS_WATCH_PROBE_CHECKS, services)
        collector = None
        if probe_checks:
            from src.probe.windows.config import load_config
            from src.probe.windows.collector import WindowsCollector
            collector = WindowsCollector(load_config(settings.OPS_WATCH_PROBE_CONFIG))
            for name, check in probe_checks.items():
                if check["kind"] == "http":
                    dep = collector.config.dependency(check["dependency"])
                    if not dep.health_scheme:
                        raise ValueError("business checks require an HTTP health entry")
                else:
                    from src.probe.windows.config import allowed_text_path
                    if not allowed_text_path(collector.config, name, check["path"]):
                        raise ValueError("desktop snapshot must be a configured Probe text log")
    except (ValueError, OSError, TypeError):
        logger.exception("Invalid continuous monitor Probe checks; watcher not started")
        return
    if settings.OPS_WATCH_INTERVAL_SECONDS < 5 or settings.OPS_WATCH_STALE_AFTER_SECONDS < settings.OPS_WATCH_INTERVAL_SECONDS:
        logger.error("Invalid continuous monitor interval or stale-sample limit")
        return

    while True:
        with _single_process_lock() as acquired:
            if not acquired:
                logger.info("Continuous monitor is already running in another process; retrying")
            else:
                try:
                    await asyncio.to_thread(_reset_after_restart)
                except Exception as exc:
                    logger.warning("Continuous monitor state could not be restored (error_type=%s); retrying",
                                   type(exc).__name__)
                    acquired = False
            if acquired:
                from mcp_servers.prometheus_client import PrometheusClient, use_prometheus_backend
                diagnosis_semaphore = asyncio.Semaphore(1)
                diagnosis_tasks: dict[str, asyncio.Task] = {}

                def diagnosis_done(uid, task):
                    diagnosis_tasks.pop(uid, None)
                    if not task.cancelled() and (error := task.exception()) is not None:
                        logger.warning("Continuous monitor diagnosis failed (incident=%s, error_type=%s)",
                                       uid, type(error).__name__)

                poll_tasks: dict[str, asyncio.Task] = {}
                client_task = None
                try:
                    use_prometheus = any(name not in probe_checks for name in services) and use_prometheus_backend()

                    async def poll(service_name):
                        try:
                            if service_name in probe_checks:
                                return await asyncio.to_thread(poll_probe_check, collector, service_name, probe_checks[service_name])
                            if client_task:
                                client = await client_task
                                return await asyncio.to_thread(client.query_up, service_name)
                            return {"data_source": "unavailable", "samples": [], "error": "Prometheus backend is not configured"}
                        except Exception as exc:
                            return {"data_source": "unavailable", "samples": [], "error": type(exc).__name__}

                    while True:
                        try:
                            if use_prometheus and (client_task is None or (
                                    client_task.done() and client_task.exception() is not None)):
                                client_task = asyncio.create_task(asyncio.to_thread(PrometheusClient))
                            for name in services:
                                if name not in poll_tasks:
                                    poll_tasks[name] = asyncio.create_task(poll(name))
                            await asyncio.wait(poll_tasks.values(), timeout=settings.OPS_WATCH_INTERVAL_SECONDS)
                            for service_name in services:
                                task = poll_tasks[service_name]
                                if task.done():
                                    del poll_tasks[service_name]
                                    payload = task.result()
                                else:
                                    # Keep one pending collector; cancelling to_thread cannot stop its thread.
                                    payload = {"data_source": "unavailable", "samples": [], "error": "collection_timeout"}
                                try:
                                    await asyncio.to_thread(
                                        _record_service_observation,
                                        service_name, payload, datetime.now(timezone.utc),
                                    )
                                except Exception as exc:
                                    logger.warning("Continuous monitor service failed (service=%s, error_type=%s); retrying",
                                                   service_name, type(exc).__name__)
                            if settings.OPS_WATCH_AUTO_DIAGNOSE:
                                pending = await asyncio.to_thread(_list_pending_incidents, services)
                                for uid, service_name in pending:
                                    if uid not in diagnosis_tasks:
                                        task = asyncio.create_task(_diagnose_incident(uid, service_name, diagnosis_semaphore))
                                        diagnosis_tasks[uid] = task
                                        task.add_done_callback(lambda task, uid=uid: diagnosis_done(uid, task))
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            logger.warning("Continuous monitor poll failed (error_type=%s); retrying",
                                           type(exc).__name__)
                        await asyncio.sleep(settings.OPS_WATCH_INTERVAL_SECONDS)
                finally:
                    tasks = [*diagnosis_tasks.values(), *poll_tasks.values()]
                    if client_task:
                        tasks.append(client_task)
                    for task in tasks:
                        task.cancel()
                    if tasks:
                        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.sleep(settings.OPS_WATCH_INTERVAL_SECONDS)
