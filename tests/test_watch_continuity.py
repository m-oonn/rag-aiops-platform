"""Monitor continuity without external collectors or model calls."""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

from src.agent.aiops import continuous_monitor as monitor
from src.database.models import AiopsRun, OpsWatchIncident, OpsWatchServiceState


def payload(now, value=0, key="one"):
    return {"data_source": "prometheus", "samples": [
        {"series_key": key, "sample_time_unix": now.timestamp(), "value": value}]}


@pytest.mark.parametrize('age', [10, 180], ids=['same-scrape', 'stale-scrape'])
def test_prometheus_evaluation_times_do_not_create_new_watch_samples(db, monkeypatch, age):
    from mcp_servers import prometheus_client as module
    now = datetime.now(timezone.utc)
    scrape = now.timestamp() - age
    monkeypatch.setattr(module.settings, 'MONITOR_BACKEND', 'prometheus')
    monkeypatch.setattr(module.settings, 'PROMETHEUS_URL', 'http://prometheus.test')
    monkeypatch.setattr(module.PrometheusClient, '_probe', lambda self: True)
    calls = []
    def get(*args, params, **kwargs):
        calls.append(dict(params))
        value = str(scrape) if params['query'].startswith('timestamp(') else '0'
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
            'status':'success', 'data':{'resultType':'vector', 'result':[
                {'metric':{'instance':'app-1', 'job':'app'}, 'value':[params['time'], value]}]}})
    monkeypatch.setattr(module.requests, 'get', get)
    client = module.PrometheusClient()
    for offset in (0, 10, 20):
        monitor.record_observation(db, 'app', client.query_up('app'), now + timedelta(seconds=offset), 120)
    state = db.query(OpsWatchServiceState).one()
    assert db.query(OpsWatchIncident).count() == 0
    assert state.breach_count == (1 if age == 10 else 0)
    assert len(calls) == 6
    assert all(calls[index]['time'] == calls[index + 1]['time'] for index in (0, 2, 4))


@pytest.mark.parametrize('timestamp_shape', ['reordered', 'missing', 'duplicate', 'failed'])
def test_prometheus_scrape_times_match_complete_series_labels(monkeypatch, timestamp_shape):
    from mcp_servers import prometheus_client as module
    now = datetime.now(timezone.utc).timestamp()
    monkeypatch.setattr(module.settings, 'MONITOR_BACKEND', 'prometheus')
    monkeypatch.setattr(module.settings, 'PROMETHEUS_URL', 'http://prometheus.test')
    monkeypatch.setattr(module.PrometheusClient, '_probe', lambda self: True)
    def get(*args, params, **kwargs):
        stamp = params['query'].startswith('timestamp(')
        if stamp and timestamp_shape == 'failed':
            raise OSError('query unavailable')
        rows = [{'metric':{'instance':'same-host', 'job':job}, 'value':[params['time'], value]}
                for job, value in [('a', str(now - 10) if stamp else '0'), ('b', str(now - 20) if stamp else '1')]]
        if stamp:
            rows.reverse()
            if timestamp_shape == 'missing': rows.pop()
            if timestamp_shape == 'duplicate': rows.append(rows[0])
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
            'status':'success', 'data':{'resultType':'vector', 'result':rows}})
    monkeypatch.setattr(module.requests, 'get', get)
    result = module.PrometheusClient().query_up('app')
    if timestamp_shape != 'reordered':
        assert result['data_source'] == 'unavailable' and result['samples'] == []
    else:
        assert [(row['value'], row['sample_time_unix']) for row in result['samples']] == [(0, now - 10), (1, now - 20)]


def test_out_of_order_sample_cannot_open_an_incident(db):
    now = datetime.now(timezone.utc)
    for offset in (0, 10, 0):
        result = monitor.record_observation(db, "service", payload(now + timedelta(seconds=offset)), now + timedelta(seconds=20))
    assert result["new_sample"] is False
    assert db.query(OpsWatchIncident).count() == 0
    assert db.query(OpsWatchServiceState).one().breach_count == 2


def test_conflicting_duplicate_series_is_unknown():
    now = datetime.now(timezone.utc)
    sample = payload(now)
    sample["samples"] += payload(now, 1)["samples"]
    assert monitor.classify_up_samples(sample, now, 120)[0] == "unknown"


