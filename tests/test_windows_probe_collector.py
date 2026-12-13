from pathlib import Path
import asyncio

import pytest

from src.probe.windows.collector import WindowsCollector
from src.probe.windows.config import ProbeConfigError, load_config, allowed_text_path
from scripts.windows_probe import _load_validated_config, run_probe
from scripts.windows_probe import _set_acl
import subprocess
import os
import sys
from dataclasses import replace
from unittest.mock import Mock


def _config(tmp_path: Path):
    log = tmp_path / "orders.log"
    log.write_text("one\ntwo\nthree\n", encoding="utf-8")
    path = tmp_path / "probe.toml"
    path.write_text(f'''
target_id = "windows-local-01"
gateway_url = "ws://127.0.0.1:18767/probe/ws"
token_file = '{str(tmp_path / 'token').replace("'", "''")}'
baseline_interval_seconds = 60
[services.orders]
service_name = "OrdersService"
process_names = ["orders.exe"]
log_channels = ["Application"]
log_providers = ["Orders"]
text_logs = ['{str(log).replace("'", "''")}']
[dependencies.database]
host = "127.0.0.1"
port = 1433
health_scheme = "http"
health_path = "/health"
''', encoding="utf-8")
    (tmp_path / "token").write_text("test-token", encoding="utf-8")
    return load_config(path), log


def test_config_allow_list_and_text_log_tail(tmp_path):
    cfg, log = _config(tmp_path)
    assert allowed_text_path(cfg, "orders", str(log))
    collector = WindowsCollector(cfg)
    result = collector.text_logs("orders", str(log), lines=2)
    assert result["operation"] == "text_logs"
    assert result["payload"]["lines"] == ["two", "three"]
    assert result["raw_hash"].startswith("sha256:")
    assert result["truncated"] is True


@pytest.mark.parametrize('claim', ['occupancy', 'recovered'])
def test_installer_log_stages_do_not_prove_occupancy_or_recovery(tmp_path, monkeypatch, claim):
    import json
    from src.probe.protocol import evidence
    from src.settings import settings
    from src.agent.aiops.strategies import investigation as inv
    from tests.test_concrete_investigation_checks import state, decision, decide

    cfg, log = _config(tmp_path)
    monkeypatch.setattr(settings, 'PROBE_TARGET_ID', cfg.target_id)
    # Same error number, different components and different installation attempts.
    replace_failure = '10:01 attempt=1 op=replace_directory win32=5 access denied'
    extract_failure = '10:06 attempt=2 op=extract archive_status=5 extraction aborted'
    log.write_text(f'{replace_failure}\n{extract_failure}\n', encoding='utf-8')
    observed = WindowsCollector(cfg).text_logs('orders', str(log), lines=10)
    assert observed['payload']['lines'] == [replace_failure, extract_failure]
    process = evidence(target_id=cfg.target_id, operation='processes', payload={
        'service': 'orders', 'processes': [{'name': 'orders.exe', 'pid': 123}], 'matched_count': 1})
    current = state()
    current.update(input='安装目录替换失败，随后解包也失败', raw_evidence=[
        ('installer log', json.dumps(observed)), ('process list', json.dumps(process))],
        target_resolution={'status': 'resolved', 'allowed_services': ['orders'], 'allowed_dependencies': []})
    refs = [inv.Citation(evidence_id='e1.1', quote=replace_failure),
            inv.Citation(evidence_id='e1.1', quote=extract_failure),
            inv.Citation(evidence_id='e2.1', quote='"pid": 123')]
    proposal = decision(next_check='', next_tools=[], next_arguments=None, supporting_evidence=refs,
                        scope='本次安装尝试', **(
        {'outcome': 'root_cause', 'conclusion_level': 'confirmed_cause', 'root_cause': '同名进程占用目录'}
        if claim == 'occupancy' else {'outcome': 'healthy', 'conclusion_level': 'healthy_within_scope'}))
    result = decide(current, proposal)
    assert result['diagnosis']['kind'] not in {'healthy_within_scope', 'confirmed_cause'}
    assert '根因：同名进程占用目录' not in result['response']


def test_process_application_does_not_query_windows_service_manager(tmp_path, monkeypatch):
    cfg, _ = _config(tmp_path)
    path = tmp_path / 'probe.toml'
    path.write_text(path.read_text(encoding='utf-8').replace('[services.orders]',
        '[services.orders]\nkind = "process"'), encoding='utf-8')
    cfg = load_config(path)
    manager = Mock(side_effect=AssertionError('process application must not access SCM'))
    monkeypatch.setitem(sys.modules, 'win32service', Mock(OpenSCManager=manager))
    collector = WindowsCollector(cfg)
    assert collector.inventory()['payload']['configured_services']['orders']['kind'] == 'process'
    result = collector.services('orders')['payload']
    assert result['state'] == 'not_applicable' and 'error' not in result
    manager.assert_not_called()


def test_service_kind_defaults_to_windows_service_and_rejects_unknown(tmp_path):
    cfg, _ = _config(tmp_path)
    assert cfg.services['orders'].kind == 'windows_service'
    path = tmp_path / 'probe.toml'
    path.write_text(path.read_text(encoding='utf-8').replace('[services.orders]',
        '[services.orders]\nkind = "shell"'), encoding='utf-8')
    with pytest.raises(ProbeConfigError, match='kind'):
        load_config(path)


