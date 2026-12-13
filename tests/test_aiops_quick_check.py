import asyncio
import importlib
import json
from unittest.mock import AsyncMock, Mock

import pytest

from src.agent.aiops import AIOpsService, run_store
from src.agent.aiops.quick_check import quick_request, site_outcome
from src.probe.protocol import evidence
from src.settings import settings

executor = importlib.import_module('src.agent.aiops.executor')
URL = 'https://example.com/'
QUERY = f'检查 {URL} 是否可达'


@pytest.mark.parametrize('query', ['本机网络有故障，分析原因', '检查本机网络是否正常并查日志',
                                  '检查 https://example.com 的 503 根因', '检查 https://example.com 是否正常以及API', f'{URL} 能打开吗？分析后台日志'])
def test_deep_requests_keep_existing_route(query):
    assert quick_request(query) is None


@pytest.mark.parametrize('query', [f'{URL} 能打开吗？', f'请问 {URL} 能访问吗？', f'帮我看看 {URL} 可以打开吗？'])
def test_natural_site_questions_use_the_same_bounded_check(query):
    assert quick_request(query) == {'kind': 'site', 'target': URL}


def test_site_target_is_never_silently_rewritten():
    assert quick_request('检查 https://example.com/A%20B 是否正常')['target'] == 'https://example.com/A%20B'
    for url in ('https://example.com/?a=b', 'https://example.com/?', 'https://example.com/#fragment', 'https://example.com/正常', 'https://example.com是否正常'):
        assert quick_request('检查 ' + url)['unsupported']


@pytest.mark.parametrize(('payload', 'status'), [
    ({'http_status': 200}, 'passed'),
    ({'http_status': 200, 'body_truncated': True}, 'partial'),
    ({'http_status': 200, 'body_error': 'decode failed'}, 'partial'),
    ({'http_status': 200, 'final_url': 'https://different.example/login'}, 'partial'),
    ({'http_status': 200, 'final_url': 'https://example.com/login'}, 'passed'),
    ({'http_status': 401}, 'partial'), ({'http_status': 404}, 'partial'),
    ({'http_status': 503}, 'abnormal'), ({'failure_layer': 'dns'}, 'abnormal'),
    ({'failure_layer': 'tls'}, 'abnormal'), ({'failure_layer': 'unknown'}, 'partial'),
])
def test_site_claim_is_limited_to_observed_entry(payload, status):
    assert site_outcome({'url': URL, 'final_url': URL, 'reachable': True, **payload})[0] == status


@pytest.fixture
def configured(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'PROBE_ENABLED', False)
    monkeypatch.setattr(settings, 'PROBE_EVIDENCE_DIR', str(tmp_path / 'evidence'))
    monkeypatch.setattr(settings, 'AIOPS_CHECKPOINT_DB_PATH', str(tmp_path / 'checkpoints.sqlite'))
    monkeypatch.setattr(settings, 'ENABLE_HITL', False)
    monkeypatch.setattr(settings, 'TERMCP_ENABLED', False)


@pytest.fixture
def http_entry():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response({'/auth': 401, '/missing': 404, '/redirect': 308,
                                '/changing': 503 if requests.count('/changing') == 1 else 200}.get(self.path, 200))
            if self.path == '/redirect':
                self.send_header('Location', '/entry')
            self.end_headers()
            self.wfile.write(b'\xff' if self.path == '/bad-body' else b'<title>Quick check smoke test</title>')

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/entry', requests
        finally:
            server.shutdown()
            thread.join()


def fake_tool(name, result):
    tool = Mock(ainvoke=AsyncMock(return_value=result))
    tool.name = name
    return tool