def test_identical_duplicate_series_is_counted_once():
    now = datetime.now(timezone.utc)
    sample = payload(now)
    sample["samples"] *= 2
    assert len(monitor.classify_up_samples(sample, now, 120)[1]) == 1


def test_new_bad_series_is_not_blocked_by_unchanged_healthy_series(db):
    now = datetime.now(timezone.utc)
    for offset in (0, 10, 20):
        sample = payload(now, 1, "healthy")
        sample["samples"] += payload(now + timedelta(seconds=offset), 0, "bad")["samples"]
        result = monitor.record_observation(db, "mixed", sample, now + timedelta(seconds=offset))
    assert result["transition"] == "opened"


def test_new_healthy_series_cannot_resolve_an_unchanged_fresh_failure(db):
    now = datetime.now(timezone.utc)
    for offset in (0, 10, 20):
        sample = payload(now + timedelta(seconds=offset), 0, "bad")
        sample["samples"] += payload(now + timedelta(seconds=offset), 1, "healthy")["samples"]
        monitor.record_observation(db, "mixed", sample, now + timedelta(seconds=offset))
    incident_id = db.query(OpsWatchIncident).one().incident_uid
    for offset in (30, 40):
        sample = payload(now + timedelta(seconds=20), 0, "bad")
        sample["samples"] += payload(now + timedelta(seconds=offset), 1, "healthy")["samples"]
        result = monitor.record_observation(db, "mixed", sample, now + timedelta(seconds=offset))
    assert result["transition"] is None
    assert db.query(OpsWatchIncident).filter_by(incident_uid=incident_id).one().status == "open"
    state = db.query(OpsWatchServiceState).filter_by(service_name="mixed").one()
    assert state.recovery_count == 0
    assert state.latest_value == 0
    for offset in (50, 60):
        sample = payload(now + timedelta(seconds=offset), 1, "bad")
        sample["samples"] += payload(now + timedelta(seconds=offset), 1, "healthy")["samples"]
        result = monitor.record_observation(db, "mixed", sample, now + timedelta(seconds=offset))
    assert result["transition"] == "resolved"


def test_stale_sample_breaks_failure_streak(db):
    now = datetime.now(timezone.utc)
    monitor.record_observation(db, "gap", payload(now, 0), now, 120)
    monitor.record_observation(db, "gap", payload(now + timedelta(seconds=10), 0), now + timedelta(seconds=10), 120)
    result = monitor.record_observation(db, "gap", payload(now, 0), now + timedelta(seconds=300), 120)
    assert result["observation"] == "unknown"
    assert db.query(OpsWatchServiceState).one().breach_count == 0


@pytest.mark.parametrize('missing', [True, False], ids=['missing-failed-series', 'repeated-recovery'])
def test_unrelated_series_cannot_supply_missing_recovery_samples(db, missing):
    now = datetime.now(timezone.utc)
    for offset in (0, 10, 20):
        monitor.record_observation(db, 'recover', payload(now + timedelta(seconds=offset), 0, 'bad'),
                                   now + timedelta(seconds=offset))
    for offset in (30, 40):
        sample = payload(now + timedelta(seconds=offset), 1, 'other')
        if not missing:
            sample['samples'] += payload(now + timedelta(seconds=30), 1, 'bad')['samples']
        result = monitor.record_observation(db, 'recover', sample, now + timedelta(seconds=offset))
    assert result['transition'] is None
    state = db.query(OpsWatchServiceState).one()
    assert state.recovery_count == (0 if missing else 1)
    assert db.query(OpsWatchIncident).one().status == 'open'
    if missing:
        assert state.latest_observation == 'unknown'


def test_long_incident_keeps_every_failed_series_after_sample_tail_rolls_over(db):
    now = datetime.now(timezone.utc)
    for offset in (0, 10, 20):
        monitor.record_observation(db, 'long', payload(now + timedelta(seconds=offset), 0, 'a'),
                                   now + timedelta(seconds=offset))
    later_failure = payload(now + timedelta(seconds=30), 0, 'a')
    later_failure['samples'] += payload(now + timedelta(seconds=30), 0, 'b')['samples']
    monitor.record_observation(db, 'long', later_failure, now + timedelta(seconds=30))
    for offset in range(40, 270, 10):
        monitor.record_observation(db, 'long', payload(now + timedelta(seconds=offset), 0, 'a'),
                                   now + timedelta(seconds=offset))
    for offset in (270, 280):
        result = monitor.record_observation(db, 'long', payload(now + timedelta(seconds=offset), 1, 'a'),
                                            now + timedelta(seconds=offset))
        assert result['observation'] == 'unknown'
        assert result['transition'] is None
    assert db.query(OpsWatchIncident).one().status == 'open'


