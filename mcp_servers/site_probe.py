"""网站/服务真实探测引擎(纯标准库,无 MCP / 框架依赖)。

把"页面级 / 端口级 / 服务级 / 接口级"四层**真实**探测收敛到一个可复用模块:
  - probe_website(url, timeout_s)        页面可达性(真实 HTTP GET,含状态码/耗时/标题)
  - summarize_probe(url, result)         把探测结果转成一句人话结论
  - deep_check(base_url, home, timeout)  首页同源子资源逐个真实探测,汇总问题清单
  - tcp_connect(host, port, timeout_s)   端口监听探测(真实 TCP 连接)
  - probe_http_api(url, ...)             通用业务接口探测(方法/请求体/自定义头)
  - classify_network_error(e)            网络错误分层(dns / tcp / tls / unknown)

两个消费方共用同一套判定口径,避免"Agent 看到的"和"命令行看到的"不一致:
  - mcp_servers/monitor_server.py: 包成 MCP 工具暴露给运维 Agent;
  - scripts/probes/probe_site.py:         命令行直接探测,给人和脚本用。

关键纪律(实测踩坑沉淀):
  - 默认**绕过系统代理直连**:诊断工具必须反映"网站本身是否可达",走代理时代理的
    502/超时会被误判成网站故障(本机曾踩坑:example.com 经代理返回 502 误报)。
    需要经代理时设环境变量 WEBSITE_CHECK_USE_PROXY=1。
  - 把"连接被拒绝(端口无监听→服务没起)"与"连接超时(网络层不可达)"严格分开,
    超时**不能**据此判断服务是否启动。
"""

import json
import math
import os
import re
import socket
import time
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple
from urllib import error as urlerror
from urllib import request as urlrequest
from urllib.parse import urlsplit

HTTP_STATUS_TEXT: Dict[int, str] = {
    200: "正常", 204: "正常(无内容)", 301: "永久重定向", 302: "临时重定向",
    307: "临时重定向", 308: "永久重定向", 400: "错误请求", 401: "未授权",
    403: "禁止访问", 404: "页面不存在", 405: "方法不允许", 408: "请求超时",
    410: "已删除", 429: "请求过于频繁", 500: "服务器内部错误",
    502: "网关错误", 503: "服务不可用", 504: "网关超时",
}

DEFAULT_HEALTH_PATHS: Tuple[str, ...] = ("/health", "/healthz", "/ready", "/api/health", "/status")

PORT_HINTS: Dict[str, str] = {
    "open": "端口有进程监听(服务在运行)",
    "refused": "端口无监听: 该端口上的服务未启动或已退出",
    "timeout": "连接超时: 主机不可达或被防火墙丢弃, 无法判断服务是否启动",
}

_USER_AGENT = "AIOps-Agent/1.0 (+health check)"


def _build_opener(*, follow_redirects: bool = True) -> Any:
    """默认绕过系统代理直连;WEBSITE_CHECK_USE_PROXY=1 时走系统代理。"""
    handlers = [] if follow_redirects else [_NoApiRedirect()]
    if os.environ.get("WEBSITE_CHECK_USE_PROXY") != "1":
        handlers.append(urlrequest.ProxyHandler({}))
    return urlrequest.build_opener(*handlers)


