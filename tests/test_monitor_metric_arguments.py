import pytest

from mcp_servers import monitor_server


@pytest.mark.parametrize('value', ['not-a-date', '2026-02-30 10:00:00'])
def test_explicit_invalid_metric_time_is_rejected_before_query(monkeypatch, value):
    called = []
    monkeypatch.setattr(monitor_server, '_real_metric', lambda *args: called.append(args))

    with pytest.raises(ValueError, match='YYYY-MM-DD HH:MM:SS'):
        monitor_server.query_cpu_metrics.fn('api', value, None, '1m')

    assert called == []


@pytest.mark.parametrize('interval', ['0m', '-1m', '1x', '1.5m'])
def test_invalid_metric_interval_is_rejected_before_query(monkeypatch, interval):
    called = []
    monkeypatch.setattr(monitor_server, '_real_metric', lambda *args: called.append(args))

    with pytest.raises(ValueError, match='positive integer'):
        monitor_server.query_memory_metrics.fn('api', None, None, interval)

    assert called == []


@pytest.mark.parametrize('start, end', [
    ('2026-11-20 12:00:00', '2026-11-20 11:59:59'),
    ('2026-11-19 10:00:00', '2026-11-20 10:00:01'),
])
def test_invalid_metric_window_is_rejected_before_query(monkeypatch, start, end):
    called = []
    monkeypatch.setattr(monitor_server, '_real_metric', lambda *args: called.append(args))

    with pytest.raises(ValueError, match='time window'):
        monitor_server.query_cpu_metrics.fn('api', start, end, '1m')

    assert called == []


def test_omitted_metric_time_and_supported_intervals_keep_defaults(monkeypatch):
    calls = []
    monkeypatch.setattr(monitor_server, '_real_metric',
                        lambda *args: calls.append(args) or {'data_source': 'prometheus'})

    monitor_server.query_cpu_metrics.fn('api')
    monitor_server.query_memory_metrics.fn('api', interval='1h')

    assert calls[0][4] == 1
    assert calls[1][4] == 60