@pytest.mark.asyncio
async def test_site_check_streams_and_recovers_same_evidence(configured, monkeypatch, http_entry):
    from mcp_servers.monitor_server import check_website

    url, requests = http_entry
    tool = fake_tool('check_website', None)
    async def observe(args):
        return await asyncio.to_thread(check_website.fn, **args)
    tool.ainvoke.side_effect = observe
    other = fake_tool('check_ports', {})
    monkeypatch.setattr(executor, '_get_tools_for_state', AsyncMock(return_value=([tool, other], None)))
    unexpected = Mock(side_effect=AssertionError('quick check must not invoke a model'))
    for module in ('planner', 'executor', 'strategies.default'):
        monkeypatch.setattr(importlib.import_module('src.agent.aiops.' + module), 'create_agent_llm', unexpected)
    svc = AIOpsService()
    try:
        events = [event async for event in svc.execute(f'检查 {url} 是否可达', persist_run=True)]
    finally:
        await svc.close()
    complete = events[-1]
    assert complete['type'] == 'complete', events
    diagnosis = complete['diagnosis']
    assert diagnosis['quick_checks'][0]['status'] == 'passed'
    thread_id = complete['thread_id']
    ref = diagnosis['evidence'][0]
    observed = next(e for e in events if e['type'] == 'evidence')
    raw = run_store.get_evidence(thread_id, ref['evidence_id'], include_raw=True)
    assert observed['raw_hash'] == raw['raw_hash']
    assert raw['source'] == 'site_probe' and raw['raw_status'] == 'available'
    assert ref['quote'] in json.dumps(raw['raw'], ensure_ascii=False)
    restarted = AIOpsService()
    try:
        assert (await restarted.run_details(thread_id))['diagnosis'] == diagnosis
    finally:
        await restarted.close()
    tool.ainvoke.assert_awaited_once_with({'url': url, 'timeout_s': 5, 'deep': False})
    assert requests == ['/entry']
    other.ainvoke.assert_not_awaited()
    unexpected.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(('path', 'expected', 'statuses', 'paths', 'withdrawn'), [
    ('/auth', 401, ['passed'], ['/auth'], False),
    ('/missing', 404, ['passed'], ['/missing'], False),
    ('/missing', 200, ['abnormal', 'abnormal'], ['/missing', '/missing'], False),
    ('/changing', 200, ['abnormal', 'passed'], ['/changing', '/changing'], True),
    ('/redirect', None, ['passed'], ['/redirect', '/entry'], False),
    ('/redirect', 200, ['partial'], ['/redirect', '/entry'], False),
    ('/bad-body', 200, ['partial'], ['/bad-body'], False),
])
async def test_website_rechecks_only_a_comparable_contract_mismatch(
        configured, monkeypatch, http_entry, path, expected, statuses, paths, withdrawn):
    from mcp_servers.monitor_server import check_website

    base, requests = http_entry
    target = base.removesuffix('/entry') + path
    query = f'检查 {target}' + (f' 预期 HTTP {expected}' if expected else ' 是否可达')
    request = quick_request(query)
    assert request['target'] == target
    tool = fake_tool('check_website', None)

    async def observe(args):
        return await asyncio.to_thread(check_website.fn, **args)

    tool.ainvoke.side_effect = observe
    other = fake_tool('check_ports', {})
    monkeypatch.setattr(executor, '_get_tools_for_state', AsyncMock(return_value=([tool, other], None)))
    run_store.create_run('site-contract', None, query)
    update = await executor.executor({'plan': ['快速检查'], 'quick_check': request, 'thread_id': 'site-contract'})
    diagnosis = update['diagnosis']
    assert [row['status'] for row in diagnosis['quick_checks']] == statuses
    assert ('撤回' in diagnosis['conclusion']) is withdrawn
    assert requests == paths
    assert tool.ainvoke.await_count == len(statuses) == len(diagnosis['evidence'])
    if expected is not None:
        assert diagnosis['kind'] != 'healthy_within_scope'
    other.ainvoke.assert_not_awaited()
    for ref in diagnosis['evidence']:
        raw = run_store.get_evidence('site-contract', ref['evidence_id'], include_raw=True)
        assert ref['quote'] in json.dumps(raw['raw'], ensure_ascii=False)


@pytest.mark.asyncio
async def test_missing_page_report_explains_what_to_do_without_declaring_network_fault(configured, monkeypatch, http_entry):
    from mcp_servers.monitor_server import check_website

    entry, requests = http_entry
    url = entry.removesuffix('/entry') + '/missing'
    tool = fake_tool('check_website', None)
    async def observe(args):
        return await asyncio.to_thread(check_website.fn, **args)

    tool.ainvoke.side_effect = observe
    monkeypatch.setattr(executor, '_get_tools_for_state', AsyncMock(return_value=([tool], None)))
    query = f'{url} 能打开吗？'
    monkeypatch.setattr(executor, 'create_agent_llm', Mock(side_effect=AssertionError('model not allowed')))
    assert quick_request(query) is not None
    run_store.create_run('site-missing-page', None, query)
    report = (await executor.executor({'plan': ['快速检查'], 'quick_check': quick_request(query),
                                       'thread_id': 'site-missing-page'}))['diagnosis']
    assert report['conclusion'] == '这个网页找不到（HTTP 404）'
    assert '核对网址' in report['quick_advice']
    assert any('不能据此判断整站或本机网络故障' in item for item in report['limitations'])
    assert any('未检查浏览器页面、控制台或网站后台日志' in item for item in report['limitations'])
    assert len(report['evidence']) == 1 and requests == ['/missing']


