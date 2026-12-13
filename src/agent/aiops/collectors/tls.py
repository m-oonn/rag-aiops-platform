"""TLS 证书采集：校验结果与到期天数。

只做 TLS 握手与证书读取，不发送业务请求。验签使用系统 CA 库：
- 验签通过：verify_ok=true，并给出到期天数；
- 验签失败：verify_ok=false，记录错误类型；同时用不验签方式读取到期天数，
  便于区分"过期"与"不受信（自签/链不完整）"。
"""

from __future__ import annotations

import socket
import ssl
from datetime import datetime, timezone
from typing import Any

TLS_TIMEOUT = 5.0


def _connect(host: str, port: int, context: ssl.SSLContext, timeout: float):
    raw = socket.create_connection((host, port), timeout=timeout)
    return context.wrap_socket(raw, server_hostname=host)


def _parse_not_after(value: str) -> datetime | None:
    try:
        return datetime.fromtimestamp(ssl.cert_time_to_seconds(value), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def _days_to_expiry(cert: dict) -> float | None:
    not_after = _parse_not_after(cert.get("notAfter", ""))
    if not_after is None:
        return None
    return (not_after - datetime.now(timezone.utc)).total_seconds() / 86400.0


def _days_from_der(der: bytes | None) -> float | None:
    """不验签模式下 getpeercert() 返回空字典，改用 DER 解析到期时间。"""
    if not der:
        return None
    try:
        from cryptography import x509
    except ImportError:
        return None
    try:
        certificate = x509.load_der_x509_certificate(der)
    except ValueError:
        return None
    not_after = getattr(certificate, "not_valid_after_utc", None)
    if not_after is None:
        not_after = certificate.not_valid_after.replace(tzinfo=timezone.utc)
    return (not_after - datetime.now(timezone.utc)).total_seconds() / 86400.0


def collect_tls(host: str, port: int = 443, timeout: float = TLS_TIMEOUT) -> tuple[dict[str, Any], list[str]]:
    """返回 (字段, 说明)。字段名与规则包 p.tls.* 对齐。"""
    values: dict[str, Any] = {}
    notes: list[str] = []
    verified = ssl.create_default_context()
    try:
        with _connect(host, port, verified, timeout) as tls_socket:
            cert = tls_socket.getpeercert() or {}
        values["p.tls.verify_ok"] = True
        days = _days_to_expiry(cert)
        if days is not None:
            values["p.tls.days_to_expiry"] = days
        return values, notes
    except ssl.SSLCertVerificationError as exc:
        values["p.tls.verify_ok"] = False
        reason = (getattr(exc, "verify_message", "") or str(exc)
                  or getattr(exc, "reason", "") or "certificate verify failed")
        values["p.tls.err"] = reason
    except (ssl.SSLError, OSError) as exc:
        return {}, [f"TLS 握手失败({host}:{port}): {exc}"]

    # 验签失败时再读一次证书，拿到到期天数用于区分"过期"与"不受信"
    permissive = ssl._create_unverified_context()
    try:
        with _connect(host, port, permissive, timeout) as tls_socket:
            der = tls_socket.getpeercert(binary_form=True)
        days = _days_from_der(der)
        if days is not None:
            values["p.tls.days_to_expiry"] = days
    except (ssl.SSLError, OSError) as exc:
        notes.append(f"TLS 证书读取失败({host}:{port}): {exc}")
    return values, notes


def tls_targets(spec: str) -> list[tuple[str, int]]:
    """解析 "host:port,host2" 形式的配置，非法项跳过并交由调用方记录。"""
    targets: list[tuple[str, int]] = []
    for item in (spec or "").split(","):
        item = item.strip()
        if not item:
            continue
        host, _, port = item.partition(":")
        try:
            targets.append((host, int(port or 443)))
        except ValueError:
            continue
    return targets
