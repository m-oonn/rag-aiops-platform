"""云 API 只读采集的离线单测（阿里云签名、字段映射、错误码、降级）。"""

import base64
import hashlib
import hmac

from src.agent.aiops.collectors import cloud
from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs


def _enable(monkeypatch, **overrides):
    monkeypatch.setattr(cloud.settings, "CLOUD_EVIDENCE_ENABLED", True)
    monkeypatch.setattr(cloud.settings, "CLOUD_PROVIDER", "aliyun")
    monkeypatch.setattr(cloud.settings, "CLOUD_REGION", "cn-hangzhou")
    monkeypatch.setattr(cloud.settings, "CLOUD_ACCESS_KEY_ID", "test-ak")
    monkeypatch.setattr(cloud.settings, "CLOUD_ACCESS_KEY_SECRET", "test-sk")
    monkeypatch.setattr(cloud.settings, "CLOUD_INSTANCE_IDS", "i-1")
    monkeypatch.setattr(cloud.settings, "CLOUD_QUOTA_PRODUCT_CODES", "ecs")
    monkeypatch.setattr(cloud.settings, "CLOUD_KMS_KEY_IDS", "key-1")
    for key, value in overrides.items():
        monkeypatch.setattr(cloud.settings, key, value)


def _fake_calls(responses):
    calls = []

    def fake(action, version, endpoint_key, params):
        calls.append((action, version, endpoint_key, params))
        return responses.get(action, ({}, None))

    return fake, calls


def test_signature_matches_rpc_canonical_form():
    params = cloud._signed_params(
        "DescribeDisks", "2014-05-26", {"InstanceId": "i-1"},
        access_key_id="ak", access_key_secret="sk", region="cn-hangzhou",
        nonce="nonce-1", timestamp="2026-12-11T00:00:00Z")
    signed = {key: value for key, value in params.items() if key != "Signature"}
    canonical = cloud._canonical_query(signed)
    expected = base64.b64encode(hmac.new(
        b"sk&", ("GET&%2F&" + cloud._percent_encode(canonical)).encode("utf-8"),
        hashlib.sha1).digest()).decode("ascii")
    assert params["Signature"] == expected
    assert "Signature=" not in canonical


def test_cloud_fields_map_to_rules(monkeypatch):
    _enable(monkeypatch)
    responses = {
        "DescribeDisks": ({"Disks": {"Disk": [{"Status": "Attaching"}]}}, None),
        "ListProductQuotas": ({"Quotas": [{"TotalQuota": 100, "TotalUsage": 100}]}, None),
        "LookupEvents": ({"Events": [{"EventName": "AttachPolicyToUser"}]}, None),
        "DescribeKey": ({"KeyMetadata": {"KeyId": "key-1"}}, None),
    }
    fake, calls = _fake_calls(responses)
    monkeypatch.setattr(cloud, "_aliyun_call", fake)
    values, notes = cloud.collect_cloud()

    assert notes == []
    assert values["x.volume.status"] == "attaching"
    assert values["x.volume.attach_ok"] is False
    assert values["x.quota.exceeded"] is True
    assert values["x.quota.used_ratio"] == 1.0
    assert values["x.iam.policy_changed"] is True
    assert values["x.kms.call_ok"] is True
    assert {call[0] for call in calls} == {"DescribeDisks", "ListProductQuotas",
                                           "LookupEvents", "DescribeKey"}

    snapshot = build_snapshot(metrics=values,
                              texts=[("ev-log", "decrypt failed: KMS error")])
    ids = {finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings}
    assert "C04" in ids
    assert snapshot.get("x.quota.exceeded").source == "cloud"


def test_kms_failure_with_crypto_log_hits_c09(monkeypatch):
    _enable(monkeypatch)
    responses = {
        "DescribeDisks": ({"Disks": {"Disk": []}}, None),
        "ListProductQuotas": ({"Quotas": []}, None),
        "LookupEvents": ({"Events": []}, None),
        "DescribeKey": (None, {"status": None, "code": "InternalError",
                               "message": "kms unavailable"}),
    }
    fake, _ = _fake_calls(responses)
    monkeypatch.setattr(cloud, "_aliyun_call", fake)
    values, _ = cloud.collect_cloud()

    assert values["x.kms.call_ok"] is False
    snapshot = build_snapshot(metrics=values,
                              texts=[("ev-log", "decrypt failed: KMS error")])
    assert "C09" in {f.fault_type_id for f in diagnose(snapshot, load_packs()).findings}


def test_throttling_maps_to_cloud_api_429_and_c07(monkeypatch):
    _enable(monkeypatch)
    error = {"status": 429, "code": "Throttling.User", "message": "request rate too high"}
    responses = {action: (None, error) for action in
                 ("DescribeDisks", "ListProductQuotas", "LookupEvents", "DescribeKey")}
    fake, _ = _fake_calls(responses)
    monkeypatch.setattr(cloud, "_aliyun_call", fake)
    values, notes = cloud.collect_cloud()

    assert values["x.cloud_api.status"] == 429
    assert values["x.cloud_api.err"] == "Throttling.User"
    assert notes
    snapshot = build_snapshot(metrics=values)
    assert "C07" in {f.fault_type_id for f in diagnose(snapshot, load_packs()).findings}


def test_iam_change_requires_multiple_forbidden(monkeypatch):
    _enable(monkeypatch)
    forbidden = {"status": 403, "code": "AccessDenied", "message": "denied"}
    responses = {
        "DescribeDisks": (None, forbidden),
        "ListProductQuotas": (None, forbidden),
        "LookupEvents": ({"Events": [{"EventName": "UpdatePolicy"}]}, None),
        "DescribeKey": ({"KeyMetadata": {}}, None),
    }
    fake, _ = _fake_calls(responses)
    monkeypatch.setattr(cloud, "_aliyun_call", fake)
    values, _ = cloud.collect_cloud()
    assert values["x.iam.policy_changed"] is True
    assert values["x.cloud_api.forbidden_count"] == 2.0
    snapshot = build_snapshot(metrics=values)
    assert "C08" in {f.fault_type_id for f in diagnose(snapshot, load_packs()).findings}

    single = dict(responses)
    single["ListProductQuotas"] = ({"Quotas": []}, None)
    fake, _ = _fake_calls(single)
    monkeypatch.setattr(cloud, "_aliyun_call", fake)
    values, _ = cloud.collect_cloud()
    assert values["x.cloud_api.forbidden_count"] == 1.0
    snapshot = build_snapshot(metrics=values)
    assert "C08" not in {f.fault_type_id for f in diagnose(snapshot, load_packs()).findings}


def test_missing_credentials_degrades_to_unknown(monkeypatch):
    _enable(monkeypatch, CLOUD_ACCESS_KEY_ID="", CLOUD_ACCESS_KEY_SECRET="")
    values, notes = cloud.collect_cloud()
    assert values == {}
    assert any("AccessKey" in note for note in notes)


def test_disabled_by_default():
    from src.settings import Settings

    assert Settings().CLOUD_EVIDENCE_ENABLED is False