def test_asynchronous_failed_series_can_each_supply_two_recoveries(db):
    now = datetime.now(timezone.utc)
    def observe(a, b, offset, value=1, value_b=None):
        sample = payload(now + timedelta(seconds=a), value, 'a')
        sample['samples'] += payload(now + timedelta(seconds=b), value if value_b is None else value_b, 'b')['samples']
        return monitor.record_observation(db, 'async', sample, now + timedelta(seconds=offset))
    for offset in (0, 10, 20):
        observe(offset, offset, offset, 0)
    assert observe(30, 20, 30, value_b=0)['transition'] is None
    assert observe(30, 35, 35)['transition'] is None
    assert observe(40, 35, 40)['transition'] is None
    assert observe(40, 45, 45)['transition'] == 'resolved'
    recoveries = db.query(OpsWatchIncident).one().evidence['recovery_samples']
    assert len(recoveries) == 2
    for key in ('a', 'b'):
        assert len({s['sample_time'] for row in recoveries for s in row['samples'] if s['series_key'] == key}) == 2


@pytest.mark.parametrize("recovering", [False, True], ids=["fault-gap", "recovery-gap"])
def test_unsampled_gap_breaks_consecutive_observation_streak(db, recovering):
    now = datetime.now(timezone.utc)
    for offset in (0, 10, 20) if recovering else (0, 10):
        monitor.record_observation(db, "paused", payload(now + timedelta(seconds=offset), 0),
                                   now + timedelta(seconds=offset), 120)
    if recovering:
        monitor.record_observation(db, "paused", payload(now + timedelta(seconds=30), 1),
                                   now + timedelta(seconds=30), 120)
    later = now + timedelta(seconds=600)
    result = monitor.record_observation(db, "paused", payload(later, 1 if recovering else 0), later, 120)
    assert result["transition"] is None
    state = db.query(OpsWatchServiceState).one()
    assert (state.recovery_count if recovering else state.breach_count) == 1
    assert db.query(OpsWatchIncident).count() == (1 if recovering else 0)


def test_resolved_incident_is_skipped_before_queued_diagnosis(db, monkeypatch):
    import src.agent.aiops as package
    db.add(OpsWatchIncident(incident_uid="resolved", service_name="svc", opened_at=datetime.now(timezone.utc), status="resolved", diagnosis_status="pending"))
    db.commit()
    calls = []
    async def execute(**kwargs):
        calls.append(kwargs)
        yield {"type": "complete"}
    monkeypatch.setattr(monitor, "SessionLocal", sessionmaker(bind=db.get_bind()))
    monkeypatch.setattr(package, "aiops_service", SimpleNamespace(execute=execute))
    asyncio.run(monitor._diagnose_incident("resolved", "svc", asyncio.Semaphore(1)))
    assert calls == []
    db.expire_all()
    assert db.query(OpsWatchIncident).one().diagnosis_status == "skipped"


def test_cancelled_diagnosis_records_interruption(db, monkeypatch):
    import src.agent.aiops as package
    db.add(OpsWatchIncident(incident_uid="cancel", service_name="svc", opened_at=datetime.now(timezone.utc), status="open", diagnosis_status="pending"))
    db.add(AiopsRun(thread_id="watch-cancel", user_id=None, query="watch", status="running"))
    db.commit()
    async def execute(**kwargs):
        yield {"type": "status", "thread_id": "watch-cancel"}
        raise asyncio.CancelledError
    monkeypatch.setattr(monitor, "SessionLocal", sessionmaker(bind=db.get_bind()))
    monkeypatch.setattr(package, "aiops_service", SimpleNamespace(execute=execute))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(monitor._diagnose_incident("cancel", "svc", asyncio.Semaphore(1)))
    db.expire_all()
    assert db.query(OpsWatchIncident).one().diagnosis_status == "interrupted"
    assert db.query(AiopsRun).one().status == "failed"


