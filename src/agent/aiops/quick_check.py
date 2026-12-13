"""Bounded, read-only checks for unambiguous status requests."""
import ipaddress
import json
import re
from urllib.parse import urlsplit

from src.probe.protocol import redact
from src.settings import settings

QUICK_TIMEOUT = 20
TASK = '快速检查'
_HOST = re.compile(r'(?:帮我)?(?:检查(?:一下|下)?|看看|查看)(?:本机|这台电脑)(?:的)?网络(?:是否|是[不是])?正常[吗？?。！!]*')
_SITE = re.compile(
    r'(?:帮我)?(?:检查(?:一下|下)?|看看|查看|测试)\s*(?:(?:网址|站点|网站|网页)\s*)?'
    r'(https?://[^\s，。！？<>"“”]+)(?:\s+(?:预期 HTTP (?P<expected>[2-5][0-9]{2})|'
    r'的?(?:是否|能否|可否)?\s*(?:(?:能|可以)\s*)?(?:正常访问|访问|打开|可达|正常)))?[吗？。！!]*', re.I
)

_SITE_QUESTION = re.compile(
    r'(?:请问\s*)?(https?://[^\s，。！？<>"“”]+)\s+(?:能否|能|可以|可否|是否能)\s*'
    r'(?:正常访问|访问|打开)[吗？?。！!]*', re.I
)


def quick_request(query):
    query = str(query).strip()
    if _HOST.fullmatch(query.replace(' ', '')):
        return {'kind': 'host', 'target': settings.PROBE_TARGET_ID}
    match = _SITE.fullmatch(query) or _SITE_QUESTION.fullmatch(query)
    if not match:
        return None
    url = match[1]
    try:
        parsed = urlsplit(url)
        allowed = bool(parsed.hostname and not parsed.username and not parsed.password
                       and url.isascii() and '?' not in url and '#' not in url and '\\' not in url
                       and not any(ord(char) < 32 or ord(char) == 127 for char in url))
        _ = parsed.port
    except ValueError:
        allowed = False
    if not allowed:
        return {'kind': 'site', 'target': '请求中的网址', 'unsupported': True}
    request = {'kind': 'site', 'target': url}
    if expected := match.groupdict().get('expected'):
        request['expected_http_status'] = int(expected)
    return request


def _same_site_entry(url, final_url):
    try:
        start, end = urlsplit(url), urlsplit(final_url)
        if not start.hostname or start.hostname != end.hostname or end.username or end.password:
            return False
        if start.scheme == end.scheme:
            default = 443 if start.scheme == 'https' else 80
            return (start.port or default) == (end.port or default)
        return (start.scheme, end.scheme) == ('http', 'https') and start.port in (None, 80) and end.port in (None, 443)
    except (TypeError, ValueError, AttributeError):
        return False


def site_outcome(payload, expected=None):
    code = payload.get('http_status')
    latency = payload.get('response_ms')
    detail = f'HTTP {code}' if type(code) is int else ''
    if detail and not _same_site_entry(payload['url'], payload.get('final_url', '')):
        return 'partial', f'收到 {detail}；最终入口不同或未知，不能判定原入口通过', latency
    if payload.get('body_error') or payload.get('body_truncated') or payload.get('body_warning'):
        return 'partial', f'{detail}；正文未完整验证'.lstrip('；'), latency
    if expected is not None and detail and payload.get('reachable') is True:
        if payload['url'] != payload.get('final_url'):
            return 'partial', f'跳转后收到 {detail}；不能核对原端点的状态约定', latency
        return ('passed' if code == expected else 'abnormal', f'{detail}；预期 HTTP {expected}', latency)
    if payload.get('reachable') is True and type(code) is int and 200 <= code < 300:
        observation = '入口返回成功响应' if payload['url'] == payload.get('final_url') else '跳转后收到成功响应'
        return 'passed', f'{detail}；{observation}', latency
    if detail:
        if code == 404:
            return 'partial', '网站有响应，但这个地址没有返回页面（HTTP 404）', latency
        return 'abnormal' if 500 <= code < 600 else 'partial', detail + '；不能据此判断整站故障', latency
    layers = {'dns': 'DNS 解析失败', 'tcp': '连接失败', 'tls': 'TLS 校验或握手未通过'}
    layer = payload.get('failure_layer')
    return ('abnormal' if layer in layers else 'partial', layers.get(layer, '未取得可判定的响应'), latency)


def network_rows(payload, evidence_id):
    interfaces = [row for row in payload['interfaces'] if isinstance(row, dict)]
    values = [
        ('网卡 / IP', [f"{row.get('adapter', '')} {' / '.join(map(str, row.get('addresses') or []))}".strip() for row in interfaces]),
        ('默认网关配置', [str(item) for row in interfaces for item in (row.get('gateways') or [])]),
        ('DNS 服务器配置', [str(item) for row in interfaces for item in (row.get('dns_servers') or [])]),
        ('采集器账号的手动代理', ['开启' if payload['proxy_enabled'] else '关闭'] if type(payload.get('proxy_enabled')) is bool else []),
    ]
    return [{'label': label, 'status': 'observed' if any(items) else 'partial',
             'result': redact('、'.join(dict.fromkeys(filter(None, items))) or '未取得配置'),
             'evidence_id': evidence_id} for label, items in values]


