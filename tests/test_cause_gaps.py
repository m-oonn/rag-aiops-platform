"""链差一条时的缺口识别：只用于提示补证，不能用来确认原因。"""
import json

from src.agent.aiops.strategies import investigation as module
from src.probe.protocol import evidence
from src.settings import settings

SOURCE = 'D:/runtime/app.mode'
SOURCE_HASH = 'sha256:config-source'
REQUEST_ID = 'req-0001'


def state():
    return {"input": "service unavailable", "plan": [], "past_steps": [("查日志", "summary")],
            "raw_evidence": []}


def _config_evidence(*, edge_log=None):
    event = {'at': '2026-11-03T00:00:00Z', 'pid': 1234, 'status': 503,
        'event': 'request_completed', 'path': '/api/availability', 'request_id': REQUEST_ID,
        'error_type': 'ValueError', 'detail': 'invalid max_attempts configuration',
        'configuration': {'source': SOURCE, 'field': 'max_attempts', 'value': 'invalid',
            'expected': 'integer-convertible', 'source_sha256': SOURCE_HASH}}
    raw = [
        ('inventory', evidence(target_id=settings.PROBE_TARGET_ID, operation='inventory', payload={
            'configured_services': {'app': {'kind': 'process', 'process_names': ['app.exe'],
                'event_logs_available': False, 'configuration_available': True,
                'text_logs_available': True, 'text_logs': ['D:/runtime/app.log'],
                'process_identity_configured': True},
                'edge': {'kind': 'process', 'process_names': ['edge.exe'],
                    'event_logs_available': False, 'configuration_available': False,
                    'text_logs_available': True, 'text_logs': ['D:/runtime/edge.log'],
                    'process_identity_configured': True}},
            'configured_dependencies': []})),
        ('log', evidence(target_id=settings.PROBE_TARGET_ID, operation='text_logs', payload={
            'service': 'app', 'path': 'D:/runtime/app.log', 'lines': [json.dumps(event)]})),
        ('config', evidence(target_id=settings.PROBE_TARGET_ID, operation='configuration', payload={
            'service': 'app', 'path': SOURCE, 'source_sha256': SOURCE_HASH,
            'values': {'max_attempts': 'invalid'}, 'missing_keys': []})),
    ]
    if edge_log is not None:
        raw.append(('edge-log', evidence(target_id=settings.PROBE_TARGET_ID, operation='text_logs', payload={
            'service': 'edge', 'path': 'D:/runtime/edge.log',
            'lines': [json.dumps({'at': '2026-11-03T00:00:05Z', 'event': 'request_completed',
                'path': '/api/availability', 'status': edge_log, 'request_id': REQUEST_ID})]})))
    current = state()
    current.update(raw_evidence=[(step, json.dumps(payload)) for step, payload in raw],
        target_resolution={'status': 'resolved', 'target_id': settings.PROBE_TARGET_ID,
            'allowed_services': ['app', 'edge'], 'allowed_dependencies': [],
            'dependency_services': {}, 'services': {'app': {'probe_service': 'app'}}},
        investigation_tools=[{'name': 'probe_text_log'}])
    return current


def test_missing_entry_log_is_reported_as_the_one_thing_to_collect():
    current = _config_evidence()
    gaps = module.direct_cause_gaps(module.evidence_index(current), current)
    assert [gap['code'] for gap in gaps] == ['configuration_value_rejected']
    assert gap_text(gaps[0]) == '入口服务对同一 request_id 返回 503 的日志'


def gap_text(gap):
    return ''.join(gap['missing'])


def test_a_matching_entry_log_leaves_no_gap():
    current = _config_evidence(edge_log=503)
    assert module.direct_cause_gaps(module.evidence_index(current), current) == []


def test_gap_alone_never_confirms_the_cause():
    current = _config_evidence()
    assert not module._direct_cause_evidence(
        module.evidence_index(current), current)['configuration_value_rejected']


def test_complete_chain_has_no_gap_and_still_confirms():
    current = _config_evidence(edge_log=503)
    records = module.evidence_index(current)
    assert len(module._direct_cause_evidence(records, current)['configuration_value_rejected']) == 3
    assert module.direct_cause_gaps(records, current) == []


def test_review_opening_asks_for_the_missing_piece_not_for_confirmation():
    text = module._cause_review_opening({}, [{'code': 'configuration_value_rejected',
        'service': 'app', 'missing': ['入口服务对同一 request_id 返回 503 的日志']}])
    assert '差一项' in text and '入口服务' in text
    assert '不得直接确认原因' in text
    assert '差一项' not in module._cause_review_opening({'code': ['ev-1']}, [])


def test_engine_derives_the_missing_entry_log_read():
    current = _config_evidence()
    policy = module.cause_gap_followup(current, module.evidence_index(current))
    assert policy and policy['selection']['kind'] == 'cause_gap_entry_log_check'
    arguments = policy['check']['next_arguments']['probe_text_log']
    assert arguments['service'] == 'edge' and arguments['path'] == 'D:/runtime/edge.log'
    assert policy['check']['next_tools'] == ['probe_text_log']


def test_no_gap_check_once_the_chain_is_complete():
    current = _config_evidence(edge_log=503)
    policy = module.cause_gap_followup(current, module.evidence_index(current))
    assert policy is None or policy['selection']['kind'] != 'cause_gap_entry_log_check'


def test_engine_takes_over_the_round_when_the_model_has_no_check():
    current = _config_evidence()
    idle = module.InvestigationDecision(hypothesis='入口异常，暂不确定原因')
    result = module.decide_from_evidence(current, idle, module.evidence_index(current))
    assert result['plan'], result
    memory = result['investigation_memory']
    assert memory['policy_selected_check']['kind'] == 'cause_gap_entry_log_check'
    assert memory['next_arguments']['probe_text_log']['service'] == 'edge'
