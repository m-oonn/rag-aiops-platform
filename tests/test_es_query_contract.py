"""实际 ES 客户端到 MCP 的查询合同，HTTP 为本地假响应。"""
from copy import deepcopy
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from mcp_servers import change_client, change_server, cls_client, cls_server


@pytest.fixture
def es_tools(monkeypatch):
    response = Mock(status_code=200)
    response.json.return_value = {'status': 'green'}
    monkeypatch.setattr(cls_client.requests, 'get', Mock(return_value=response))
    logs, changes = cls_client.ClsClient(), change_client.ChangeClient()
    monkeypatch.setattr(cls_server, '_get_cls_client', lambda: logs)
    monkeypatch.setattr(change_server, '_get_change_client', lambda: changes)
    monkeypatch.setattr(cls_server, 'use_es_backend', lambda: True)
    monkeypatch.setattr(change_server, 'use_es_backend', lambda: True)
    monkeypatch.setattr(cls_server.settings, 'CLS_BACKEND', 'elasticsearch')
    monkeypatch.setattr(cls_server, '_cache_logs', Mock())
    search_response = Mock(status_code=200)
    post = Mock(return_value=search_response)
    monkeypatch.setattr(cls_client.requests, 'post', post)
    calls = {
        'logs': lambda: cls_server.search_log.fn('app-logs', 1795000000123, 1795000000789),
        'changes': lambda: change_server.search_changes.fn('app', 1795000000123, 1795000000789),
        'detail': lambda: change_server.get_change_detail.fn('change-1'),
    }
    return search_response, post, calls


@pytest.mark.parametrize('tool', ['logs', 'changes', 'detail'])
@pytest.mark.parametrize('broken', [
    {'timed_out': True}, {'_shards': {'total': 2, 'successful': 1, 'failed': 1}},
    {'hits': None}, {},
])
def test_incomplete_search_is_unavailable_instead_of_empty_success(es_tools, tool, broken):
    response, _, calls = es_tools
    body = {'hits': {'total': {'value': 0}, 'hits': []}, 'timed_out': False}
    body.update(deepcopy(broken))
    if not broken:
        body.pop('hits')
    response.json.return_value = body
    result = calls[tool]()
    assert result['data_source'] == 'unavailable'
    assert result.get('error') and '未发生' not in result.get('message', '')
    cls_server._cache_logs.assert_not_called()


@pytest.mark.parametrize('tool', ['logs', 'changes', 'detail'])
def test_complete_empty_search_still_distinguishes_no_match(es_tools, tool):
    response, _, calls = es_tools
    response.json.return_value = {'timed_out': False,
        '_shards': {'total': 2, 'successful': 2, 'failed': 0},
        'hits': {'total': {'value': 0, 'relation': 'eq'}, 'hits': []}}
    assert calls[tool]() ['data_source'] == 'elasticsearch'


@pytest.mark.parametrize('tool', ['logs', 'changes'])
def test_query_preserves_exact_millisecond_window(es_tools, tool):
    response, post, calls = es_tools
    response.json.return_value = {'hits': {'total': 0, 'hits': []}}
    calls[tool]()
    conditions = post.call_args.kwargs['json']['query']['bool']['must']
    window = next(item['range'] for item in conditions if 'range' in item)['@timestamp']
    for boundary, expected in [('gte', 1795000000123), ('lte', 1795000000789)]:
        actual = datetime.fromisoformat(window[boundary].replace('Z', '+00:00'))
        assert round(actual.astimezone(timezone.utc).timestamp() * 1000) == expected