@pytest.mark.asyncio
async def test_dns_failure_from_transport_to_saved_quick_report(configured, monkeypatch):
    import socket
    from urllib.error import URLError

    from mcp_servers import site_probe
    from mcp_servers.monitor_server import check_website

    opener = Mock()
    opener.open.side_effect = URLError(socket.gaierror(socket.EAI_NONAME, 'name not found'))
    monkeypatch.setattr(site_probe, '_build_opener', lambda: opener)
    tool = fake_tool('check_website', None)

    async def observe(args):
        return await asyncio.to_thread(check_website.fn, **args)

    tool.ainvoke.side_effect = observe
    other = fake_tool('check_ports', {})
    monkeypatch.setattr(executor, '_get_tools_for_state', AsyncMock(return_value=([tool, other], None)))
    unexpected = Mock(side_effect=AssertionError('quick check must not invoke a model'))
    for module in ('planner', 'executor', 'strategies.default'):
        monkeypatch.setattr(importlib.import_module('src.agent.aiops.' + module), 'create_agent_llm', unexpected)
    svc = AIOpsService()
    try:
        events = [event async for event in svc.execute(QUERY, persist_run=True)]
    finally:
        await svc.close()
    complete = events[-1]
    assert complete['type'] == 'complete', events
    diagnosis = complete['diagnosis']
    assert diagnosis['quick_checks'][0]['status'] == 'abnormal'
    assert 'DNS' in diagnosis['quick_checks'][0]['result']
    ref, = diagnosis['evidence']
    raw = run_store.get_evidence(complete['thread_id'], ref['evidence_id'], include_raw=True)
    assert raw['source'] == 'site_probe'
    assert ref['quote'] in json.dumps(raw['raw'], ensure_ascii=False)
    assert [call['tool'] for call in run_store.list_tool_calls(complete['thread_id'])] == ['check_website']
    opener.open.assert_called_once()
    other.ainvoke.assert_not_awaited()
    unexpected.assert_not_called()


@pytest.mark.asyncio
async def test_quick_deadline_includes_graph_setup(configured, monkeypatch):
    graph_module = importlib.import_module('src.agent.aiops.graph')
    monkeypatch.setattr(graph_module, 'QUICK_TIMEOUT', 0.02)
    loader = AsyncMock(side_effect=AssertionError('expired check must not load MCP tools'))
    monkeypatch.setattr(executor, '_get_tools_for_state', loader)
    svc = AIOpsService()
    original = svc._persistent_graph

    async def delayed_setup(strategy):
        await asyncio.sleep(0.04)
        return await original(strategy)

    monkeypatch.setattr(svc, '_persistent_graph', delayed_setup)
    try:
        events = [event async for event in svc.execute(QUERY, persist_run=True)]
    finally:
        await svc.close()
    complete = events[-1]
    assert complete['type'] == 'complete', events
    assert '已达快速检查时限' in complete['diagnosis']['stop_reason']
    assert complete['diagnosis']['quick_checks'][0]['status'] == 'partial'
    assert not complete['diagnosis']['evidence']
    assert not run_store.list_tool_calls(complete['thread_id'])
    loader.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['missing', 'mismatch', 'loader_error', 'timeout', 'probe_isolation', 'no_audit'])
async def test_quick_check_reports_gaps_without_claiming_success(case, configured, monkeypatch):
    tool = fake_tool('check_website', {'url': 'https://other.example/', 'http_status': 200, 'reachable': True})
    loader = AsyncMock(return_value=([] if case == 'missing' else [tool], None))
    if case == 'loader_error':
        loader.side_effect = OSError('private details')
    if case == 'probe_isolation':
        monkeypatch.setattr(settings, 'PROBE_ENABLED', True)
    if case == 'timeout':
        async def blocked(_):
            await asyncio.sleep(30)
        tool.ainvoke.side_effect = blocked
        monkeypatch.setattr(executor, 'QUICK_TIMEOUT', 0.05)
    monkeypatch.setattr(executor, '_get_tools_for_state', loader)
    state = {'plan': ['快速检查'], 'quick_check': quick_request(QUERY)}
    if case != 'no_audit':
        run_store.create_run('quick-test', None, QUERY)
        state['thread_id'] = 'quick-test'
    update = await asyncio.wait_for(executor.executor(state), 2)
    assert update['diagnosis']['quick_checks'][0]['status'] == 'partial', update
    assert not update['evidence_events']
    assert 'private details' not in update['response']
    if case in ('mismatch', 'timeout'):
        tool.ainvoke.assert_awaited_once()
    else:
        tool.ainvoke.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('matches', [True, False])