def test_collector_redacts_text_before_hashing_and_leaving_target(tmp_path):
    from src.probe.evidence import validate_evidence
    cfg, log = _config(tmp_path)
    log.write_text('Authorization: Basic hidden-credential\nCookie: sid=hidden-credential\nconnection refused\n', encoding='utf-8')
    result = WindowsCollector(cfg).text_logs('orders', str(log))
    assert 'hidden-credential' not in str(result)
    assert 'connection refused' in str(result)
    assert validate_evidence(result, target_id=cfg.target_id) is result


def test_text_tail_does_not_read_whole_large_file(tmp_path, monkeypatch):
    cfg, log = _config(tmp_path)
    with log.open("wb") as handle:
        handle.seek(8 * 1024 * 1024)
        handle.write(b"\nlast line\n")
    monkeypatch.setattr(Path, "read_bytes", lambda self: pytest.fail("unbounded file read"))
    result = WindowsCollector(cfg).text_logs("orders", str(log), lines=1)
    assert result["payload"]["lines"] == ["last line"]
    assert result["truncated"] is True


def test_text_pattern_cannot_match_nested_directory_or_alternate_stream(tmp_path):
    cfg, _ = _config(tmp_path)
    service = replace(cfg.services["orders"], text_logs=(str(tmp_path / "*.log"),))
    cfg = replace(cfg, services={"orders": service})
    assert allowed_text_path(cfg, "orders", str(tmp_path / "normal.log"))
    assert not allowed_text_path(cfg, "orders", str(tmp_path / "nested" / "secret.log"))
    assert not allowed_text_path(cfg, "orders", str(tmp_path / "normal.log:secret.log"))


@pytest.mark.skipif(os.name != 'nt', reason='Windows short/long directory aliases')
def test_text_log_short_directory_alias_matches_opened_long_path(tmp_path):
    import win32api
    cfg, log = _config(tmp_path)
    short_parent = win32api.GetShortPathName(str(tmp_path))
    long_parent = str(tmp_path.resolve(strict=True))
    if short_parent.casefold() == long_parent.casefold():
        pytest.skip('8.3 directory aliases are disabled on this volume')
    cfg = replace(cfg, services={'orders': replace(cfg.services['orders'],
                  text_logs=(str(Path(short_parent) / '*.log'),))})
    assert allowed_text_path(cfg, 'orders', str(Path(long_parent) / log.name))
    result = WindowsCollector(cfg).text_logs('orders', str(Path(short_parent) / log.name))
    assert result['payload']['lines'] == ['one', 'two', 'three']
    assert not allowed_text_path(cfg, 'orders', str(Path(long_parent) / 'nested' / log.name))


@pytest.mark.skipif(os.name != 'nt', reason='Windows case-insensitive paths')
def test_text_log_windows_case_and_separators_preserve_allow_list(tmp_path):
    cfg, log = _config(tmp_path)
    requested = str(log).upper().replace('\\', '/')
    assert allowed_text_path(cfg, 'orders', requested)
    assert WindowsCollector(cfg).text_logs('orders', requested)['payload']['lines'] == ['one', 'two', 'three']
    for forbidden in (str(log) + ':secret', str(tmp_path / '..' / log.name),
                      '\\\\?\\' + str(log), '\\\\server\\share\\orders.log'):
        assert not allowed_text_path(cfg, 'orders', forbidden)


def test_text_log_junction_cannot_escape_allow_list(tmp_path):
    cfg, _ = _config(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.log").write_text("must not read", encoding="utf-8")
    link = tmp_path / "linked"
    if os.name == "nt":
        subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(link), str(outside)], check=True, capture_output=True)
    else:
        link.symlink_to(outside, target_is_directory=True)
    try:
        cfg = replace(cfg, services={"orders": replace(cfg.services["orders"], text_logs=(str(link / "*.log"),))})
        assert not allowed_text_path(cfg, 'orders', str(outside / 'secret.log'))
        with pytest.raises(ProbeConfigError):
            WindowsCollector(cfg).text_logs("orders", str(link / "secret.log"))
    finally:
        if os.name == "nt":
            os.rmdir(link)
        else:
            link.unlink()


def test_missing_log_directory_does_not_hide_later_allow_list_entry(tmp_path):
    cfg, log = _config(tmp_path)
    cfg = replace(cfg, services={'orders': replace(cfg.services['orders'],
                  text_logs=(str(tmp_path / 'missing' / '*.log'), str(log)))})
    assert allowed_text_path(cfg, 'orders', str(log))


@pytest.mark.parametrize("url", ["ws://192.168.1.2/probe/ws", "ws://example.com/probe/ws", "wss://user:secret@example.com/probe/ws", "wss:///probe/ws"])
def test_gateway_config_rejects_plaintext_remote_and_credentials(tmp_path, url):
    _config(tmp_path)
    path = tmp_path / "probe.toml"
    path.write_text(path.read_text(encoding="utf-8").replace("ws://127.0.0.1:18767/probe/ws", url), encoding="utf-8")
    with pytest.raises(ProbeConfigError):
        load_config(path)