@pytest.mark.parametrize('tool', ['logs', 'changes', 'detail'])
def test_nested_configured_fields_reach_mcp_output(es_tools, monkeypatch, tool):
    response, _, calls = es_tools
    if tool == 'logs':
        client = cls_server._get_cls_client()
        client.ts_field, client.level_field, client.msg_field = 'event.time', 'log.level', 'log.message'
        src = {'event': {'time': '2026-11-18T12:00:00Z'},
               'log': {'level': 'ERROR', 'message': 'upstream refused'}}
    else:
        client = change_server._get_change_client()
        for attr, field in [('ts_field', 'event.time'), ('id_field', 'event.id'),
                            ('service_field', 'event.service'), ('type_field', 'event.type'),
                            ('operator_field', 'event.operator'), ('version_field', 'event.version'),
                            ('desc_field', 'event.description'), ('status_field', 'event.status')]:
            setattr(client, attr, field)
        src = {'event': {'time': '2026-11-18T12:00:00Z', 'id': 'change-1', 'service': 'app',
               'type': 'config', 'operator': 'operator', 'version': 'v2',
               'description': 'changed timeout', 'status': 'succeeded'}}
    response.json.return_value = {'hits': {'total': 1, 'hits': [{'_id': 'doc-1', '_source': src}]}}
    result = calls[tool]()
    record = result['logs'][0] if tool == 'logs' else (
        result['changes'][0] if tool == 'changes' else result['change'])
    assert record['timestamp']
    if tool == 'logs':
        assert record['level'] == 'ERROR' and record['message'] == 'upstream refused'
    else:
        for key, value in src['event'].items():
            output = {'id': 'change_id', 'type': 'change_type', 'time': 'timestamp'}.get(key, key)
            if key != 'time':
                assert record[output] == value


def test_literal_dotted_fields_keep_precedence(es_tools):
    logs = cls_server._get_cls_client()
    logs.level_field = 'log.level'
    assert logs._to_log({'log.level': 'WARN', 'log': {'level': 'ERROR'}})['level'] == 'WARN'


@pytest.mark.parametrize('mismatch', ['service', 'detail'])
def test_change_identity_cannot_be_selected_by_partial_phrase(es_tools, mismatch):
    response, _, calls = es_tools
    sources = [{'_id': 'doc-1', '_source': {'change_id': 'change-10', 'service': 'app-worker'}}]
    response.json.return_value = {'hits': {'total': len(sources), 'hits': sources}}
    result = calls['changes' if mismatch == 'service' else 'detail']()
    assert result['data_source'] == 'unavailable'
    assert result.get('error')
    assert not result.get('found') and not result.get('changes')


def test_conflicting_duplicate_detail_returns_latest_with_note(es_tools):
    """同一 change_id 的多份记录内容不一致时取最新一条并显式提示，不整条判不可用。"""
    response, _, calls = es_tools
    sources = [
        {'_id': 'new', '_source': {'change_id': 'change-1', 'service': 'app',
                                   'description': 'changed timeout'}},
        {'_id': 'old', '_source': {'change_id': 'change-1', 'service': 'app',
                                   'description': 'changed replica count'}},
    ]
    response.json.return_value = {'hits': {'total': len(sources), 'hits': sources}}
    result = calls['detail']()
    assert result['data_source'] == 'elasticsearch' and result['found'] is True
    assert result['change']['description'] == 'changed timeout'
    assert 'conflict_note' in result


def test_identical_duplicate_change_documents_are_not_ambiguous(es_tools):
    """按天滚动索引重复写入同一条变更（重灌/回放）时，取最新一份而不是报错。"""
    response, _, calls = es_tools
    source = {'@timestamp': '2026-11-18T12:00:00Z', 'change_id': 'change-1',
              'service': 'app', 'change_type': 'config', 'description': 'changed timeout'}
    response.json.return_value = {'hits': {'total': 2, 'hits': [
        {'_id': 'new-doc', '_source': source},
        {'_id': 'old-doc', '_source': source},
    ]}}
    result = calls['detail']()
    assert result['data_source'] == 'elasticsearch' and result['found'] is True
    assert result['change']['change_id'] == 'change-1'


@pytest.mark.parametrize('pattern,index,expected', [
    ('app-logs-*-prod', 'app-logs-2026-dev', False),
    ('app-logs-*-prod', 'app-logs-2026-prod', True),
    ('app-logs-?-prod', 'app-logs-a-prod', True),
    ('app-logs-?-prod', 'app-logs-ab-prod', False),
])
def test_topic_discovery_honors_complete_configured_pattern(es_tools, monkeypatch, pattern, index, expected):
    import json
    client = cls_server._get_cls_client()
    monkeypatch.setattr(cls_client.settings, 'SERVICE_ALIASES', json.dumps({'app': {'logs': pattern}}))
    monkeypatch.setattr(client, '_list_indices', lambda: [index])
    result = cls_server.search_topic_by_service_name.fn('app', fuzzy=False)
    assert bool(result['topics']) == expected


