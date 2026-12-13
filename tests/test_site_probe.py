"""网站/服务真实探测引擎单测(mcp_servers/site_probe.py)。

全部用**本地回环**构造真实场景(起一个本地 HTTP 服务 + 监听/未监听端口),
不依赖外网, 可在 CI/离线环境稳定复跑:
  - 端口级: 未监听端口 → refused(服务未启动); 监听端口 → open;
  - 网络层: 不可达地址 → timeout(不能据此判断服务状态);
  - 页面级: 首页 200 → "网站正常"; 不可达 → reachable=False + failure_layer;
  - 接口级: 业务接口 500 → 识别为服务端异常("页面好、服务坏"的核心用例);
  - 深度检查: 首页引用的丢失资源(404) → 计入 issues。
"""

import socket
import threading
from io import BytesIO
from email.message import Message
from unittest.mock import Mock
from urllib.error import HTTPError
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from mcp_servers.site_probe import (
    classify_network_error,
    deep_check,
    probe_http_api,
    probe_website,
    summarize_probe,
    tcp_connect,
)

# 不可达地址(RFC 5737 TEST-NET-1, 保证不会被路由到真实主机)
UNREACHABLE_HOST = "192.0.2.1"

_HOME_HTML = """<html><head><title>探测靶场</title></head>
<body><img src="/missing.png"><a href="/about">about</a></body></html>"""


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # 静音
        pass

    def _send(self, code, body=b"", ctype="text/html; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        p = self.path.split("?")[0]
        if p in ("/", "/index.html"):
            return self._send(200, _HOME_HTML.encode("utf-8"))
        if p == "/about":
            return self._send(200, b"<html><body>about</body></html>")
        if p == "/api/ok":
            return self._send(200, b'{"status":"ok"}', "application/json")
        if p == "/api/boom":
            return self._send(500, b"<html><body>Internal Server Error</body></html>")
        return self._send(404, b"<html><body>404</body></html>")


@pytest.fixture()
def live_server():
    """起一个本地 HTTP 服务(随机端口), 测试结束后关闭。"""
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}"
    server.shutdown()
    server.server_close()


