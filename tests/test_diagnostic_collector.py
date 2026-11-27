import pytest

from mcp_servers.diagnostic_collector import collect


def test_collector_logs_only_accept_configured_service_and_path(tmp_path):
    log = tmp_path / "service.log"
    log.write_text("started\nconnection refused\n")
    config = {"target_id": "test-target", "services": {"api": {"logs": [str(log)]}}}
    result = collect({"operation": "logs", "service": "api", "lines": 1,
                      "path": "/etc/shadow", "command": "touch /tmp/unsafe"}, config)
    assert result["logs"][0]["content"] == "connection refused"
    assert result["target_id"] == "test-target" and result["collected_at"]
    with pytest.raises(ValueError):
        collect({"operation": "logs", "service": "unconfigured"}, config)


def test_collector_refuses_arbitrary_exec_or_network_target():
    config = {"target_id": "test-target", "services": {}}
    with pytest.raises(ValueError):
        collect({"operation": "exec", "command": "id"}, config)
    with pytest.raises(ValueError):
        collect({"operation": "dependency", "dependency": "unconfigured",
                 "host": "unapproved-host", "port": 22}, config)


def test_dependency_health_cannot_use_unconfigured_endpoint():
    config = {"target_id": "test-target", "services": {},
              "dependencies": {"cache": {"host": "127.0.0.1", "port": 1}}}
    with pytest.raises(ValueError):
        collect({"operation": "dependency", "dependency": "cache", "probe": "health",
                 "path": "/business/write"}, config)
    with pytest.raises(ValueError):
        collect({"operation": "dependency", "dependency": "cache", "probe": "exec"}, config)


def test_log_file_failure_keeps_other_readable_sources_and_reports_coverage(tmp_path):
    good = tmp_path / 'good.log'
    good.write_text('upstream refused\n', encoding='utf-8')
    config = {'target_id': 'target', 'services': {'app': {
        'logs': [str(tmp_path / 'missing.log'), str(good)]}}}
    result = collect({'operation': 'logs', 'service': 'app'}, config)
    assert any(row.get('content') == 'upstream refused' for row in result['logs'])
    assert result['partial'] is True and result['log_errors']
    assert result['log_errors'][0]['error_type'] == 'FileNotFoundError'


def test_all_failed_logs_are_not_successful_empty_collection(tmp_path):
    result = collect({'operation': 'logs', 'service': 'app'}, {
        'target_id': 'target', 'services': {'app': {'logs': [str(tmp_path / 'missing')]}}})
    assert result['data_source'] == 'unavailable' and result['error']


@pytest.mark.parametrize('source_count', [1, 9])
def test_log_tail_and_source_limit_are_explicit(tmp_path, source_count):
    paths = []
    for index in range(source_count):
        path = tmp_path / str(index)
        path.write_text('first\n' + 'x' * 18000 + '\nlast\n', encoding='utf-8')
        paths.append(str(path))
    result = collect({'operation': 'logs', 'service': 'app', 'lines': 1}, {
        'target_id': 'target', 'services': {'app': {'logs': paths}}})
    assert result['truncated'] is True
    assert result['logs'][0]['truncated'] is True
    assert result['logs'][0]['content'] == 'last'
    assert result['configured_log_count'] == source_count
