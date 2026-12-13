"""探测目标类型登记（S01）：p.http.target_kind 由配置登记决定，不从状态码猜。"""

import json

from src.agent.aiops.fault_rules import build_snapshot, diagnose, load_packs
from src.settings import settings


def _ids(texts):
    snapshot = build_snapshot(texts=texts)
    return {finding.fault_type_id for finding in diagnose(snapshot, load_packs()).findings}


def _probe_text(url, status, elapsed=12):
    return json.dumps({"url": url, "http_status": status, "response_ms": elapsed,
                       "data_source": "probe_target"})


def test_object_store_5xx_hits_s01(monkeypatch):
    monkeypatch.setattr(settings, "PROBE_TARGET_KINDS",
                        json.dumps({"127.0.0.1:18999": "object_store"}))
    texts = [("ev-1", _probe_text("http://127.0.0.1:18999/", 503))]
    snapshot = build_snapshot(texts=texts)
    assert snapshot.get("p.http.target_kind").value == "object_store"
    assert "S01" in _ids(texts)


def test_object_store_4xx_does_not_hit_s01(monkeypatch):
    monkeypatch.setattr(settings, "PROBE_TARGET_KINDS",
                        json.dumps({"127.0.0.1:18999": "object_store"}))
    texts = [("ev-1", _probe_text("http://127.0.0.1:18999/", 403))]
    assert "S01" not in _ids(texts)


def test_unregistered_target_stays_unknown(monkeypatch):
    monkeypatch.setattr(settings, "PROBE_TARGET_KINDS", "{}")
    texts = [("ev-1", _probe_text("http://127.0.0.1:18999/", 503))]
    snapshot = build_snapshot(texts=texts)
    assert snapshot.get("p.http.target_kind") is None
    assert "S01" not in _ids(texts)


def test_url_prefix_registration_matches(monkeypatch):
    monkeypatch.setattr(settings, "PROBE_TARGET_KINDS",
                        json.dumps({"http://127.0.0.1:18999": "object_store"}))
    snapshot = build_snapshot(texts=[("ev-1", _probe_text("http://127.0.0.1:18999/a/b", 502))])
    assert snapshot.get("p.http.target_kind").value == "object_store"