def dependency_rows(payload, evidence_id):
    name = payload['dependency']
    try:
        ipaddress.ip_address(payload.get('host'))
        literal_ip = True
    except ValueError:
        literal_ip = False
    dns = payload.get('dns')
    resolved = isinstance(dns, list) and bool(dns)
    tcp = payload.get('tcp')
    response = payload.get('http')
    response = response if isinstance(response, dict) else {}
    code = response.get('status')
    https = type(code) is int and str(response.get('url', '')).startswith('https://')
    checks = [
        ('系统 DNS 解析', 'passed' if resolved else 'abnormal' if payload.get('dns_error') else 'partial',
         '解析得到地址' if resolved else '解析未成功' if payload.get('dns_error') else '未取得解析结果', dns if resolved else payload.get('dns_error')),
        ('目标 TCP 连接', 'passed' if tcp == 'ok' else 'abnormal' if tcp == 'failed' else 'partial',
         '连接建立' if tcp == 'ok' else '连接未建立' if tcp == 'failed' else '未取得连接结果', tcp),
        ('目标 HTTPS 入口', 'passed' if https and 200 <= code < 300 else 'abnormal' if https and 500 <= code < 600 else 'partial',
         f'HTTP {code}' if https else '未取得该入口的 HTTPS 响应', code if https else None),
    ]
    if literal_ip:
        checks[0] = ('系统 DNS 解析', 'partial', '目标使用 IP 地址，未验证域名解析', None)
    return [{'label': redact(f'{label}：{name}'), 'status': status, 'result': result,
             'evidence_id': evidence_id, **({'quote': json.dumps(redact(value), ensure_ascii=False)} if value is not None else {})}
            for label, status, result, value in checks]


def quick_report(request, rows, *, stop_reason=None):
    site = request['kind'] == 'site'
    status = rows[0]['status'] if rows else 'partial'
    title = ('站点入口可访问' if status == 'passed' else '站点入口检查发现异常' if status == 'abnormal'
             else '站点入口检查未能确认通过') if site else (
        '登记目标的网络检查发现异常' if any(row['status'] == 'abnormal' for row in rows)
        else '登记目标的 HTTPS 入口可访问' if any(row['label'].startswith('目标 HTTPS 入口：') and row['status'] == 'passed' for row in rows)
        else '本机网络尚不能判定')
    limitations = (['这是诊断服务对这个网址的观测，不代表你设备上的访问结果。',
                    '未检查浏览器页面、控制台或网站后台日志，也未验证登录后功能。'] if site else
                   ['只检查已登记的采集目标，不代表浏览器所在电脑。', '配置快照不等于可达性验证；未直接探测默认网关或代理，单一目标不代表整个网络。'])
    missing_page = (site and rows and request.get('expected_http_status') is None
                    and rows[0].get('http_status') == 404)
    if missing_page:
        title = '这个网页找不到（HTTP 404）'
        limitations.append('网站有响应，不能据此判断整站或本机网络故障。')
    if site and request.get('expected_http_status') is not None and rows:
        title = ('入口符合本次指定的 HTTP 状态' if status == 'passed' else
                 '入口状态与本次指定值不符' if status == 'abnormal' and type(rows[0].get('http_status')) is int
                 else '尚不能确认入口符合指定状态')
        if len(rows) > 1 and rows[1]['status'] == 'passed':
            status = 'partial'
            title = '复核符合指定状态；撤回持续不符的判断'
        limitations.append('指定 HTTP 状态仅是本次核对标准，不代表整站或登录功能健康。')
    refs = [{'evidence_id': row['evidence_id'], 'quote': row['quote']} for row in rows if row.get('evidence_id') and row.get('quote')]
    diagnosis = {'version': 1, 'kind': 'healthy_within_scope' if site and status == 'passed' and 'expected_http_status' not in request else 'unlocated',
                 'scope': redact(request['target']), 'conclusion': title, 'quick_checks': rows,
                 'evidence': refs, 'limitations': limitations, 'alternatives': [],
                 'stop_reason': stop_reason or '已完成本次有限检查；不扩展为根因调查。'}
    if missing_page:
        diagnosis['quick_advice'] = '先核对网址是否拼写正确，或从网站首页重新找这个页面。'
    elif site and status != 'passed':
        diagnosis['quick_advice'] = '如果你在浏览器里也打不开，请提供浏览器上显示的错误。'
    elif not site and not any(row['label'].startswith('目标 HTTPS 入口：') and row['status'] == 'passed' for row in rows):
        diagnosis['quick_advice'] = '如果某个网址或服务打不开，请提供具体地址。'
    lines = [f'# {title}', '', '| 检查项 | 结果 | 耗时 |', '| --- | --- | --- |']
    def cell(value):
        return str(value).replace('|', '｜').replace('\n', ' ').replace('\r', '')
    for row in rows:
        elapsed = row.get('elapsed_ms')
        evidence = f" [{row['evidence_id']}]" if row.get('evidence_id') else ''
        lines.append(f"| {cell(row['label'])} | {cell(row['result'])}{evidence} | {elapsed if elapsed is not None else '—'}{' ms' if elapsed is not None else ''} |")
    lines.extend(['', *limitations])
    if stop_reason:
        lines.extend(['', stop_reason])
    if diagnosis.get('quick_advice'):
        lines.extend(['', diagnosis['quick_advice']])
    return {'plan': [], 'diagnosis': diagnosis, 'response': '\n'.join(lines)}