@pytest.fixture()
def closed_port():
    """拿到一个当前无进程监听的端口(绑定后立即关闭)。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class TestTcpConnect:
    def test_ipv6_listener_is_reachable(self):
        listener = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        try:
            try:
                listener.bind(('::1', 0))
            except OSError:
                pytest.skip('IPv6 loopback unavailable on this host')
            listener.listen(1)
            result = tcp_connect('::1', listener.getsockname()[1], timeout_s=1)
            assert result['open'] is True and result['status'] == 'open'
        finally:
            listener.close()

    def test_closed_port_is_refused(self, closed_port):
        """未监听端口 → refused, 提示"服务未启动"。

        超时给到 5s: 部分 Windows 环境对本地关闭端口的拒绝回包延迟约 2s
        (安全软件/防火墙拦截所致), 超时太紧会被误判成 timeout。
        """
        r = tcp_connect("127.0.0.1", closed_port, timeout_s=5.0)
        assert r["open"] is False
        assert r["status"] == "refused"
        assert "未启动" in r["hint"]

    def test_listening_port_is_open(self, live_server):
        """监听中的端口 → open。"""
        port = int(live_server.rsplit(":", 1)[1])
        r = tcp_connect("127.0.0.1", port, timeout_s=2.0)
        assert r["open"] is True
        assert r["status"] == "open"

    def test_unreachable_host_is_timeout(self):
        """不可达地址 → timeout, 且不得据此判断服务状态。"""
        r = tcp_connect(UNREACHABLE_HOST, 80, timeout_s=1.0)
        assert r["open"] is False
        assert r["status"] == "timeout"
        assert "无法判断服务是否启动" in r["hint"]


class TestClassifyNetworkError:
    def test_refused_is_tcp_layer(self):
        reason, hint, layer = classify_network_error(ConnectionRefusedError("refused"))
        assert layer == "tcp"
        assert "未启动" in hint

    def test_timeout_is_tcp_layer_but_not_conclusive(self):
        reason, hint, layer = classify_network_error(socket.timeout("timed out"))
        assert layer == "tcp"
        assert "不能据此判断服务是否启动" in hint

    def test_dns_failure(self):
        reason, hint, layer = classify_network_error(Exception("Name or service not known"))
        assert layer == "dns"


class TestProbeWebsite:
    @pytest.mark.parametrize('code', [404, 503])
    def test_http_error_response_is_closed_before_return(self, monkeypatch, code):
        from mcp_servers import site_probe
        body = BytesIO(b'failed page')
        response = HTTPError('http://app.test/', code, 'failed', Message(), body)
        monkeypatch.setattr(site_probe, '_build_opener', lambda: Mock(open=Mock(side_effect=response)))
        result = probe_website('http://app.test/')
        assert result['reachable'] and result['http_status'] == code
        assert body.closed

    @pytest.mark.parametrize('url,timeout', [
        ('http://[::1', 1), ('http:///missing-host', 1), ('ftp://app.test/file', 1),
        ('http://app.test:0', 1), ('http://app.test:70000', 1), ('', 1),
        ('http://app.test/', 0), ('http://app.test/', float('nan')),
        ('http://app.test/', float('inf')),
    ])
    @pytest.mark.parametrize('probe', ['page', 'api'])
    def test_invalid_probe_input_is_correctable_without_network(self, monkeypatch, url, timeout, probe):
        from mcp_servers import site_probe
        opener = Mock()
        monkeypatch.setattr(site_probe, '_build_opener', opener)
        result = (probe_website(url, timeout) if probe == 'page'
                  else probe_http_api(url, timeout_s=timeout))
        assert result['data_source'] == 'unavailable'
        assert result['failure_layer'] == 'validation' and result['error_hint']
        opener.assert_not_called()

    def test_homepage_ok(self, live_server):
        r = probe_website(live_server + "/", timeout_s=5.0)
        assert r["reachable"] is True
        assert r["http_status"] == 200
        assert "网站正常" in summarize_probe(live_server, r)

    def test_not_found_is_reachable_but_4xx(self, live_server):
        r = probe_website(live_server + "/nope", timeout_s=5.0)
        assert r["reachable"] is True
        assert r["http_status"] == 404

    def test_unreachable_has_failure_layer(self):
        r = probe_website(f"http://{UNREACHABLE_HOST}:80/", timeout_s=1.0)
        assert r["reachable"] is False
        assert r["failure_layer"] == "tcp"


class TestProbeHttpApi:
    @pytest.mark.parametrize('method', ['GET', 'POST'])
    def test_api_redirect_preserves_endpoint_result_and_does_not_replay(self, method):
        from mcp_servers import monitor_server
        from scripts.probes import probe_site
        calls = []

        class RedirectHandler(_Handler):
            def respond(self):
                calls.append((self.command, self.path))
                if self.path == '/login':
                    return self._send(200, b'login form')
                self.send_response(302)
                self.send_header('Location', '/login')
                self.send_header('Content-Length', '0')
                self.end_headers()

            do_GET = respond
            do_POST = respond

        server = HTTPServer(('127.0.0.1', 0), RedirectHandler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        base = f'http://127.0.0.1:{server.server_port}'
        try:
            result = monitor_server.check_api_endpoint.fn(base + '/submit', method)
            assert result['http_status'] == 302
            assert result['redirect_location'] == '/login' and '重定向' in result['summary']
            health = monitor_server.check_service_health.fn(base, '/health')
            assert health['healthy'] is False
            cli, problem = probe_site._probe_api(base + '/submit', method, None, None, 2, True)
            assert problem and cli['http_status'] == 302
            assert calls == [(method, '/submit'), ('GET', '/health'), (method, '/submit')]
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=2)

    def test_api_ok(self, live_server):
        r = probe_http_api(live_server + "/api/ok", "GET", None, 5.0)
        assert r["reachable"] is True
        assert r["http_status"] == 200

    def test_api_500_detected(self, live_server):
        """核心用例: 页面能打开, 但业务接口 500 —— 页面检查看不见的那种故障。"""
        page = probe_website(live_server + "/", timeout_s=5.0)
        assert page["http_status"] == 200
        api = probe_http_api(live_server + "/api/boom", "GET", None, 5.0)
        assert api["reachable"] is True
        assert api["http_status"] == 500


class TestDeepCheck:
    def test_second_page_redirect_controls_relative_resource_resolution(self, monkeypatch):
        from mcp_servers import site_probe
        response = Mock(headers=Message())
        response.read.return_value = b'<img src="logo.png">'
        response.geturl.return_value = 'https://app.test/new/index.html'
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        monkeypatch.setattr(site_probe, '_build_opener', lambda **kwargs: Mock(open=Mock(return_value=response)))
        monkeypatch.setattr(site_probe, 'probe_website', lambda *a: {'reachable': True, 'http_status': 200})
        checks, _ = deep_check('https://app.test/old/', {'final_url': 'https://app.test/old/'})
        assert [item['url'] for item in checks] == ['https://app.test/new/logo.png']

    def test_resource_limit_is_declared(self, monkeypatch):
        from mcp_servers import site_probe
        response = Mock(headers=Message())
        response.read.return_value = ''.join(f'<img src="/{i}.png">' for i in range(15)).encode()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        monkeypatch.setattr(site_probe, '_build_opener', lambda **kwargs: Mock(open=Mock(return_value=response)))
        monkeypatch.setattr(site_probe, 'probe_website', lambda *a: {'reachable': True, 'http_status': 200})
        checks, issues = deep_check('https://app.test/', {})
        assert len(checks) == 12
        assert any('15' in issue['detail'] and '12' in issue['detail'] for issue in issues)

    @pytest.mark.parametrize('html, expected', [
        ('<script src=/main.js></script>', ['https://app.test/main.js']),
        ('<a href="/api?a=1&amp;b=2">link</a>', ['https://app.test/api?a=1&b=2']),
        ('<!-- <img src="/missing.png"> --><img src="/real.png">', ['https://app.test/real.png']),
        ('<base href="/assets/"><script src="main.js"></script>', ['https://app.test/assets/main.js']),
    ])
    def test_resource_extraction_obeys_html_semantics(self, monkeypatch, html, expected):
        from mcp_servers import site_probe
        response = Mock(headers=Message())
        response.read.return_value = html.encode()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        monkeypatch.setattr(site_probe, '_build_opener', lambda **kwargs: Mock(open=Mock(return_value=response)))
        monkeypatch.setattr(site_probe, 'probe_website', lambda *a: {'reachable': True, 'http_status': 200})
        checks, _ = deep_check('https://app.test/', {})
        assert [item['url'] for item in checks] == expected

    def test_resource_scope_uses_origin_and_fragment_free_identity(self, monkeypatch):
        from mcp_servers import site_probe
        html = b'''<img src="http://app.test:443/external.png">
        <img src="https://APP.TEST:443/same.png#one"><img src="/same.png#two">
        <a href="#section">section</a><img src="https://app.test:444/other.png">'''
        response = Mock(headers=Message())
        response.read.return_value = html
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        monkeypatch.setattr(site_probe, '_build_opener', lambda **kwargs: Mock(open=Mock(return_value=response)))
        probe = Mock(return_value={'reachable': True, 'http_status': 200, 'response_ms': 1})
        monkeypatch.setattr(site_probe, 'probe_website', probe)
        checks, issues = deep_check('https://app.test/', {'final_url': 'https://app.test/'})
        assert len(checks) == 1 and not issues
        assert '#' not in checks[0]['url'] and checks[0]['url'].endswith('/same.png')

    def test_body_error_is_preserved_in_subresource_and_issues(self, monkeypatch):
        from mcp_servers import site_probe
        response = Mock(headers=Message())
        response.read.return_value = b'<img src="/main.js">'
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        monkeypatch.setattr(site_probe, '_build_opener', lambda **kwargs: Mock(open=Mock(return_value=response)))
        monkeypatch.setattr(site_probe, 'probe_website', lambda *a: {
            'reachable': True, 'http_status': 200, 'body_error': '正文读取失败', 'response_ms': 1})
        checks, issues = deep_check('https://app.test/', {})
        assert checks[0].get('body_error') == '正文读取失败'
        assert any(issue['url'].endswith('/main.js') for issue in issues)

    def test_deep_check_finds_missing_resource(self, live_server):
        home = probe_website(live_server + "/", timeout_s=5.0)
        sub_checks, issues = deep_check(live_server, home, timeout_s=5.0)
        assert sub_checks, "应探测到首页引用的同源资源"
        urls = {i["url"] for i in issues}
        assert any(u.endswith("/missing.png") for u in urls), f"应报告丢失资源: {issues}"


@pytest.mark.parametrize('kind, limit', [('website', 65536), ('api', 8192)])
@pytest.mark.parametrize('extra', [0, 1])
def test_body_sampling_limit_is_explicit(monkeypatch, kind, limit, extra):
    from mcp_servers import site_probe
    response = Mock(headers=Message())
    response.read.side_effect = BytesIO(b'a' * (limit + extra)).read
    response.getcode.return_value = 200
    response.status = 200
    response.geturl.return_value = 'https://app.test/'
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(site_probe, '_build_opener', lambda **kwargs: Mock(open=Mock(return_value=response)))
    result = (site_probe.probe_website if kind == 'website' else site_probe.probe_http_api)('https://app.test/')
    assert result.get('body_truncated') is bool(extra)
    assert result.get('body_bytes_read') == limit
    if kind == 'api':
        assert result.get('body_snippet_truncated') is True
    elif extra:
        assert '仅' in site_probe.summarize_probe('https://app.test/', result)


@pytest.mark.parametrize('body, content_type, expected', [
    ('<html><title>Home</title></html>', 'text/html', 'unknown'),
    ('{"status":"DOWN"}', 'application/json', 'unhealthy'),
    ('{"healthy":false}', 'application/json', 'unhealthy'),
    ('{"status":"UP"}', 'application/json', 'healthy'),
    ('ok', 'text/plain', 'healthy'),
    ('{"users":[]}', 'application/json', 'unknown'),
])
def test_health_endpoint_requires_health_evidence(monkeypatch, body, content_type, expected):
    from mcp_servers import monitor_server
    from scripts.probes import probe_site
    raw = {'reachable': True, 'http_status': 200, 'response_ms': 1,
           'content_type': content_type, 'body_snippet': body}
    monkeypatch.setattr(monitor_server, 'probe_http_api', lambda *a: dict(raw))
    monkeypatch.setattr(probe_site, 'probe_http_api', lambda *a: dict(raw))
    for result in [monitor_server.check_service_health.fn('http://app.test/'),
                   probe_site._probe_health('http://app.test/', 1, True)[0]]:
        assert result['healthy'] is (expected == 'healthy')
        assert result.get('health_state') == expected
        assert all(item.get('health_state') == expected for item in result['checked'])


def test_readiness_failure_is_not_hidden_by_liveness_success(monkeypatch):
    from mcp_servers import monitor_server
    from scripts.probes import probe_site
    def probe(url, *args):
        return {'reachable': True, 'http_status': 503 if url.endswith('/ready') else 200,
                'response_ms': 1, 'body_snippet': '{"status":"UP"}'}
    for module in (monitor_server, probe_site):
        monkeypatch.setattr(module, 'probe_http_api', probe)
    for result in [monitor_server.check_service_health.fn('http://app.test/'),
                   probe_site._probe_health('http://app.test/', 1, True)[0]]:
        assert result['healthy'] is False
        assert result.get('health_state') == 'unhealthy'


@pytest.mark.parametrize('ports', ['0', '65536', '80,nope', '', '80,8080/tcp', '²'])
@pytest.mark.asyncio
async def test_invalid_port_list_is_recoverable_and_does_not_probe(monkeypatch, ports):
    from unittest.mock import Mock
    from mcp_servers import monitor_server
    probe = Mock(return_value={'port': 80, 'open': True, 'status': 'open'})
    monkeypatch.setattr(monitor_server, 'tcp_connect', probe)
    result = await monitor_server.check_ports.fn('localhost', ports)
    assert result.get('data_source') == 'unavailable'
    assert result.get('error') and result.get('summary')
    probe.assert_not_called()


@pytest.mark.asyncio
async def test_port_list_repeated_entry_is_probed_once(monkeypatch):
    from unittest.mock import Mock
    from mcp_servers import monitor_server
    probe = Mock(side_effect=lambda host, port, timeout: {'port': port, 'open': True, 'status': 'open'})
    monkeypatch.setattr(monitor_server, 'tcp_connect', probe)
    result = await monitor_server.check_ports.fn('localhost', '80, 80, 443')
    assert result['ports'] == [80, 443]
    assert probe.call_count == 2


def test_cli_rejects_incomplete_port_selection_before_probing(monkeypatch):
    from unittest.mock import Mock
    from scripts.probes import probe_site
    probe = Mock()
    monkeypatch.setattr(probe_site, 'tcp_connect', probe)
    result, problem = probe_site._probe_ports('localhost', '80,nope', 1, True)
    assert problem and result['data_source'] == 'unavailable'
    probe.assert_not_called()


@pytest.mark.parametrize('probe_func', [probe_website, probe_http_api])
@pytest.mark.parametrize('status', [200, 503])
@pytest.mark.parametrize('broken', ['charset', 'read'])
def test_body_failure_preserves_received_http_response(monkeypatch, probe_func, status, broken):
    from mcp_servers import site_probe
    headers = Message()
    headers['Content-Type'] = 'text/html; charset=' + ('bad-charset' if broken == 'charset' else 'utf-8')
    response = Mock(headers=headers, status=status)
    response.getcode.return_value = status
    response.geturl.return_value = 'http://app.test/'
    response.read.side_effect = TimeoutError('body timed out') if broken == 'read' else None
    response.read.return_value = b'<title>available</title>'
    opener = Mock()
    if status >= 400:
        error = HTTPError('http://app.test/', status, 'failure', headers, None)
        error.read = response.read
        opener.open.side_effect = error
    else:
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        opener.open.return_value = response
    monkeypatch.setattr(site_probe, '_build_opener', lambda **kwargs: opener)
    result = probe_func('http://app.test/')
    assert result['reachable'] is True and result['http_status'] == status
    if broken == 'read' and (probe_func == probe_http_api or status == 200):
        assert result.get('body_error')
        if probe_func == probe_website:
            assert '正常' not in summarize_probe('http://app.test/', result)


@pytest.mark.parametrize('headers', ['{bad', '[]', 'null', '{"Authorization": null}'])
def test_invalid_headers_do_not_send_changed_request(monkeypatch, headers):
    from mcp_servers import monitor_server
    from scripts.probes import probe_site
    for module, call in [
        (monitor_server, lambda: monitor_server.check_api_endpoint.fn('http://app.test/', headers=headers)),
        (probe_site, lambda: probe_site._probe_api('http://app.test/', 'GET', None, headers, 1, True)[0]),
    ]:
        probe = Mock(return_value={'reachable': True, 'http_status': 200})
        monkeypatch.setattr(module, 'probe_http_api', probe)
        result = call()
        assert result.get('data_source') == 'unavailable' and result.get('error')
        probe.assert_not_called()


@pytest.mark.parametrize('statuses', [('error',), ('refused', 'error')])
@pytest.mark.asyncio
async def test_port_summary_does_not_hide_failed_measurements(monkeypatch, statuses):
    from mcp_servers import monitor_server
    from scripts.probes import probe_site
    results = [{'port': 80 + i, 'open': False, 'status': status, 'hint': 'DNS failure'}
               for i, status in enumerate(statuses)]
    ports = ','.join(str(result['port']) for result in results)
    for module in (monitor_server, probe_site):
        monkeypatch.setattr(module, 'tcp_connect', Mock(side_effect=lambda host, port, timeout: next(r for r in results if r["port"] == port)))
    result = await monitor_server.check_ports.fn('bad-host', ports)
    assert result.get('errors') and '均无监听' not in result['summary']
    cli_result, problem = probe_site._probe_ports('bad-host', ports, 1, True)
    assert problem and cli_result.get('errors')


def test_cli_client_http_error_is_not_total_success(monkeypatch):
    from scripts.probes import probe_site
    monkeypatch.setattr(probe_site, 'probe_http_api', lambda *a: {'reachable': True, 'http_status': 403})
    _, problem = probe_site._probe_api('http://app.test/', 'GET', None, None, 1, True)
    assert problem


def test_website_latency_includes_response_body(monkeypatch):
    from mcp_servers import site_probe
    clock = [10.0]
    response = Mock(headers=Message(), status=200)
    def read_body(limit):
        clock[0] = 14.0
        return b'<title>slow body</title>'
    response.read.side_effect = read_body
    response.geturl.return_value = 'http://app.test/'
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(site_probe, '_build_opener', lambda **kwargs: Mock(open=Mock(return_value=response)))
    monkeypatch.setattr(site_probe.time, 'time', lambda: clock[0])
    monkeypatch.setattr(site_probe.time, 'perf_counter', lambda: clock[0])
    result = probe_website('http://app.test/')
    assert result['response_ms'] == 4000
    assert '偏慢' in summarize_probe('http://app.test/', result)


@pytest.mark.asyncio
async def test_port_batch_keeps_completed_results_and_does_not_block_event_loop(monkeypatch):
    import asyncio
    import threading
    from mcp_servers import monitor_server

    started = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(monitor_server, '_PORT_BATCH_TIMEOUT', 0.15)

    def probe(host, port, timeout):
        assert timeout == 4.0
        if port == 81:
            started.set()
            release.wait(2)
        return {'port': port, 'open': True, 'status': 'open'}

    monkeypatch.setattr(monitor_server, 'tcp_connect', probe)
    try:
        result = await monitor_server.check_ports.fn('localhost', '81,80')
        assert started.is_set() and not release.is_set()
        assert result['batch_complete'] is False
        assert result['open_ports'] == [80]
        assert [r['status'] for r in result['results']] == ['not_completed', 'open']
    finally:
        release.set()
