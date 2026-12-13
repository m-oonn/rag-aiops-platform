"""TLS 采集器单测：验签通过、验签失败、目标解析。"""

import datetime
import ssl
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from src.agent.aiops.collectors import tls as tls_module


class FakeSocket:
    def __init__(self, cert=None, der=None):
        self._cert = cert or {}
        self._der = der

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def getpeercert(self, binary_form=False):
        return self._der if binary_form else self._cert


def _self_signed_der(days: int = 1) -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.oid.NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=days))
            .sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.DER)


def test_tls_verified_certificate_returns_days_to_expiry():
    not_after = (datetime.datetime.now(datetime.timezone.utc)
                 + datetime.timedelta(days=10)).strftime("%b %d %H:%M:%S %Y GMT")
    with patch.object(tls_module, "_connect", return_value=FakeSocket({"notAfter": not_after})):
        values, notes = tls_module.collect_tls("example.com")
    assert notes == []
    assert values["p.tls.verify_ok"] is True
    assert 9.5 < values["p.tls.days_to_expiry"] < 10.5


def test_tls_verification_failure_reports_reason_and_expiry():
    def fake_connect(host, port, context, timeout):
        if context.verify_mode == ssl.CERT_NONE:
            return FakeSocket(der=_self_signed_der(days=2))
        raise ssl.SSLCertVerificationError(1, "certificate verify failed: self-signed certificate")

    with patch.object(tls_module, "_connect", side_effect=fake_connect):
        values, notes = tls_module.collect_tls("127.0.0.1", 18443)
    assert values["p.tls.verify_ok"] is False
    assert "self-signed" in values["p.tls.err"]
    assert 1.5 < values["p.tls.days_to_expiry"] < 2.5
    assert notes == []


def test_tls_targets_parser_keeps_hosts_and_defaults_port():
    assert tls_module.tls_targets("a.com:8443, b.com") == [("a.com", 8443), ("b.com", 443)]
    assert tls_module.tls_targets("") == []