def test_old_event_ends_reverse_scan_and_missing_time_is_not_evidence(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    cfg, _ = _config(tmp_path)
    now = datetime.now(timezone.utc)
    event = lambda stamp: SimpleNamespace(TimeGenerated=stamp, SourceName="Orders", StringInserts=["hello"], EventID=1, EventType=1)
    api = Mock(EVENTLOG_BACKWARDS_READ=1, EVENTLOG_SEQUENTIAL_READ=2)
    api.ReadEventLog.side_effect = [[event(None), event(now), event(now - timedelta(days=2))], AssertionError("scanned past cutoff")]
    monkeypatch.setitem(sys.modules, "win32evtlog", api)
    result = WindowsCollector(cfg).event_logs("orders")
    assert len(result["payload"]["events"]) == 1
    assert "error" not in result["payload"]
    api.CloseEventLog.assert_called_once()


def test_isolated_worker_returns_real_inventory(tmp_path):
    from src.probe.windows.worker import collect_isolated
    _config(tmp_path)
    result = asyncio.run(collect_isolated(tmp_path / 'probe.toml', 'inventory', {}))
    assert result['operation'] == 'inventory'
    assert result['target_id'] == 'windows-local-01'


@pytest.mark.parametrize('stop', [False, True])
def test_isolated_worker_kills_timed_out_or_stopped_process(tmp_path, monkeypatch, stop):
    from src.probe.windows.worker import collect_isolated
    real_create = asyncio.create_subprocess_exec
    processes = []
    async def create(*args, **kwargs):
        child = await real_create(sys.executable, '-c', 'import time; time.sleep(60)', **kwargs)
        processes.append(child)
        return child
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', create)
    with pytest.raises(InterruptedError if stop else TimeoutError):
        asyncio.run(collect_isolated(tmp_path / 'probe.toml', 'resources', {}, lambda: stop, timeout=0.2))
    assert len(processes) == 1
    assert processes[0].returncode is not None


def test_text_log_path_traversal_is_rejected(tmp_path):
    cfg, _ = _config(tmp_path)
    with pytest.raises(ProbeConfigError):
        WindowsCollector(cfg).text_logs("orders", str(tmp_path / ".." / "secret.log"))


def test_collector_fixed_operations_do_not_expose_shell(tmp_path):
    cfg, _ = _config(tmp_path)
    collector = WindowsCollector(cfg)
    result = collector.processes("orders")
    assert result["operation"] == "processes"
    with pytest.raises(ProbeConfigError):
        collector.collect("exec", {"command": "whoami"})


def test_configured_process_identity_excludes_other_python_and_counts_denied(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from src.probe.windows import collector as module
    cfg, _ = _config(tmp_path)
    path = tmp_path / 'probe.toml'
    path.write_text(path.read_text(encoding='utf-8').replace('process_names = ["orders.exe"]',
        'process_names = ["python.exe"]\nprocess_args = ["--mode-file", "downstream.mode"]'), encoding='utf-8')
    cfg = load_config(path)
    def process(pid, args):
        return SimpleNamespace(info={'pid': pid, 'name': 'python.exe'},
            cmdline=Mock(return_value=args), cpu_percent=Mock(return_value=1),
            memory_info=Mock(return_value=SimpleNamespace(rss=100)))
    right = process(11, ['python.exe', 'app.py', '--mode-file', 'downstream.mode'])
    wrong = process(12, ['python.exe', 'app.py', '--mode-file', 'app.mode', 'downstream.mode'])
    denied = process(13, [])
    denied.cmdline.side_effect = module.psutil.AccessDenied(13)
    monkeypatch.setattr(module, '_tasklist_rows', lambda: {})
    monkeypatch.setattr(module.psutil, 'process_iter', lambda attrs: iter([right, wrong, denied]))
    monkeypatch.setattr(module.time, 'sleep', lambda _: None)
    result = WindowsCollector(cfg).processes('orders')
    assert [row['pid'] for row in result['payload']['processes']] == [11]
    assert result['payload']['skipped_count'] == 1
    assert 'downstream.mode' not in str(result)
    assert WindowsCollector(cfg).inventory()['payload']['configured_services']['orders']['process_identity_configured']


def test_process_cpu_is_sampled_twice_with_one_shared_interval(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from src.probe.windows import collector as module
    cfg, _ = _config(tmp_path)
    samples = []
    first = SimpleNamespace(info={'pid': 101, 'name': 'orders.exe'},
                            memory_info=Mock(return_value=SimpleNamespace(rss=8192)))
    second = SimpleNamespace(info={'pid': 102, 'name': 'orders.exe'},
                             memory_info=Mock(return_value=SimpleNamespace(rss=4096)))
    first.cpu_percent = Mock(side_effect=[0, 37.5])
    second.cpu_percent = Mock(side_effect=[0, 12.5])
    monkeypatch.setattr(module, '_tasklist_rows', lambda: {})
    monkeypatch.setattr(module.psutil, 'process_iter', lambda attrs: iter([first, second]))
    def sample_wait(seconds):
        assert first.cpu_percent.call_count == second.cpu_percent.call_count == 1
        samples.append(seconds)
    monkeypatch.setattr(module.time, 'sleep', sample_wait)
    result = WindowsCollector(cfg).processes('orders', sort_by='cpu')['payload']
    assert [row['cpu_percent'] for row in result['processes']] == [37.5, 12.5]
    assert samples == [0.1]
    assert result['cpu_sample_interval_seconds'] == 0.1
    assert result['cpu_sampled'] is True


def test_memory_sorted_snapshot_skips_the_cpu_round_trip(tmp_path, monkeypatch):
    """按内存排序时不该付第二次 CPU 采样的代价：那是一次额外的 0.1s 等待加
    每进程一次 OpenProcess，在低权限服务账户下每进程约 5ms。"""
    from types import SimpleNamespace
    from src.probe.windows import collector as module
    cfg, _ = _config(tmp_path)
    process = SimpleNamespace(info={'pid': 101, 'name': 'orders.exe'},
                              cpu_percent=Mock(side_effect=AssertionError('cpu sampled')),
                              memory_info=Mock(return_value=SimpleNamespace(rss=4096)))
    monkeypatch.setattr(module, '_tasklist_rows', lambda: {101: ('orders.exe', 4096)})
    monkeypatch.setattr(module.psutil, 'process_iter', lambda attrs: iter([process]))
    monkeypatch.setattr(module.time, 'sleep', lambda _: pytest.fail('memory sort must not wait'))
    payload = WindowsCollector(cfg).processes('orders')['payload']
    assert payload['cpu_sampled'] is False
    assert payload['cpu_sample_interval_seconds'] is None
    assert payload['processes'][0]['cpu_percent'] is None
    assert payload['processes'][0]['memory_bytes'] == 4096
    # 批量来源已给出内存，就不该再逐进程 OpenProcess 读一次。
    assert process.memory_info.call_count == 0


@pytest.mark.parametrize('fail_on_first_read', [True, False])
def test_process_cpu_permission_failure_is_not_reported_as_zero(tmp_path, monkeypatch, fail_on_first_read):
    from types import SimpleNamespace
    from src.probe.windows import collector as module
    cfg, _ = _config(tmp_path)
    process = SimpleNamespace(info={'pid': 101, 'name': 'orders.exe'},
                              memory_info=Mock(return_value=SimpleNamespace(rss=4096)),
                              cpu_percent=Mock(side_effect=module.psutil.AccessDenied(101)
                                  if fail_on_first_read else [0, module.psutil.AccessDenied(101)]))
    monkeypatch.setattr(module, '_tasklist_rows', lambda: {})
    monkeypatch.setattr(module.psutil, 'process_iter', lambda attrs: iter([process]))
    monkeypatch.setattr(module.time, 'sleep', lambda _: None)
    result = WindowsCollector(cfg).processes('orders', sort_by='cpu')['payload']['processes'][0]
    assert result['cpu_percent'] is None
    assert result['cpu_error'] == 'AccessDenied'


def test_dependency_must_be_configured(tmp_path):
    cfg, _ = _config(tmp_path)
    with pytest.raises(ProbeConfigError):
        WindowsCollector(cfg).dependency_probe("unknown")


@pytest.mark.parametrize('sort_by', ['memory', 'cpu'])
def test_process_snapshot_selects_heavy_process_beyond_output_cap(tmp_path, monkeypatch, sort_by):
    from types import SimpleNamespace
    from src.probe.windows import collector as module
    cfg, _ = _config(tmp_path)
    processes = [SimpleNamespace(info={'pid': pid, 'name': 'orders.exe'},
        memory_info=Mock(return_value=SimpleNamespace(rss=pid * 1024)),
        cpu_percent=Mock(side_effect=[0, float(pid)])) for pid in range(1, 301)]
    monkeypatch.setattr(module, '_tasklist_rows', lambda: {})
    monkeypatch.setattr(module.psutil, 'process_iter', lambda attrs: iter(processes))
    monkeypatch.setattr(module.time, 'sleep', lambda _: None)
    result = WindowsCollector(cfg).collect('processes', {'sort_by': sort_by})
    payload = result['payload']
    assert len(payload['processes']) == 256
    assert payload['processes'][0]['pid'] == 300
    assert payload['matched_count'] == payload['inspected_count'] == 300
    assert payload['sort_by'] == sort_by
    assert result['truncated'] is True


def test_process_snapshot_prefers_the_bulk_source_over_per_process_reads(tmp_path, monkeypatch):
    """批量来源给出内存时不再逐进程 OpenProcess，这是 5 秒降到亚秒的关键。"""
    from types import SimpleNamespace
    from src.probe.windows import collector as module
    cfg, _ = _config(tmp_path)
    process = SimpleNamespace(info={'pid': 42, 'name': 'orders.exe'},
                              memory_info=Mock(side_effect=AssertionError('per-process read')))
    monkeypatch.setattr(module, '_tasklist_rows', lambda: {42: ('orders.exe', 7_340_032)})
    monkeypatch.setattr(module.psutil, 'process_iter', lambda attrs: iter([process]))
    payload = WindowsCollector(cfg).processes('orders')['payload']
    assert payload['processes'][0]['memory_bytes'] == 7_340_032
    assert payload['memory_unavailable_count'] == 0
    assert process.memory_info.call_count == 0


def test_tasklist_rows_parses_working_set_and_ignores_broken_output(monkeypatch):
    from types import SimpleNamespace
    from src.probe.windows import collector as module
    monkeypatch.setattr(module.subprocess, 'run', lambda *a, **k: SimpleNamespace(
        returncode=0, stdout='\n"orders.exe","101","Console","1","7,340 K"\n'
                              '"other.exe","202","Services","0","N/A"\n', stderr=''))
    assert module._tasklist_rows() == {101: ('orders.exe', 7_340 * 1024),
                                       202: ('other.exe', None)}


def test_tasklist_rows_returns_empty_when_the_command_fails(monkeypatch):
    from types import SimpleNamespace
    from src.probe.windows import collector as module
    monkeypatch.setattr(module.subprocess, 'run', lambda *a, **k: SimpleNamespace(
        returncode=1, stdout='', stderr='拒绝访问。'))
    assert module._tasklist_rows() == {}

    def boom(*args, **kwargs):
        raise OSError('tasklist missing')
    monkeypatch.setattr(module.subprocess, 'run', boom)
    assert module._tasklist_rows() == {}


def test_process_snapshot_exact_cap_is_not_truncated_and_empty_filter_is_not_global(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from src.probe.windows import collector as module
    cfg, _ = _config(tmp_path)
    processes = [SimpleNamespace(info={'pid': pid, 'name': 'other.exe'},
        memory_info=Mock(side_effect=module.psutil.AccessDenied(pid)),
        cpu_percent=Mock(side_effect=module.psutil.AccessDenied(pid)))
        for pid in range(256)]
    monkeypatch.setattr(module, '_tasklist_rows', lambda: {})
    monkeypatch.setattr(module.psutil, 'process_iter', lambda attrs: iter(processes))
    result = WindowsCollector(cfg).processes(sort_by='cpu')
    assert not result.get('truncated', False)
    assert result['payload']['memory_unavailable_count'] == 256
    assert result['payload']['cpu_unavailable_count'] == 256
    if os.name == 'nt':
        idle = next(row for row in result['payload']['processes'] if row['pid'] == 0)
        assert idle['cpu_role'] == 'idle_time_not_workload'
    cfg = replace(cfg, services={'orders': replace(cfg.services['orders'], process_names=())})
    assert WindowsCollector(cfg).processes('orders')['payload']['processes'] == []


def test_process_snapshot_rejects_unrecognized_sort_without_collecting(tmp_path, monkeypatch):
    from src.probe.windows import collector as module
    cfg, _ = _config(tmp_path)
    monkeypatch.setattr(module.psutil, 'process_iter', lambda *_: pytest.fail('invalid query was collected'))
    with pytest.raises(ProbeConfigError):
        WindowsCollector(cfg).collect('processes', {'sort_by': 'command'})


@pytest.mark.parametrize('status, body', [(200, b'healthy'), (503, b'database unavailable'),
                                       (503, b'x' * 2048), (302, b'redirect blocked'),
                                       (400, b'DisallowedHost at /\nInvalid HTTP_HOST header'),
                                       (400, b'<html><title>DisallowedHost at /</title>'),
                                       (400, b'OtherError at /\nDisallowedHost mentioned in body')])
def test_dependency_http_preserves_status_bounds_body_and_does_not_redirect(tmp_path, status, body):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from src.probe.evidence import validate_evidence
    cfg, _ = _config(tmp_path)
    requests = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            assert '*/*' in self.headers.get('Accept', '')
            requests.append(self.path)
            self.send_response(status)
            if status == 302:
                self.send_header('Location', '/must-not-follow')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    cfg = replace(cfg, dependencies={'database': replace(cfg.dependencies['database'],
                  port=server.server_address[1])})
    try:
        result = WindowsCollector(cfg).dependency_probe('database')
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
    assert requests == ['/health']
    assert result['payload']['tcp'] == 'ok'
    http = result['payload']['http']
    assert http['status'] == status
    assert http['url'].endswith('/health')
    assert http.get('exception_type') == ('DisallowedHost' if body.startswith(b'DisallowedHost at /\n')
        or b'<title>DisallowedHost ' in body else None)
    assert http['body_prefix'] == body[:1024].decode()
    assert http['truncated'] is (len(body) > 1024)
    assert not result.get('truncated')  # Only http.body_prefix is incomplete.
    assert validate_evidence(result, target_id=cfg.target_id) is result


def test_dependency_probe_skips_http_after_a_failed_tcp_connect(tmp_path, monkeypatch):
    from src.probe.windows import collector as module
    cfg, _ = _config(tmp_path)
    monkeypatch.setattr(module.socket, 'create_connection', Mock(side_effect=ConnectionRefusedError()))
    opened = Mock()
    monkeypatch.setattr(module, 'build_opener', opened)
    result = WindowsCollector(cfg).dependency_probe('database')
    payload = result['payload']
    assert payload['tcp'] == 'failed'
    assert payload['tcp_error'] == 'ConnectionRefusedError'
    assert payload['http'] == {'skipped': 'tcp failed'}
    opened.assert_not_called()  # A refused socket cannot answer HTTP.
    assert payload['elapsed_ms'] < 3000


def test_port_filter_finds_listener_after_unrelated_connections(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from src.probe.evidence import validate_evidence
    cfg, _ = _config(tmp_path)
    def connection(port, status='ESTABLISHED', pid=9):
        return SimpleNamespace(family=2, type=1, status=status,
            laddr=SimpleNamespace(ip='127.0.0.1', port=port), raddr=(), pid=pid)
    rows = [connection(10000 + index) for index in range(300)]
    rows += [connection(23456, 'LISTEN', None)]
    monkeypatch.setattr('src.probe.windows.collector.psutil.net_connections', lambda **_: rows)
    result = WindowsCollector(cfg).collect('ports', {'local_port': 23456, 'listening_only': True})
    assert len(result['payload']['ports']) == 1
    assert result['payload']['ports'][0]['local']['port'] == 23456
    assert result['payload']['ports'][0]['pid'] is None
    assert result['payload']['local_port'] == 23456
    assert result['payload']['listening_only'] is True
    assert result['payload']['matched_count'] == 1
    assert not result.get('truncated')
    assert result['collector_version'] == '1.0.1'
    validate_evidence(result, target_id=cfg.target_id)


@pytest.mark.parametrize('count,truncated', [(2, False), (3, True)])
def test_port_truncation_counts_matching_rows(tmp_path, monkeypatch, count, truncated):
    from types import SimpleNamespace
    cfg, _ = _config(tmp_path)
    row = SimpleNamespace(family=2, type=1, status='LISTEN',
        laddr=SimpleNamespace(ip='127.0.0.1', port=23456), raddr=(), pid=9)
    monkeypatch.setattr('src.probe.windows.collector.psutil.net_connections', lambda **_: [row] * count)
    result = WindowsCollector(cfg).ports(limit=2, local_port=23456, listening_only=True)
    assert len(result['payload']['ports']) == 2
    assert bool(result.get('truncated')) == truncated


@pytest.mark.parametrize('params', [{'local_port': 0}, {'local_port': True},
    {'local_port': 65536}, {'local_port': '80'}, {'listening_only': 'false'}])
def test_port_filters_rejected_before_collection(tmp_path, monkeypatch, params):
    cfg, _ = _config(tmp_path)
    monkeypatch.setattr('src.probe.windows.collector.psutil.net_connections',
        lambda **_: pytest.fail('invalid filters reached collection'))
    with pytest.raises(ValueError):
        WindowsCollector(cfg).collect('ports', params)


def test_inventory_exposes_allowed_log_queries_without_credentials(tmp_path):
    cfg, log = _config(tmp_path)
    payload = WindowsCollector(cfg).inventory()['payload']
    assert payload['configured_services']['orders']['service_name'] == 'OrdersService'
    assert payload['configured_services']['orders']['text_logs'] == list(cfg.services['orders'].text_logs)
    assert payload['configured_dependencies'] == ['database']
    assert str(log) in payload['configured_services']['orders']['text_logs']
    assert 'test-token' not in str(payload)


def test_naive_event_time_is_local_time_converted_to_utc():
    from datetime import datetime, timezone
    from src.probe.windows.collector import _safe_dt
    local = datetime(2026, 10, 17, 10, 23, 12)
    converted = datetime.fromisoformat(_safe_dt(local).replace('Z', '+00:00'))
    assert converted.timestamp() == local.timestamp()
    assert converted.tzinfo == timezone.utc


def test_probe_loop_honors_stop_callback_before_connecting(tmp_path, monkeypatch):
    _, _ = _config(tmp_path)
    monkeypatch.setenv("RAG_AIOPS_PROBE_CONFIG", str(tmp_path / "probe.toml"))
    asyncio.run(run_probe(lambda: True))


def test_install_preflight_rejects_empty_token_before_service_changes(tmp_path, monkeypatch):
    _config(tmp_path)
    (tmp_path / "token").write_text("", encoding="utf-8")
    monkeypatch.setenv("RAG_AIOPS_PROBE_CONFIG", str(tmp_path / "probe.toml"))
    with pytest.raises(ProbeConfigError, match="token file is empty"):
        _load_validated_config()


def test_acl_failure_is_not_ignored(tmp_path, monkeypatch):
    def fail(command, **kwargs):
        assert kwargs["check"] is True
        assert not kwargs.get('text'), 'icacls uses the Windows code page, not Python UTF-8 mode'
        assert "*S-1-5-19:(OI)(CI)RX" in command
        raise subprocess.CalledProcessError(5, ["icacls"])
    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        _set_acl(tmp_path)


@pytest.mark.skipif(__import__('os').name != 'nt', reason='Windows installer API')
def test_installer_registers_protected_runtime_and_config(tmp_path, monkeypatch):
    import scripts.windows_probe as installer
    import win32service
    import win32serviceutil
    cfg, _ = _config(tmp_path)
    monkeypatch.setenv('RAG_AIOPS_PROBE_CONFIG', str(tmp_path / 'probe.toml'))
    monkeypatch.setattr(installer, 'DEFAULT_CONFIG_DIR', tmp_path / 'deployment')
    monkeypatch.setattr(installer, '_set_acl', lambda *args, **kwargs: None)
    host = tmp_path / 'deployment' / 'runtime' / 'pythonservice.exe'
    monkeypatch.setattr(installer, '_deploy_runtime', lambda path: host)
    def missing(name):
        raise win32service.error(1060, 'QueryServiceStatus', 'missing')
    monkeypatch.setattr(win32serviceutil, 'QueryServiceStatus', missing)
    calls = []
    monkeypatch.setattr(win32serviceutil, 'InstallService', lambda *args, **kwargs: calls.append((args, kwargs)))
    options = []
    monkeypatch.setattr(win32serviceutil, 'SetServiceCustomOption', lambda *args: options.append(args))
    assert installer.install_service() == 0
    assert calls[0][0][0] == 'src.probe.windows.service.ProbeService'
    assert calls[0][1]['exeName'] == str(host)
    assert calls[0][1]['userName'] == r'NT AUTHORITY\LocalService'
    assert options[0][1:] == ('ConfigPath', str((tmp_path / 'probe.toml').resolve()))


@pytest.mark.skipif(os.name != 'nt', reason='Windows service API')
def test_upgrade_restores_original_runtime_when_start_fails(tmp_path, monkeypatch):
    import scripts.windows_probe as installer
    import win32service
    import win32serviceutil
    _config(tmp_path)
    monkeypatch.setenv('RAG_AIOPS_PROBE_CONFIG', str(tmp_path / 'probe.toml'))
    monkeypatch.setattr(installer, 'DEFAULT_CONFIG_DIR', tmp_path)
    old = str(tmp_path / 'old' / 'pythonservice.exe')
    monkeypatch.setattr(installer, '_deploy_runtime', lambda path: tmp_path / 'new' / 'pythonservice.exe')
    monkeypatch.setattr(win32service, 'OpenSCManager', lambda *args: 1)
    monkeypatch.setattr(win32service, 'OpenService', lambda *args: 2)
    monkeypatch.setattr(win32service, 'CloseServiceHandle', lambda *args: None)
    monkeypatch.setattr(win32service, 'QueryServiceConfig', lambda *args: (0, 0, 0, old, None, 0, None, r'NT AUTHORITY\LocalService'))
    monkeypatch.setattr(win32serviceutil, 'GetServiceCustomOption', lambda *args: str(tmp_path / 'probe.toml'))
    states = iter([win32service.SERVICE_RUNNING, win32service.SERVICE_STOPPED])
    monkeypatch.setattr(win32serviceutil, 'QueryServiceStatus', lambda *args: (0, next(states)))
    monkeypatch.setattr(win32serviceutil, 'StopService', lambda *args: None)
    monkeypatch.setattr(win32serviceutil, 'WaitForServiceStatus', lambda *args: None)
    calls = []
    monkeypatch.setattr(win32service, 'ChangeServiceConfig', lambda *args: calls.append(args[4]))
    start = Mock(side_effect=[RuntimeError('new runtime failed'), None])
    monkeypatch.setattr(win32serviceutil, 'StartService', start)
    with pytest.raises(RuntimeError, match='new runtime failed'):
        installer.upgrade_service()
    assert calls[-1] == old
    assert len(calls) == 2
    assert start.call_count == 2

@pytest.mark.parametrize('value', [0, 11, True, 2.5])
def test_dependency_http_timeout_is_bounded(tmp_path, value):
    _config(tmp_path)
    path = tmp_path / 'probe.toml'
    path.write_text(path.read_text(encoding='utf-8') + f'http_timeout_seconds = {str(value).lower()}\n', encoding='utf-8')
    with pytest.raises(ProbeConfigError, match='http_timeout_seconds'):
        load_config(path)


def test_dependency_bearer_stays_local_and_out_of_evidence(tmp_path, monkeypatch):
    from src.probe.windows import collector as module
    from io import BytesIO
    cfg, _ = _config(tmp_path)
    secret = tmp_path / 'auth-token'
    secret.write_text('private-test-token', encoding='utf-8')
    path = tmp_path / 'probe.toml'
    original = path.read_text(encoding='utf-8')
    path.write_text(original + f"bearer_token_file = '{secret}'\nhttp_timeout_seconds = 8\n", encoding='utf-8')
    cfg = load_config(path)
    # A successful TCP step keeps the authenticated HTTP request exercised
    # without depending on a real listener's backlog.
    monkeypatch.setattr(module.socket, 'create_connection', Mock(
        return_value=__import__('contextlib').nullcontext()))
    observed = []
    class Reply(BytesIO):
        code = 200
    def opened(request, timeout):
        observed.append((request.get_header('Authorization'), timeout))
        return Reply(b'reflected private-test-token')
    monkeypatch.setattr(module, 'build_opener', lambda *_: Mock(open=opened))
    result = WindowsCollector(cfg).dependency_probe('database')
    assert observed == [('Bearer private-test-token', 8)]
    assert result['payload']['http']['authenticated_request'] is True
    assert 'private-test-token' not in str(result)
    assert str(secret) not in str(WindowsCollector(cfg).inventory())
    secret.unlink()
    result = WindowsCollector(cfg).dependency_probe('database')
    assert result['payload']['http'] == {'error': 'ProbeConfigError'}
    assert len(observed) == 1  # Missing authentication must not fall back to anonymous.
    path.write_text((original + f"bearer_token_file = '{secret}'\n").replace('host = "127.0.0.1"', 'host = "example.com"'), encoding='utf-8')
    with pytest.raises(ProbeConfigError, match='loopback'):
        load_config(path)


@pytest.mark.asyncio
@pytest.mark.parametrize("baseline_fails, valid_ack", [(True, True), (False, False)])
async def test_probe_only_serves_after_ack_and_survives_baseline_failure(tmp_path, monkeypatch, baseline_fails, valid_ack):
    from types import SimpleNamespace
    from scripts import windows_probe as module
    from src.probe.protocol import evidence
    import json
    import websockets

    token = tmp_path / "probe.token"
    token.write_text("local-test-token", encoding="utf-8")
    config = SimpleNamespace(target_id="probe-test", token_file=token, gateway_url="ws://local-test/probe/ws",
                             baseline_interval_seconds=60)
    sent, collected, reconnect_delays = [], [], []
    incoming = iter([
        {"type": "hello.ack", "protocol": "probe.v1", "target_id": "probe-test" if valid_ack else "other"},
        {"id": "inventory-1", "method": "probe.inventory", "params": {}},
    ])

    class Socket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def send(self, data):
            sent.append(json.loads(data))

        async def recv(self):
            return json.dumps(next(incoming))

    async def collect(path, operation, params, should_stop):
        collected.append(operation)
        if operation == "baseline":
            if baseline_fails:
                raise TimeoutError("baseline exceeded deadline")
            return {"target_id": config.target_id}
        return evidence(target_id=config.target_id, operation=operation, payload={})

    async def retry(delay, should_stop):
        reconnect_delays.append(delay)
        return True

    monkeypatch.setattr(module, "load_config", lambda path: config)
    monkeypatch.setattr(module, "collect_isolated", collect)
    monkeypatch.setattr(module, "_sleep_with_stop", retry)
    monkeypatch.setattr(websockets, "connect", lambda *args, **kwargs: Socket())
    await module.run_probe(lambda: any(entry.get("id") == "inventory-1" for entry in sent))

    if valid_ack:
        assert collected == ["baseline", "inventory"]
        assert sent[-1]["result"]["operation"] == "inventory"
        assert not reconnect_delays
    else:
        assert not collected
        assert [entry["type"] for entry in sent] == ["hello"]
        assert reconnect_delays == [1]


def test_missing_http_probe_auth_stays_unknown_until_local_config_recovers(tmp_path, monkeypatch):
    from io import BytesIO
    from datetime import datetime, timezone
    from src.probe.windows import collector as module
    from src.agent.aiops.watch_signals import poll_probe_check
    from src.agent.aiops.continuous_monitor import classify_up_samples

    _config(tmp_path)
    config_file, token = tmp_path / 'probe.toml', tmp_path / 'auth-token'
    config_file.write_text(config_file.read_text(encoding='utf-8') + f"bearer_token_file = '{token}'\n", encoding='utf-8')
    probe = WindowsCollector(load_config(config_file))
    http = Mock()
    monkeypatch.setattr(module, 'build_opener', lambda *_: Mock(open=http))
    monkeypatch.setattr(module.socket, 'gethostbyname_ex', lambda _: ('', [], ['127.0.0.1']))
    monkeypatch.setattr(module.socket, 'create_connection', lambda *a, **kw: BytesIO())
    check = {'kind': 'http', 'dependency': 'database', 'max_elapsed_ms': 500}
    observation = poll_probe_check(probe, 'database', check)
    assert classify_up_samples(observation, datetime.now(timezone.utc), 120)[0] == 'unknown'
    assert 'authentication configuration' in observation['error']
    http.assert_not_called()

    token.write_text('test-credential', encoding='utf-8')
    reply = BytesIO(b'healthy')
    reply.code = 200
    http.return_value = reply
    observation = poll_probe_check(probe, 'database', check)
    assert classify_up_samples(observation, datetime.now(timezone.utc), 120)[0] == 'healthy'
    assert http.call_count == 1


@pytest.mark.parametrize('outcome', ['snapshot', 'unavailable'])
def test_network_snapshot_is_fixed_readonly_and_keeps_unknown_proxy(tmp_path, monkeypatch, outcome):
    cfg, _ = _config(tmp_path)
    output = subprocess.CompletedProcess([], 0, '{"interfaces":[{"adapter":"无线网卡","addresses":["192.0.2.4"]}],"proxy_enabled":null}')
    run = Mock(return_value=output) if outcome == 'snapshot' else Mock(side_effect=subprocess.TimeoutExpired('powershell.exe', 8))
    monkeypatch.setattr(subprocess, 'run', run)
    collector = WindowsCollector(cfg)
    with pytest.raises(ProbeConfigError, match='no parameters'):
        collector.collect('network', {'host': 'unregistered-host'})
    run.assert_not_called()
    record = collector.collect('network', {})
    assert record['target_id'] == cfg.target_id and record['operation'] == 'network'
    command = run.call_args.args[0]
    assert command[0] == 'powershell.exe' and 'Get-NetIPConfiguration' in command[-1]
    assert 'ProxyServer' not in command[-1] and 'unregistered-host' not in command[-1]
    assert run.call_args.kwargs['timeout'] == 8 and run.call_args.kwargs['encoding'] == 'utf-8'
    if outcome == 'snapshot':
        assert record['payload']['interfaces'][0]['adapter'] == '无线网卡'
        assert record['payload']['proxy_enabled'] is None
    else:
        assert record['payload'] == {'error': 'network_configuration_unavailable'}
