"""Metric collection resumes after an unavailable startup, without real HTTP."""
from datetime import datetime, timezone
from types import SimpleNamespace
import json
import re

import pytest


@pytest.mark.parametrize('metric,value', [('cpu', 80.04), ('memory', 70.04)])
def test_alert_uses_measured_value_before_presentation_rounding(monkeypatch, metric, value):
    from mcp_servers import prometheus_client as module
    monkeypatch.setattr(module.PrometheusClient, '_probe', lambda self: True)
    monkeypatch.setattr(module.requests, 'get', lambda *a, **k: SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: {'status': 'success', 'data': {'result': [
            {'metric': {'instance': 'app-1'}, 'values': [[1795000000, str(value)]]}]}}))
    result = getattr(module.PrometheusClient(), 'query_' + metric)(
        'app', datetime(2026, 11, 18, 12), datetime(2026, 11, 18, 13), 1)
    assert result['data_points'][0]['value'] == value
    assert result['alert_info']['triggered'] is True


@pytest.mark.parametrize('metric', ['cpu', 'memory'])
def test_unhealthy_instance_is_not_averaged_away(monkeypatch, metric):
    from mcp_servers import prometheus_client as module
    from src.settings import Settings
    monkeypatch.setattr(module.settings, 'PROMETHEUS_CPU_PROMQL',
                        Settings.model_fields['PROMETHEUS_CPU_PROMQL'].default)
    monkeypatch.setattr(module.PrometheusClient, '_probe', lambda self: True)
    queries = []
    def get(*args, **kwargs):
        queries.append(kwargs['params']['query'])
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
            'status': 'success', 'data': {'result': [
                {'metric': {'instance': 'app-1'}, 'values': [[1795000000.125, '95']]},
                {'metric': {'instance': 'app-2'}, 'values': [[1795000000.125, '10']]},
            ]}})
    monkeypatch.setattr(module.requests, 'get', get)
    result = getattr(module.PrometheusClient(), 'query_' + metric)(
        'app', datetime(2026, 11, 18, 12), datetime(2026, 11, 18, 13), 1)
    assert result['alert_info']['triggered'] is True
    assert result['statistics']['max'] == 95
    assert {point['labels']['instance'] for point in result['data_points']} == {'app-1', 'app-2'}
    assert result['aggregation'] == 'per_series'
    stamp = datetime.fromisoformat(result['data_points'][0]['timestamp'].replace('Z', '+00:00'))
    assert stamp == datetime.fromtimestamp(1795000000.125, timezone.utc)
    if metric == 'cpu':
        assert re.search(r'avg\s+by\s*\(instance\)', queries[0])


@pytest.mark.parametrize('metric', ['cpu', 'memory'])
def test_metric_tools_recover_after_initial_prometheus_outage(monkeypatch, metric):
    from mcp_servers import monitor_server as server
    from mcp_servers import prometheus_client as module
    monkeypatch.setattr(module.settings, 'MONITOR_BACKEND', 'prometheus')
    monkeypatch.setattr(module.settings, 'PROMETHEUS_URL', 'http://prometheus.test')
    probes = iter([False, False, True])
    monkeypatch.setattr(module.PrometheusClient, '_probe', lambda self: next(probes))
    client = module.PrometheusClient()
    monkeypatch.setattr(server, '_get_prom_client', lambda: client)
    calls = []
    def query(url, **kwargs):
        calls.append(url)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
            'status':'success', 'data':{'result':[{'values':[[1795000000, '10']]}]}})
    monkeypatch.setattr(module.requests, 'get', query)
    args = ('app', metric, datetime(2026, 11, 18, 12), datetime(2026, 11, 18, 13),
            1, metric + '_usage_percent', '1m', 80)
    assert server._real_metric(*args)['data_source'] == 'unavailable'
    restored = server._real_metric(*args)
    assert restored['data_source'] == 'prometheus'
    assert restored['data_points'] and len(calls) == 1


@pytest.mark.parametrize('metric', ['cpu', 'memory'])
@pytest.mark.parametrize('samples', [
    [[1795000000, 'NaN'], [1795000000, '20'], [1795000060, '+Inf'], [1795000060, '40']],
    [[1795000000, 'NaN'], [1795000060, '-Inf']],
])
def test_metric_range_uses_only_finite_measurements(monkeypatch, metric, samples):
    import json
    from mcp_servers import prometheus_client as module
    monkeypatch.setattr(module.PrometheusClient, '_probe', lambda self: True)
    monkeypatch.setattr(module.requests, 'get', lambda *a, **k: SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: {'status': 'success', 'data': {'result': [{'values': samples}]}},
    ))
    client = module.PrometheusClient()
    query = client.query_cpu if metric == 'cpu' else client.query_memory
    result = query('app', datetime(2026, 11, 18, 12), datetime(2026, 11, 18, 13), 1)
    json.dumps(result, allow_nan=False)
    if len(samples) == 4:
        assert [point['value'] for point in result['data_points']] == [20, 40]
        assert result['statistics']['mean'] == 30
        assert result['data_source'] == 'prometheus'
    else:
        assert result['data_points'] == []
        assert result['data_source'] == 'unavailable'
        assert result['error']


@pytest.mark.parametrize('entry', ['cpu', 'memory', 'up'])
@pytest.mark.parametrize('name', ['api.example', 'api"blue', r'api\node', 'api[blue]|other'])
def test_service_names_survive_promql_string_and_regex_layers(monkeypatch, entry, name):
    from mcp_servers import prometheus_client as module
    monkeypatch.setattr(module.settings, 'MONITOR_BACKEND', 'prometheus')
    monkeypatch.setattr(module.settings, 'PROMETHEUS_URL', 'http://prometheus.test')
    monkeypatch.setattr(module.settings, 'SERVICE_ALIASES', json.dumps({
        '订单': {'monitor': [name, 'order-service']}}))
    monkeypatch.setattr(module.PrometheusClient, '_probe', lambda self: True)
    queries = []
    def query(url, **kwargs):
        queries.append(kwargs['params']['query'])
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
            'status': 'success', 'data': {'result': [] if entry == 'up' else [
                {'values': [[1795000000, '10']]}]}})
    monkeypatch.setattr(module.requests, 'get', query)
    client = module.PrometheusClient()
    if entry == 'up':
        assert client.query_up('订单')['data_source'] == 'prometheus'
    else:
        result = getattr(client, 'query_' + entry)(
            '订单', datetime(2026, 11, 18, 12), datetime(2026, 11, 18, 13), 1)
        assert result['data_source'] == 'prometheus'
    for promql in queries:
        # Default templates use the JSON-compatible subset of PromQL double quotes.
        strings = re.findall(r'instance=~("(?:[^"\\]|\\.)*")', promql)
        assert strings
        for literal in strings:
            regex = json.loads(literal)
            assert re.fullmatch(regex, name + '-0')
            assert re.fullmatch(regex, 'order-service-0')
            assert re.fullmatch(regex, 'unrelated-0') is None
