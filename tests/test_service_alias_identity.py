"""服务别名不得把一个合法但未登记的服务重定向到另一个服务。"""
import json
from unittest.mock import Mock

import pytest

from mcp_servers import change_client, service_map


@pytest.mark.parametrize('raw', ['api', 'unrelated-billing-api'])
def test_unregistered_service_is_not_redirected_by_substring(monkeypatch, raw):
    monkeypatch.setattr(service_map.settings, 'SERVICE_ALIASES', json.dumps({
        '账单': {'monitor': 'billing-api', 'logs': 'billing-logs-*', 'changes': 'billing'}}))
    for backend in service_map.ALIAS_BACKENDS:
        assert service_map.resolve_service(raw, backend) == [raw]


def test_ambiguous_alias_is_not_selected_by_config_order(monkeypatch):
    monkeypatch.setattr(service_map.settings, 'SERVICE_ALIASES', json.dumps({
        '旧服务': {'monitor': 'shared-api', 'logs': 'old-logs-*'},
        '新服务': {'monitor': 'shared-api', 'logs': 'new-logs-*'},
    }))
    assert service_map.resolve_service('shared-api', 'logs') == ['shared-api']


def test_exact_and_explicit_index_pattern_keep_cross_namespace_lookup(monkeypatch):
    monkeypatch.setattr(service_map.settings, 'SERVICE_ALIASES', json.dumps({
        '账单': {'monitor': 'billing-api', 'logs': 'billing-logs-*', 'changes': 'billing'}}))
    assert service_map.resolve_service('billing-api', 'logs') == ['billing-logs-*']
    assert service_map.resolve_service('billing-logs-2026.11.18', 'changes') == ['billing']


def test_real_client_query_keeps_the_unregistered_service(monkeypatch):
    monkeypatch.setattr(service_map.settings, 'SERVICE_ALIASES', json.dumps({
        '账单': {'monitor': 'billing-api', 'logs': 'billing-logs-*', 'changes': 'billing'}}))
    monkeypatch.setattr(change_client.ChangeClient, '_probe', lambda self: True)
    response = Mock()
    response.json.return_value = {'hits': {'total': 0, 'hits': []}}
    post = Mock(return_value=response)
    monkeypatch.setattr(change_client.requests, 'post', post)
    change_client.ChangeClient().search_changes('api', 1795000000000, 1795000060000)
    conditions = post.call_args.kwargs['json']['query']['bool']['must']
    names = next(item['bool']['should'] for item in conditions if 'bool' in item)
    assert {next(iter(item['term'].values())) for item in names} == {'api'}
