"""调用参数仍完整交给工具，但日志只能记录脱敏副本。"""
import importlib
import json

import pytest

from src.probe.protocol import redact


@pytest.mark.parametrize('server', ['monitor', 'cls', 'change', 'rag'])
@pytest.mark.parametrize('failure', [False, True])
def test_tool_logs_redact_credentials_without_changing_input(server, failure, caplog):
    module = importlib.import_module(f'mcp_servers.{server}_server')
    headers = json.dumps({'Authorization': 'Basic private-credential',
                          'Cookie': 'session=private-cookie', 'Accept': 'application/json'})
    payload = {'headers': headers, 'payload': {'password': 'private-password'},
               'query': 'request_id=visible-request'}

    @module.log_tool_call
    def tool(**kwargs):
        assert kwargs == payload
        if failure:
            raise RuntimeError('Authorization: Basic private-error')
        return {'ok': True}

    with caplog.at_level('INFO', logger=module.logger.name):
        if failure:
            with pytest.raises(RuntimeError):
                tool(**payload)
        else:
            assert tool(**payload) == {'ok': True}
    for secret in ['private-credential', 'private-cookie', 'private-password', 'private-error']:
        assert secret not in caplog.text
    assert 'visible-request' in caplog.text


def test_json_string_redaction_keeps_valid_shape_and_safe_fields():
    raw = json.dumps({'Authorization': 'Basic hidden', 'count': 3})
    safe = redact(raw)
    assert json.loads(safe) == {'Authorization': '[REDACTED]', 'count': 3}
    assert redact(safe) == safe
