"""场景夹具（ablation_scenario.json）的取数契约测试。"""
import json
from datetime import datetime, timedelta

from mcp_servers import scenario_fixture as fixture


def _write_scenario(tmp_path, monkeypatch, service="blind-svc"):
    data = {
        "scenario": {
            "service": service,
            "logs": [
                {"level": "INFO", "message": "heartbeat ok", "timestamp": "2026-12-11 11:00:00"},
                {"level": "ERROR", "message": "connection refused to db", "timestamp": "2026-12-11 11:01:00"},
            ],
            "metrics": {"cpu": "rising", "mem": "normal"},
            "kb": [],
        },
        "ground_truth": "网络/连通性问题",
        "seed": 1,
        "difficulty": 1,
        "root": "net",
    }
    path = tmp_path / "scenario.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("AIOPS_SCENARIO_FILE", str(path))
    return data


def test_match_service_is_exact(tmp_path, monkeypatch):
    _write_scenario(tmp_path, monkeypatch)
    assert fixture.match_service("blind-svc") is not None
    # 不能污染真实服务名
    assert fixture.match_service("payment-service") is None
    assert fixture.match_service("") is None


def test_scenario_active_tracks_scenario_file(tmp_path, monkeypatch):
    _write_scenario(tmp_path, monkeypatch)
    assert fixture.scenario_active()
    monkeypatch.setenv("AIOPS_SCENARIO_FILE", str(tmp_path / "missing.json"))
    assert not fixture.scenario_active()


def test_scenario_logs_filter_level_and_normalize_timestamp(tmp_path, monkeypatch):
    _write_scenario(tmp_path, monkeypatch)
    data = fixture.match_service("blind-svc")

    errors = fixture.scenario_logs(data, "level:ERROR", 10)
    assert len(errors) == 1
    assert errors[0]["level"] == "ERROR"
    assert errors[0]["timestamp"].endswith("Z")

    all_logs = fixture.scenario_logs(data, None, 10)
    assert len(all_logs) == 2


def test_scenario_logs_keeps_every_requested_level(tmp_path, monkeypatch):
    data = _write_scenario(tmp_path, monkeypatch)
    data["scenario"]["logs"].append({
        "level": "WARN", "message": "endpoint latency climbing",
        "timestamp": "2026-12-11 11:02:00",
    })

    rows = fixture.scenario_logs(data, "level:ERROR OR level:WARN", 10)
    assert {row["level"] for row in rows} == {"ERROR", "WARN"}


def test_scenario_metric_result_returns_points_and_fixture_source(tmp_path, monkeypatch):
    _write_scenario(tmp_path, monkeypatch)
    data = fixture.match_service("blind-svc")
    end = datetime.now()
    result = fixture.metric_result(
        data, "blind-svc", "cpu", end - timedelta(hours=1), end, 1,
        "cpu_usage_percent", "1m", 80.0,
    )

    assert result["data_source"] == "scenario_fixture"
    assert result["data_points"]
    assert result["statistics"]["count"] == len(result["data_points"])
    # rising 曲线应触发 CPU 告警，并给出规则裁判可命中的自然语言摘要
    assert result["alert_info"]["triggered"] is True
    assert "使用率高" in result["summary"]


def test_missing_file_returns_none(tmp_path, monkeypatch):
    monkeypatch.setenv("AIOPS_SCENARIO_FILE", str(tmp_path / "not-exists.json"))
    assert fixture.load_scenario() is None
    assert fixture.match_service("blind-svc") is None
