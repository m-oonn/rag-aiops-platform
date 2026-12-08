"""依赖响应超过应用超时阈值的判定：测量在代码里做，模型只能引用结论。"""
import json
from datetime import datetime, timedelta, timezone

import pytest

from src.agent.aiops.strategies import investigation as module
from src.probe.protocol import evidence
from src.settings import settings

PAGE = 'D:/runtime/app.log'
SOURCE = 'D:/runtime/app.mode'
SOURCE_HASH = 'sha256:config-source'
DOWNSTREAM_PORT = 10040


def state(payload=None):
    return {"input": "service unavailable", "plan": [], "past_steps": [("查日志", "summary")],
            "raw_evidence": [("查日志", json.dumps(payload or {
                "data_source": "diagnostic_target", "content": "connection refused",
            }))]}


def decision(**kwargs):
    return module.InvestigationDecision(hypothesis="downstream slow", **kwargs)


def _latency_evidence(*, observed_ms=1218.8, probe_port=DOWNSTREAM_PORT, budget=0.5,
                      error_type='TimeoutError', probe_service='downstream', age_seconds=0):
    """一次超时请求 + 它所调用端点的探测结果。"""
    log_event = {
        'at': (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).isoformat(),
        'pid': 17916, 'instance_id': 'instance-1',
        'event': 'request_completed', 'path': '/health', 'request_id': 'req-timeout-1',
        'status': 503, 'detail': 'upstream connection failed', 'duration_ms': budget * 1000 + 9,
        'error_type': error_type,
        'configuration': {'source': SOURCE, 'source_sha256': SOURCE_HASH, 'loading': 'startup'},
        'upstream': {'host': '127.0.0.1', 'port': DOWNSTREAM_PORT},
        'upstream_request': {'timeout_seconds': budget, 'phase': 'receive_headers',
                             'connection_established': True},
    }
    raw = [
        ('inventory', evidence(target_id=settings.PROBE_TARGET_ID, operation='inventory', payload={
            'configured_services': {'app': {'kind': 'process', 'process_names': ['app.exe'],
                'configuration_available': True, 'text_logs_available': True}},
            'configured_dependencies': [probe_service]})),
        ('app-log', evidence(target_id=settings.PROBE_TARGET_ID, operation='text_logs', payload={
            'service': 'app', 'path': PAGE, 'lines': [json.dumps(log_event)]})),
        ('probe', evidence(target_id=settings.PROBE_TARGET_ID, operation='dependency_probe', payload={
            'dependency': probe_service, 'host': '127.0.0.1', 'port': probe_port,
            'tcp': 'ok', 'http': {'status': 200, 'body_prefix': 'healthy', 'truncated': False},
            'elapsed_ms': observed_ms})),
    ]
    current = state()
    current.update(raw_evidence=[(step, json.dumps(payload)) for step, payload in raw],
        target_resolution={'status': 'resolved', 'target_id': settings.PROBE_TARGET_ID,
            'allowed_services': ['app'], 'allowed_dependencies': [probe_service],
            'dependency_services': {probe_service: probe_service},
            'services': {'app': {'probe_service': 'app'}}},
        investigation_tools=[{'name': 'probe_dependency_probe'},
                             {'name': 'probe_text_log'}])
    return current


def _findings(current):
    return [row for row in module._localized_findings(
        module.evidence_index(current), current)
        if row['code'] == 'dependency_latency_exceeds_upstream_timeout']


def test_measured_time_above_the_recorded_budget_is_reported_as_a_finding():
    findings = _findings(_latency_evidence())
    assert len(findings) == 1
    finding = findings[0]
    assert finding['latency_timeout']['budget_ms'] == pytest.approx(500.0)
    assert finding['latency_timeout']['observed_ms'] == pytest.approx(1218.8)
    assert '1219ms' in finding['summary'] or '1218ms' in finding['summary']
    assert '500ms' in finding['summary']
    assert finding['causal'] is False


@pytest.mark.parametrize('observed_ms', [500.0, 120.0])
def test_time_at_or_below_the_budget_is_not_a_finding(observed_ms):
    assert _findings(_latency_evidence(observed_ms=observed_ms)) == []


def test_probe_of_another_port_does_not_confirm_the_same_upstream():
    assert _findings(_latency_evidence(probe_port=DOWNSTREAM_PORT + 1)) == []


def test_non_timeout_errors_are_not_turned_into_a_latency_cause():
    assert _findings(_latency_evidence(error_type='ConnectionRefusedError')) == []


def test_a_failure_from_before_this_run_is_not_treated_as_current():
    """日志文件里可能留着更早轮次的行；它不属于本次观测窗口。"""
    assert _findings(_latency_evidence(age_seconds=7200)) == []


def test_the_chain_is_the_failed_request_and_the_matching_probe():
    current = _latency_evidence()
    records = module.evidence_index(current)
    chain = module._direct_cause_evidence(records, current)['dependency_latency_exceeds_upstream_timeout']
    assert len(chain) == 2
    finding = _findings(current)[0]
    assert chain == {finding['evidence_id'], finding['related_evidence'][0]['evidence_id']}
    assert not module._direct_cause_evidence(records, current)['configuration_value_rejected']


def test_claim_needs_both_measurements_cited():
    current = _latency_evidence()
    records = module.evidence_index(current)
    finding = _findings(current)[0]
    log_id = finding['evidence_id']
    probe_id = finding['related_evidence'][0]['evidence_id']

    def answer(ids):
        return decision(next_check='', next_tools=[], next_arguments=None,
            discriminating_question='', expected_observation='', outcome='root_cause',
            conclusion_level='confirmed_cause',
            root_cause_code='dependency_latency_exceeds_upstream_timeout',
            root_cause='下游 10040 实测 1218.8ms，超过应用记录的 0.5s 超时阈值，本次请求超时失败。',
            scope='本次 /health 请求及同一端点探测',
            supporting_evidence=[module.Citation(evidence_id=i, quote=records[i]['payload'])
                                 for i in ids],
            alternatives=[module.Alternative(explanation='下游为何变慢', status='unavailable',
                critical=False, limitation='未取得下游内部指标。',
                noncritical_reason='不影响本次请求超时的直接运行链。')])

    only_log = module.decide_from_evidence(current, answer([log_id]), records)
    assert only_log['diagnosis']['kind'] != 'confirmed_cause'

    both = module.decide_from_evidence(current, answer([log_id, probe_id]), records)
    assert both['diagnosis']['kind'] == 'confirmed_cause'
    assert both['diagnosis']['root_cause_code'] == 'dependency_latency_exceeds_upstream_timeout'


def test_contradicting_probe_removes_the_cause_from_the_report():
    """同一端点若后来探到更快，不能再用旧的“慢”结论收尾。"""
    from src.probe.protocol import evidence as ev
    current = _latency_evidence()
    step, raw = current['raw_evidence'][2]
    observed = json.loads(raw)
    observed['payload']['elapsed_ms'] = 80.0
    current['raw_evidence'][2] = (step, json.dumps(ev(target_id=settings.PROBE_TARGET_ID,
        operation='dependency_probe', payload=observed['payload'])))
    records = module.evidence_index(current)
    assert not module._direct_cause_evidence(
        records, current)['dependency_latency_exceeds_upstream_timeout']