async def test_network_configuration_is_not_connectivity(configured, monkeypatch, matches):
    monkeypatch.setattr(settings, 'PROBE_ENABLED', True)
    item = evidence(target_id=settings.PROBE_TARGET_ID if matches else 'wrong-host', operation='network',
                    payload={'hostname': 'collector-pc', 'interfaces': [{'adapter': 'WLAN', 'addresses': ['192.0.2.4'],
                              'gateways': ['192.0.2.1'], 'dns_servers': []}], 'proxy_enabled': None})
    tool = fake_tool('probe_network_snapshot', item)
    monkeypatch.setattr(executor, '_get_tools_for_state', AsyncMock(return_value=([tool], None)))
    query = '检查本机网络是否正常'
    run_store.create_run('quick-host', None, query)
    update = await executor.executor({'plan': ['快速检查'], 'quick_check': quick_request(query), 'thread_id': 'quick-host'})
    assert update['diagnosis']['kind'] == 'unlocated'
    assert bool(update['evidence_events']) == matches
    assert update['diagnosis']['quick_checks'][0]['status'] == ('observed' if matches else 'partial')
    assert '配置快照不等于可达性验证' in update['response']
    tool.ainvoke.assert_awaited_once_with({})

@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['ok', 'timeout', 'wrong_host', 'wrong_dependency'])
async def test_host_baseline_keeps_snapshot_and_checks_only_registered_dependency(case, configured, monkeypatch):
    monkeypatch.setattr(settings, 'PROBE_ENABLED', True)
    monkeypatch.setattr(settings, 'PROBE_NETWORK_BASELINE_DEPENDENCY', 'https-baseline')
    target = settings.PROBE_TARGET_ID
    snapshot = fake_tool('probe_network_snapshot', evidence(
        target_id='wrong-host' if case == 'wrong_host' else target,
        operation='network', payload={'hostname': 'collector-pc', 'interfaces': []}))
    endpoint = fake_tool('probe_dependency_probe', evidence(target_id=target, operation='dependency_probe', payload={
        'dependency': 'wrong-dependency' if case == 'wrong_dependency' else 'https-baseline',
        'host': 'fixture.example', 'port': 443, 'dns': ['192.0.2.1'], 'tcp': 'ok',
        'http': {'status': 200, 'url': 'https://fixture.example:443/health'},
    }))
    if case == 'timeout':
        async def blocked(_):
            await asyncio.sleep(60)
        endpoint.ainvoke.side_effect = blocked
        monkeypatch.setattr(executor, 'QUICK_TIMEOUT', 0.2)
    other = fake_tool('probe_port_snapshot', {})
    monkeypatch.setattr(executor, '_get_tools_for_state', AsyncMock(return_value=([snapshot, endpoint, other], None)))
    query = '检查下本机网络是否正常'
    run_store.create_run('quick-host-baseline', None, query)
    update = await asyncio.wait_for(executor.executor({'plan': ['快速检查'], 'quick_check': quick_request(query),
                                                      'thread_id': 'quick-host-baseline'}), 3)
    assert len(update['evidence_events']) == {'wrong_host': 0, 'timeout': 1, 'wrong_dependency': 1, 'ok': 2}[case]
    snapshot.ainvoke.assert_awaited_once_with({})
    other.ainvoke.assert_not_awaited()
    if case == 'wrong_host':
        endpoint.ainvoke.assert_not_awaited()
    else:
        endpoint.ainvoke.assert_awaited_once_with({'dependency': 'https-baseline'})
    last = update['diagnosis']['quick_checks'][-1]
    if case == 'ok':
        assert last['status'] == 'passed' and last['result'] == 'HTTP 200'
        assert '登记目标的 HTTPS 入口可访问' in update['response']
    elif case == 'timeout':
        assert last['status'] == 'partial' and '已达检查时限' in last['result']
        assert 'collector-pc' in update['response']
        assert '已达快速检查时限' in update['response']
        calls = run_store.list_tool_calls('quick-host-baseline')
        assert len(calls) == 2 and any(call['status'] == 'cancelled' for call in calls)
    else:
        assert last['status'] == 'partial' and '校验' in last['result']