@pytest.mark.parametrize('tool', ['logs', 'topics', 'changes', 'detail'])
def test_es_tools_retry_after_startup_outage(es_tools, monkeypatch, tool):
    _, _, calls = es_tools
    client = (cls_server._get_cls_client() if tool in {'logs', 'topics'}
              else change_server._get_change_client())
    client.available = False
    probes = iter([False, True])
    monkeypatch.setattr(client, '_probe', lambda: next(probes))
    if tool == 'topics':
        monkeypatch.setattr(client, '_list_indices', lambda: ['app-logs-2026'])
        call = lambda: cls_server.search_topic_by_service_name.fn('app', False)
    else:
        es_tools[0].json.return_value = {'hits': {'total': 0, 'hits': []}}
        call = calls[tool]
    assert call()['data_source'] == 'unavailable'
    assert call()['data_source'] == 'elasticsearch'


@pytest.mark.parametrize('tool', ['logs', 'changes', 'detail'])
@pytest.mark.parametrize('raw', ['2026-11-18T20:00:00.789+08:00', 1795003200789])
def test_returned_event_time_preserves_instant_and_precision(es_tools, tool, raw):
    response, _, calls = es_tools
    source = {'@timestamp': raw, 'change_id': 'change-1', 'service': 'app', 'message': 'failure'}
    response.json.return_value = {'hits': {'total': 1, 'hits': [{'_source': source}]}}
    result = calls[tool]()
    row = result['logs'][0] if tool == 'logs' else (
        result['changes'][0] if tool == 'changes' else result['change'])
    stamp = datetime.fromisoformat(row['timestamp'].replace('Z', '+00:00'))
    expected = (datetime.fromisoformat(raw) if isinstance(raw, str)
                else datetime.fromtimestamp(raw / 1000, timezone.utc))
    assert stamp.tzinfo is not None and stamp == expected


@pytest.mark.parametrize('tool', ['logs', 'changes', 'detail'])
@pytest.mark.parametrize('raw', [float('nan'), float('inf'), 10 ** 100,
                                '2026-11-18 12:00:00', 'not-a-time'])
def test_bad_event_time_keeps_content_with_explicit_unknown(es_tools, tool, raw):
    response, _, calls = es_tools
    source = {'@timestamp': raw, 'change_id': 'change-1', 'service': 'app', 'message': 'failure'}
    response.json.return_value = {'hits': {'total': 1, 'hits': [{'_source': source}]}}
    result = calls[tool]()
    row = result['logs'][0] if tool == 'logs' else (
        result['changes'][0] if tool == 'changes' else result['change'])
    assert result['data_source'] == 'elasticsearch'
    assert row['timestamp'] == '' and row['timestamp_note']
    assert row['timestamp_raw'] == str(raw)


def test_empty_changes_are_no_match_not_proof_of_no_change(es_tools):
    response, _, calls = es_tools
    response.json.return_value = {'hits': {'total': 0, 'hits': []}}
    message = calls['changes']()['message']
    assert '未发生' not in message and '不能' in message


@pytest.mark.parametrize('tool', ['logs', 'changes', 'detail'])
@pytest.mark.parametrize('total', [None, True, -1, '0', {}, {'value': -1},
                                  {'value': 0, 'relation': 'unknown'}])
def test_invalid_total_does_not_become_complete_empty_result(es_tools, tool, total):
    response, _, calls = es_tools
    response.json.return_value = {'hits': {'total': total, 'hits': []}}
    assert calls[tool]()['data_source'] == 'unavailable'


@pytest.mark.parametrize('tool', ['logs', 'changes'])
def test_lower_bound_total_and_result_limit_are_explicit(es_tools, tool):
    response, _, calls = es_tools
    source = {'change_id': 'change-1', 'service': 'app', 'message': 'upstream failure'}
    response.json.return_value = {'hits': {'total': {'value': 10000, 'relation': 'gte'},
                                        'hits': [{'_source': source}]}}
    result = calls[tool]()
    assert result['data_source'] == 'elasticsearch'
    assert result['total_relation'] == 'gte'
    assert result['returned_count'] == 1 and result['truncated'] is True
    assert result['coverage_note']