@pytest.mark.parametrize("late_cancel", [False, True])
def test_watch_finalizer_keeps_the_latest_persisted_run(db, monkeypatch, late_cancel):
    import src.agent.aiops as package
    factory = sessionmaker(bind=db.get_bind())
    db.add(OpsWatchIncident(incident_uid="latest", service_name="svc", opened_at=datetime.now(timezone.utc), status="open", diagnosis_status="pending"))
    db.add(AiopsRun(thread_id="watch-latest", user_id=None, query="watch", status="running"))
    db.commit()
    async def execute(**kwargs):
        yield {"type": "status", "thread_id": "watch-latest"}
        yield {"type": "pending_review", "draft": "旧草稿"}
        # Another request may complete review before the original stream closes.
        with factory() as writer:
            writer.query(AiopsRun).filter_by(thread_id="watch-latest").update(
                {"status": "completed", "report": "最新持久报告"})
            writer.commit()
        if late_cancel:
            raise asyncio.CancelledError
    monkeypatch.setattr(monitor, "SessionLocal", factory)
    monkeypatch.setattr(package, "aiops_service", SimpleNamespace(execute=execute))
    if late_cancel:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(monitor._diagnose_incident("latest", "svc", asyncio.Semaphore(1)))
    else:
        asyncio.run(monitor._diagnose_incident("latest", "svc", asyncio.Semaphore(1)))
    db.expire_all()
    incident = db.query(OpsWatchIncident).one()
    assert incident.diagnosis_status == "completed"
    assert incident.diagnosis_report == "最新持久报告"
    assert db.query(AiopsRun).one().status == "completed"


def test_restart_updates_only_linked_monitor_runs(db, monkeypatch):
    db.add_all([AiopsRun(thread_id=tid, user_id=None, query="watch", status="running") for tid in ("linked", "unrelated")])
    db.add(OpsWatchIncident(incident_uid="restart", service_name="svc", opened_at=datetime.now(timezone.utc), status="open", diagnosis_status="running", diagnosis_thread_id="linked"))
    db.commit()
    monkeypatch.setattr(monitor, "SessionLocal", sessionmaker(bind=db.get_bind()))
    monitor._reset_after_restart()
    db.expire_all()
    assert db.query(AiopsRun).filter_by(thread_id="linked").one().status == "failed"
    assert db.query(AiopsRun).filter_by(thread_id="unrelated").one().status == "running"


def test_restart_keeps_the_linked_report_draft_and_incident_projection(db, monkeypatch):
    old = datetime(2026, 1, 1, tzinfo=timezone.utc)
    db.add(AiopsRun(thread_id="draft-restart", user_id=None, query="watch", status="running",
                    report="已取得的诊断草稿", updated_at=old))
    db.add(OpsWatchIncident(incident_uid="draft-restart", service_name="svc", opened_at=old,
                           status="open", diagnosis_status="running", diagnosis_thread_id="draft-restart"))
    db.commit()
    monkeypatch.setattr(monitor, "SessionLocal", sessionmaker(bind=db.get_bind()))
    monitor._reset_after_restart()
    db.expire_all()
    run = db.query(AiopsRun).one()
    assert "已取得的诊断草稿" in run.report
    assert "中断" in run.report
    assert run.updated_at.replace(tzinfo=timezone.utc) > old
    assert db.query(OpsWatchIncident).one().diagnosis_report == run.report


