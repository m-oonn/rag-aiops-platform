import json
from unittest.mock import Mock

import pytest

from src.agent.aiops.strategies import investigation as inv
from src.probe.protocol import evidence


def observations(case):
    urls = {'edge': 'http://127.0.0.1:10100/orders', 'app': 'http://127.0.0.1:10101/orders'}
    state = {'input': '检查 edge 的 /orders 业务链路是否正常', 'target_resolution': {
        'status': 'resolved', 'target_id': 'test', 'service': 'edge',
        'allowed_services': ['edge', 'app'], 'allowed_dependencies': ['edge', 'app'],
        'services': {'edge': {'entries': {urls['edge']: 'edge'}}},
    }}
    records = {}
    for name, url in urls.items():
        if case == 'missing' and name == 'app':
            continue
        http = {'url': url, 'status': 200}
        if case == 'failed' and name == 'edge':
            http['status'] = 503
        if case == 'different_path' and name == 'edge':
            http['url'] += '/health'
        payload = {'dependency': name, 'tcp': 'ok', 'http': http}
        if case == 'tcp_only' and name == 'app':
            del payload['http']
        raw = evidence(target_id='test', operation='dependency_probe', payload=payload)
        records[name] = {'payload': json.dumps(raw), 'readable': case != 'unreadable'}
    if case == 'root_cause_question':
        state['input'] += '；如果正常也请追查过去的超时原因'
    if case == 'failed_log':
        raw = evidence(target_id='test', operation='text_logs', payload={'service': 'edge',
            'lines': [json.dumps({'path': '/orders', 'status': 503, 'request_id': 'r1'})]})
        records['log'] = {'payload': json.dumps(raw), 'readable': True}
    return state, records


@pytest.mark.asyncio
async def test_explicit_status_question_closes_before_model_and_leaves_clickable_evidence(monkeypatch):
    state, records = observations('normal')
    monkeypatch.setattr(inv, 'evidence_index', lambda _: records)
    model = Mock(side_effect=AssertionError('status response must not call a model'))
    monkeypatch.setattr(inv, 'create_agent_llm', model)
    result = await inv.InvestigationStrategy().decide(state)
    model.assert_not_called()
    assert result['plan'] == []
    diagnosis = result['diagnosis']
    assert diagnosis['kind'] == 'unlocated'  # HTTP success is not business health or root cause.
    assert [row['result'] for row in diagnosis['quick_checks']] == ['HTTP 200', 'HTTP 200']
    assert [ref['evidence_id'] for ref in diagnosis['evidence']] == ['edge', 'app']
    assert all(ref['quote'] in records[ref['evidence_id']]['payload'] for ref in diagnosis['evidence'])
    assert '未核验业务响应内容' in result['response']
    assert result['investigation_memory']['status_closeout']['policy'] == 'scoped_business_status'


@pytest.mark.parametrize('case', ['failed', 'tcp_only', 'missing', 'different_path', 'unreadable',
                                  'root_cause_question', 'failed_log'])
def test_insufficient_or_contradictory_evidence_does_not_close_investigation(case):
    state, records = observations(case)
    assert inv.scoped_business_status(state, records) is None