class _NoApiRedirect(urlrequest.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # 业务和健康探测必须保留原端点响应，避免 POST 被改为 GET 或落到登录页。
        return None


def classify_network_error(e: Exception) -> Tuple[str, str, str]:
    """把网络异常分类成 (错误类型, 人话提示, 失败层)。

    失败层(failure_layer): dns / tcp / tls / unknown。
    关键: 把"连接被拒绝"(端口无监听→服务没起)与"连接超时"(网络层不可达)分开,
    避免把"网络不通"误判成"服务未启动", 也避免反过来。
    """
    if isinstance(e, urlerror.URLError):
        inner = getattr(e, "reason", None)
    else:
        inner = e
    detail = str(inner) if inner else str(e)
    if isinstance(inner, socket.gaierror):
        return "DNS 解析失败", "域名不存在或解析服务不可达", "dns"
    dl = detail.lower()
    if "certificate" in dl or "ssl" in dl:
        return "TLS 证书校验失败", "HTTPS 证书无效或过期", "tls"
    if "name or service not known" in dl or "getaddrinfo" in dl or "解析" in detail:
        return "DNS 解析失败", "域名不存在或解析服务不可达", "dns"
    if "refused" in dl or "拒绝" in detail or "10061" in dl:
        return "连接被拒绝", "端口无监听: 该端口上的服务未启动或已退出", "tcp"
    if "timed out" in dl or "timeout" in dl or "超时" in detail:
        return "连接超时", "网络层不可达: 主机不可达或被防火墙丢弃, 或服务无响应——不能据此判断服务是否启动", "tcp"
    return f"网络错误({detail})", "", "unknown"


def _normalize_url(url: str) -> str:
    if not isinstance(url, str) or not url.strip() or re.search(r"\s", url):
        raise ValueError("网址不能为空或包含空白字符，请纠正后重试")
    if re.match(r"^[a-z][a-z0-9+.-]*://", url, re.I) and not re.match(r"^https?://", url, re.I):
        raise ValueError("仅支持HTTP/HTTPS网址，请纠正后重试")
    if not re.match(r"^https?://", url, re.IGNORECASE):
        url = "https://" + url
    parsed = urlsplit(url)
    if not parsed.hostname or (parsed.port is not None and not 1 <= parsed.port <= 65535):
        raise ValueError("网址须包含有效主机和1–65535端口，请纠正后重试")
    return url


def _validate_http_probe(url, timeout_s):
    url = _normalize_url(url)
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError("超时秒数须为有限正数，请纠正后重试")
    return url


def _invalid_http_probe(exc):
    return {"reachable": False, "http_status": None, "response_ms": 0,
            "data_source": "unavailable", "failure_layer": "validation",
            "error_type": "探测参数无效", "error": str(exc),
            "error_hint": f"{exc}；本次未发送请求"}


def _read_response_text(response: Any, limit: int) -> Tuple[str, dict]:
    try:
        raw = response.read(limit + 1)
    except Exception as exc:
        return "", {"body_error": f"正文读取失败，可重试：{type(exc).__name__}: {str(exc)[:100]}"}
    scope = {"body_truncated": len(raw) > limit, "body_bytes_read": min(len(raw), limit),
             "body_limit_bytes": limit}
    raw = raw[:limit]
    charset = response.headers.get_content_charset() or "utf-8"
    try:
        return raw.decode(charset), scope
    except UnicodeDecodeError:
        return raw.decode(charset, errors="replace"), {**scope, "body_warning": "正文解码不完整"}
    except LookupError:
        return raw.decode("utf-8", errors="replace"), {**scope, "body_warning": "未知字符集，已按UTF-8读取正文"}


def probe_website(url: str, timeout_s: float = 10.0) -> Dict[str, Any]:
    """真实发起一次 HTTP GET 探测,返回结构化的探测结果(不含判断,只给事实)。"""
    try:
        url = _validate_http_probe(url, timeout_s)
    except (ValueError, TypeError) as exc:
        return _invalid_http_probe(exc)
    req = urlrequest.Request(url, headers={
        "User-Agent": _USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    })
    opener = _build_opener()
    started = time.time()
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            status = getattr(resp, "status", None) or resp.getcode()
            text, body_status = _read_response_text(resp, 65536)
            elapsed_ms = int((time.time() - started) * 1000)
            m = re.search(r"<title[^>]*>(.*?)</title>", text, re.IGNORECASE | re.DOTALL)
            title = re.sub(r"\s+", " ", m.group(1)).strip() if m else ""
            return {
                "reachable": True,
                "final_url": resp.geturl(),
                "http_status": int(status),
                "http_reason": HTTP_STATUS_TEXT.get(int(status), ""),
                "response_ms": elapsed_ms,
                "server": resp.headers.get("Server", ""),
                "title": title[:80],
                "failure_layer": "body" if body_status.get("body_error") else None,
                **body_status,
            }
    except urlerror.HTTPError as e:
        elapsed_ms = int((time.time() - started) * 1000)
        try:
            return {
                "reachable": True,
                "final_url": e.url,
                "http_status": e.code,
                "http_reason": HTTP_STATUS_TEXT.get(e.code, ""),
                "response_ms": elapsed_ms,
                "server": (e.headers.get("Server", "") if e.headers else ""),
                "title": "",
                "failure_layer": "http",
            }
        finally:
            e.close()
    except Exception as e:
        elapsed_ms = int((time.time() - started) * 1000)
        reason, hint, layer = classify_network_error(e)
        return {
            "reachable": False,
            "final_url": url,
            "http_status": None,
            "response_ms": elapsed_ms,
            "error_type": reason,
            "error_hint": hint,
            "failure_layer": layer,
            "error": str(e)[:200],
        }


def summarize_probe(url: str, r: Dict[str, Any]) -> str:
    """把探测结果转成一句人话结论,供报告/CLI 引用。"""
    if not r.get("reachable"):
        hint = f"（{r['error_hint']}）" if r.get("error_hint") else ""
        return f"网站不可访问:{r.get('error_type', '未知错误')}{hint},耗时 {r['response_ms']} ms。"
    code = r.get("http_status")
    ms = r.get("response_ms")
    if r.get("body_error"):
        return f"网站已响应:HTTP {code}，{r['body_error']}，尚不能确认页面完整可用。"
    if r.get("body_truncated"):
        return f"网站已响应:HTTP {code}，仅采集前 {r['body_bytes_read']} 字节正文；其余内容未核查。"
    if code and 200 <= int(code) < 300:
        slow = ",响应偏慢,建议关注" if ms and ms > 3000 else ""
        return f"网站正常:HTTP {code},响应 {ms} ms{slow}。"
    if code and 300 <= int(code) < 400:
        return f"页面重定向:HTTP {code},最终地址 {r.get('final_url')}。"
    reason = r.get("http_reason") or ""
    return f"网站可访问但返回异常状态:HTTP {code} {reason},耗时 {ms} ms。"


def deep_check(base_url: str, home: Dict[str, Any], timeout_s: float = 10.0) -> Tuple[List[dict], List[dict]]:
    """深度检查:取首页 HTML → 抽取同源资源 → 逐个真实探测 → 汇总问题清单。

    只探测**同源**资源(图片/链接/脚本),避免把外部站点(如 CDN)的问题误报成本站问题。
    """
    from urllib.parse import urljoin, urlparse

    issues: List[dict] = []
    sub_checks: List[dict] = []
    page_url = home.get("final_url") or _normalize_url(base_url)

    def resource_key(url):
        parsed = urlparse(url)
        if parsed.scheme.lower() not in {"http", "https"} or parsed.username is not None:
            return None
        origin = (parsed.scheme.lower(), parsed.hostname,
                  parsed.port or (443 if parsed.scheme.lower() == "https" else 80))
        return origin, parsed.path or "/", parsed.query

    try:
        req = urlrequest.Request(page_url,
                                 headers={"User-Agent": _USER_AGENT})
        with _build_opener().open(req, timeout=timeout_s) as resp:
            html, body_status = _read_response_text(resp, 262144)
            if body_status.get("body_error"):
                raise ValueError(body_status["body_error"])
            final_url = resp.geturl()
            if isinstance(final_url, str) and final_url:
                page_url = final_url
    except Exception as e:
        issues.append({"url": base_url, "kind": "页面读取失败", "severity": "严重",
                       "detail": f"{type(e).__name__}: {str(e)[:80]}",
                       "suggestion": "确认首页可访问后再做深度检查"})
        return sub_checks, issues

    page_key = resource_key(page_url)
    if body_status.get("body_truncated"):
        issues.append({"url": page_url, "kind": "页面采集范围有限", "severity": "提示",
                       "detail": "仅分析前262144字节HTML，后续引用资源未核查",
                       "suggestion": "对未采集部分的关键资源单独检查"})

    resources: List[str] = []
    seen = set()
    class ResourceParser(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.links = []
            self.base = None

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == "base" and self.base is None and attrs.get("href"):
                self.base = urljoin(page_url, attrs["href"])
            attribute = {"img": "src", "script": "src", "link": "href", "a": "href"}.get(tag)
            if attribute and attrs.get(attribute):
                self.links.append(attrs[attribute])

    parser = ResourceParser()
    parser.feed(html)
    for m in parser.links:
        try:
            u = urlparse(urljoin(parser.base or page_url, m))._replace(fragment="").geturl()
            key = resource_key(u)
        except ValueError:
            continue
        if key is None or page_key is None or key[0] != page_key[0]:
            continue
        if key in seen or key == page_key:
            continue
        seen.add(key)
        resources.append(u)
    if len(resources) > 12:
        issues.append({"url": page_url, "kind": "资源采集范围有限", "severity": "提示",
                       "detail": f"发现{len(resources)}个同源资源，本次仅检查前12个",
                       "suggestion": "对其余关键资源单独检查"})

    for u in resources[:12]:
        r = probe_website(u, timeout_s)
        code = r.get("http_status")
        sub_checks.append({"url": u, "http_status": code,
                           "response_ms": r.get("response_ms"), "reachable": r.get("reachable"),
                           **{k: r[k] for k in ("body_error", "body_warning", "body_truncated",
                                               "body_bytes_read", "body_limit_bytes", "failure_layer") if k in r}})
        if not r.get("reachable"):
            issues.append({"url": u, "kind": "资源不可访问", "severity": "严重",
                           "detail": f"{r.get('error_type')}",
                           "suggestion": "确认该资源是否已部署 / 链接是否正确"})
        elif isinstance(code, int) and code >= 500:
            issues.append({"url": u, "kind": "服务端错误", "severity": "严重",
                           "detail": f"HTTP {code} {r.get('http_reason', '')}",
                           "suggestion": "查服务端日志定位该接口异常原因"})
        elif isinstance(code, int) and code >= 400:
            issues.append({"url": u, "kind": "资源错误", "severity": "中等",
                           "detail": f"HTTP {code} {r.get('http_reason', '')}",
                           "suggestion": "静态资源确认是否缺失;接口确认权限/参数"})
        elif r.get("body_error"):
            issues.append({"url": u, "kind": "资源读取不完整", "severity": "中等",
                           "detail": r["body_error"], "suggestion": "重试该资源并核对正文是否完整"})
        elif r.get("body_truncated"):
            issues.append({"url": u, "kind": "资源采集范围有限", "severity": "提示",
                           "detail": f"仅采集前{r['body_bytes_read']}字节正文",
                           "suggestion": "对未采集部分单独核查"})
        elif r.get("response_ms") and r["response_ms"] > 3000:
            issues.append({"url": u, "kind": "响应过慢", "severity": "中等",
                           "detail": f"{r['response_ms']} ms（>3s）",
                           "suggestion": "排查该接口/资源的性能瓶颈"})
    return sub_checks, issues


def parse_ports(ports: str) -> List[int]:
    """完整验证端口选择，拒绝部分执行并稳定去重。"""
    items = str(ports).split(",")
    if any(not re.fullmatch(r"[0-9]+", item.strip()) for item in items):
        raise ValueError("端口须为逗号分隔的整数，范围 1–65535；请纠正后重试。")
    values = [int(item.strip()) for item in items]
    if any(not 1 <= value <= 65535 for value in values):
        raise ValueError("端口范围须为 1–65535；请纠正后重试。")
    return list(dict.fromkeys(values))


def health_endpoint_state(result: dict) -> str:
    """区分健康声明、明确失败与只有HTTP可达性的未知结果。"""
    code = result.get("http_status")
    if isinstance(code, int) and code >= 500:
        return "unhealthy"
    if (not isinstance(code, int) or not 200 <= code < 300 or result.get("body_error")
            or result.get("body_truncated") or result.get("body_snippet_truncated")):
        return "unknown"
    text = str(result.get("body_snippet") or "").strip()
    if code == 204 and not text:
        return "healthy"
    if "html" in str(result.get("content_type") or "").lower() or text.startswith("<"):
        return "unknown"
    try:
        body = json.loads(text)
    except ValueError:
        body = None
    if isinstance(body, dict):
        status = str(body.get("status", "")).lower()
        if body.get("healthy") is False or status in {"down", "unhealthy", "fail", "failed", "error", "out_of_service"}:
            return "unhealthy"
        if body.get("healthy") is True or status in {"up", "healthy", "ok", "pass", "ready"}:
            return "healthy"
    elif text.lower() in {"ok", "up", "healthy", "pass", "ready"}:
        return "healthy"
    return "unknown"


def parse_probe_headers(raw: Optional[str]) -> Dict[str, str]:
    if not raw:
        return {}
    try:
        headers = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("请求头须为JSON对象，请纠正后重试；本次未发送请求。") from exc
    if not isinstance(headers, dict) or any(
        not isinstance(value, str) or not key.strip() or re.search(r"[\r\n]", key + value)
        for key, value in headers.items()
    ):
        raise ValueError("请求头须为名称和文本值组成的JSON对象，请纠正后重试；本次未发送请求。")
    return headers


def tcp_connect(host: str, port: int, timeout_s: float = 3.0) -> Dict[str, Any]:
    """对 host:port 做一次 TCP 连接探测,区分 开放 / 拒绝 / 超时。"""
    started = time.time()
    sock = None
    try:
        sock = socket.create_connection((host, int(port)), timeout=timeout_s)
        return {"port": int(port), "open": True, "status": "open",
                "latency_ms": int((time.time() - started) * 1000), "hint": PORT_HINTS["open"]}
    except socket.timeout:
        return {"port": int(port), "open": False, "status": "timeout",
                "latency_ms": int((time.time() - started) * 1000), "hint": PORT_HINTS["timeout"]}
    except ConnectionRefusedError:
        return {"port": int(port), "open": False, "status": "refused",
                "latency_ms": int((time.time() - started) * 1000), "hint": PORT_HINTS["refused"]}
    except OSError as e:
        dl = str(e).lower()
        if "refused" in dl or "10061" in dl:
            status = "refused"
        elif "timed out" in dl or "timeout" in dl:
            status = "timeout"
        else:
            status = "error"
        return {"port": int(port), "open": False, "status": status,
                "latency_ms": int((time.time() - started) * 1000),
                "hint": PORT_HINTS.get(status, f"连接失败: {str(e)[:80]}")}
    finally:
        if sock is not None:
            sock.close()


def probe_http_api(url: str, method: str = "GET", payload: Optional[str] = None,
                   timeout_s: float = 10.0,
                   headers: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """通用 HTTP 探测(支持方法/请求体/自定义头),返回状态码/耗时/响应体摘要。"""
    try:
        url = _validate_http_probe(url, timeout_s)
        if not isinstance(method, str) or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", method):
            raise ValueError("HTTP方法无效，请纠正后重试")
    except (ValueError, TypeError) as exc:
        return _invalid_http_probe(exc)
    hdrs = {"User-Agent": _USER_AGENT, "Accept": "application/json, text/plain, */*"}
    if headers:
        hdrs.update({str(k): str(v) for k, v in headers.items()})
    data = payload.encode("utf-8") if payload else None
    if data and not any(k.lower() == "content-type" for k in hdrs):
        hdrs["Content-Type"] = "application/json"
    req = urlrequest.Request(url, data=data, headers=hdrs, method=str(method).upper())
    opener = _build_opener(follow_redirects=False)
    started = time.time()

    try:
        with opener.open(req, timeout=timeout_s) as resp:
            text, body_status = _read_response_text(resp, 8192)
            return {"reachable": True, "http_status": int(resp.getcode()),
                    "content_type": resp.headers.get("Content-Type", ""),
                    "response_ms": int((time.time() - started) * 1000),
                    "body_snippet": re.sub(r"\s+", " ", text)[:300],
                    "body_snippet_truncated": bool(body_status.get("body_truncated") or len(re.sub(r"\s+", " ", text)) > 300),
                    "failure_layer": "body" if body_status.get("body_error") else None,
                    **body_status}
    except urlerror.HTTPError as e:
        try:
            text, body_status = _read_response_text(e, 8192)
        finally:
            e.close()
        return {"reachable": True, "http_status": int(e.code),
                "content_type": e.headers.get("Content-Type", "") if e.headers else "",
                "response_ms": int((time.time() - started) * 1000),
                "body_snippet": re.sub(r"\s+", " ", text)[:300], "failure_layer": "http",
                "body_snippet_truncated": bool(body_status.get("body_truncated") or len(re.sub(r"\s+", " ", text)) > 300),
                **({'redirect_location': e.headers.get('Location', '')} if 300 <= e.code < 400 else {}),
                **body_status}
    except Exception as e:
        reason, hint, layer = classify_network_error(e)
        return {"reachable": False, "http_status": None,
                "response_ms": int((time.time() - started) * 1000),
                "error_type": reason, "error_hint": hint, "failure_layer": layer,
                "error": str(e)[:200]}