@pytest.mark.parametrize("failure_stage", ["query", "record"])
def test_one_poll_failure_does_not_discard_other_services(db, monkeypatch, failure_stage):
    from mcp_servers import prometheus_client
    class Client:
        def query_up(self, name):
            if name == "broken" and failure_stage == "query":
                raise OSError("offline")
            return payload(datetime.now(timezone.utc), 1)
    @contextmanager
    def lock():
        yield True
    async def stop(delay):
        raise asyncio.CancelledError
    monkeypatch.setattr(monitor, "_single_process_lock", lock)
    monkeypatch.setattr(monitor, "SessionLocal", sessionmaker(bind=db.get_bind()))
    for key, value in {"OPS_WATCH_ENABLED": True, "OPS_WATCH_SERVICES": "broken,working", "OPS_WATCH_PROBE_CHECKS": "", "OPS_WATCH_AUTO_DIAGNOSE": False}.items():
        monkeypatch.setattr(monitor.settings, key, value)
    monkeypatch.setattr(prometheus_client, "use_prometheus_backend", lambda: True)
    monkeypatch.setattr(prometheus_client, "PrometheusClient", Client)
    record = monitor.record_observation
    def record_with_failure(db, name, *args):
        if name == "broken" and failure_stage == "record":
            raise OSError("write temporarily failed")
        return record(db, name, *args)
    monkeypatch.setattr(monitor, "record_observation", record_with_failure)
    monkeypatch.setattr(monitor, "asyncio", SimpleNamespace(gather=asyncio.gather, wait=asyncio.wait, to_thread=asyncio.to_thread, sleep=stop, Semaphore=asyncio.Semaphore, create_task=asyncio.create_task, CancelledError=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(monitor.run_continuous_watch())
    assert db.query(OpsWatchServiceState).filter_by(service_name="working").one().latest_observation == "healthy"
    if failure_stage == "query":
        assert db.query(OpsWatchServiceState).filter_by(service_name="broken").one().latest_observation == "unknown"


def test_stale_watch_state_is_not_displayed_as_healthy(db, monkeypatch):
    from src.api.routers import monitor as api
    old = datetime.now(timezone.utc) - timedelta(days=1)
    db.add(OpsWatchServiceState(service_name="stale", status="healthy", latest_observation="healthy", last_observed_at=old, latest_sample_at=old))
    db.commit()
    monkeypatch.setattr(api, "settings_watch_enabled", lambda: True)
    row = api.get_watch_services(current_admin=None, db=db)["services"][0]
    assert row["status"] == "unknown" and row["stale"] is True
    assert row["last_observed_at"].endswith("+00:00")


def test_stuck_source_does_not_block_rounds_or_accumulate_collectors(db, monkeypatch):
    from threading import Event, Timer, get_ident
    from mcp_servers import prometheus_client

    released = Event()
    calls = {"stuck": 0, "working": 0}
    main_thread, constructor_threads = get_ident(), []

    class Client:
        def __init__(self):
            constructor_threads.append(get_ident())

        def query_up(self, name):
            calls[name] += 1
            if name == "stuck":
                released.wait()
            return payload(datetime.now(timezone.utc), 1)

    @contextmanager
    def lock():
        yield True

    rounds = []
    async def stop_after_two_rounds(delay):
        rounds.append(delay)
        if len(rounds) == 2:
            raise asyncio.CancelledError

    async def bounded_wait(tasks, **kwargs):
        return await asyncio.wait(tasks, timeout=0.01)

    monkeypatch.setattr(monitor, "_single_process_lock", lock)
    monkeypatch.setattr(monitor, "SessionLocal", sessionmaker(bind=db.get_bind()))
    for key, value in {"OPS_WATCH_ENABLED": True, "OPS_WATCH_SERVICES": "stuck,working",
                       "OPS_WATCH_PROBE_CHECKS": "", "OPS_WATCH_AUTO_DIAGNOSE": False}.items():
        monkeypatch.setattr(monitor.settings, key, value)
    monkeypatch.setattr(prometheus_client, "use_prometheus_backend", lambda: True)
    monkeypatch.setattr(prometheus_client, "PrometheusClient", Client)
    monkeypatch.setattr(monitor, "asyncio", SimpleNamespace(
        gather=asyncio.gather, wait=bounded_wait, to_thread=asyncio.to_thread,
        sleep=stop_after_two_rounds, Semaphore=asyncio.Semaphore,
        create_task=asyncio.create_task, CancelledError=asyncio.CancelledError))
    # Release the real thread even when the old implementation blocks the first round.
    timer = Timer(0.5, released.set)
    timer.start()
    try:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(monitor.run_continuous_watch())
        db.expire_all()
        stuck = db.query(OpsWatchServiceState).filter_by(service_name="stuck").one()
        assert stuck.latest_observation == "unknown", "stalled collection was waited on without a bound"
        assert calls == {"stuck": 1, "working": 2}, "a still running collector must not be started again"
        assert len(constructor_threads) == 1 and constructor_threads[0] != main_thread
        assert db.query(OpsWatchServiceState).filter_by(service_name="working").one().latest_observation == "healthy"
    finally:
        released.set()
        timer.cancel()


def test_incident_latest_observation_updates_after_collection_recovers(db):
    from src.api.routers import monitor as api
    now = datetime.now(timezone.utc)
    for offset in range(3):
        at = now + timedelta(seconds=offset)
        opened = monitor.record_observation(db, "mall", payload(at, 0), at)
    uid = opened["incident_id"]
    at = now + timedelta(seconds=3)
    monitor.record_observation(db, "mall", {"samples": [], "error": "offline"}, at)
    assert api.get_watch_incident(uid, current_admin=None, db=db)["evidence"]["latest_observation"]["status"] == "unknown"
    at = now + timedelta(seconds=4)
    monitor.record_observation(db, "mall", payload(at, 0), at)
    result = api.get_watch_incident(uid, current_admin=None, db=db)
    assert result["status"] == "open"
    latest = result["evidence"]["latest_observation"]
    assert latest["status"] == "unhealthy"
    assert latest["observed_at"] == at.isoformat()
    assert not latest.get("error")


def test_watch_outage_reason_survives_service_and_incident_reads(db, monkeypatch):
    from src.api.routers import monitor as api
    now = datetime.now(timezone.utc)
    for lag in (3, 2, 1):
        at = now - timedelta(seconds=lag)
        monitor.record_observation(db, 'readable-error', payload(at, 0), at)
    outage = {'data_source': 'unavailable', 'samples': [], 'error': 'collection_timeout'}
    monitor.record_observation(db, 'readable-error', outage, now)
    monkeypatch.setattr(api, 'settings_watch_enabled', lambda: True)
    row = api.get_watch_services(current_admin=None, db=db)['services'][0]
    assert row['latest_observation'] == 'unknown'
    assert row['last_error'] == 'collection_timeout'
    incident = api.get_watch_incident(row['active_incident_id'], current_admin=None, db=db)
    assert incident['evidence']['latest_observation']['error'] == 'collection_timeout'
    monitor.record_observation(db, 'readable-error', payload(now + timedelta(seconds=1), 0), now + timedelta(seconds=1))
    assert api.get_watch_services(current_admin=None, db=db)['services'][0]['last_error'] is None


def test_watch_restart_only_interrupts_started_diagnoses(db, monkeypatch):
    now = datetime.now(timezone.utc)
    specs = [('open', 'pending'), ('resolved', 'pending'), ('open', 'running')]
    db.add_all(OpsWatchIncident(incident_uid=f'case-{i}', service_name='svc', status=status,
                                opened_at=now, diagnosis_status=diagnosis_status)
               for i, (status, diagnosis_status) in enumerate(specs))
    db.commit()
    monkeypatch.setattr(monitor, 'SessionLocal', sessionmaker(bind=db.get_bind()))
    monitor._reset_after_restart()
    db.expire_all()
    assert {r.incident_uid: r.diagnosis_status for r in db.query(OpsWatchIncident)} == {
        'case-0': 'pending', 'case-1': 'skipped', 'case-2': 'interrupted'}


@pytest.mark.parametrize("mixed_batch", [False, True])
def test_delayed_old_series_cannot_add_a_recovery_requirement(db, mixed_batch):
    from src.api.routers import monitor as api

    start = datetime.now(timezone.utc) - timedelta(seconds=10)

    def at(seconds):
        return start + timedelta(seconds=seconds)

    for i in range(3):
        current = payload(at(i), 0, "failing")
        current["samples"] += payload(at(i), 1, "healthy")["samples"]
        result = monitor.record_observation(db, "svc", current, at(i))
    uid = result["incident_id"]
    assert uid
    delayed = payload(at(1), 0, "healthy")
    if mixed_batch:
        delayed["samples"] += payload(at(3), 0, "failing")["samples"]
    monitor.record_observation(db, "svc", delayed, at(3))
    reread = api.get_watch_incident(uid, current_admin=None, db=db)
    assert "healthy" not in reread["evidence"].get("failed_series", {})
    assert reread["status"] == "open"
    for i in (4, 5):
        result = monitor.record_observation(db, "svc", payload(at(i), 1, "failing"), at(i))
    assert result["transition"] == "resolved"
    assert api.get_watch_incident(uid, current_admin=None, db=db)["status"] == "resolved"
