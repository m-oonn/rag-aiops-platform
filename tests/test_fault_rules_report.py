"""规则命中进入用户报告正文的接线测试。"""

import pytest

from src.agent.aiops.fault_rules import integration


def _state_with_log(text: str) -> dict:
    return {"raw_evidence": [("search_log", text)]}


def test_hits_are_appended_to_report():
    report = "# 诊断结果\n\n一切正常。"
    result = integration.append_fault_section(
        report, _state_with_log("java.lang.OutOfMemoryError: Java heap space"))
    assert result.startswith(report)
    assert "## 故障类型定位" in result
    assert "O02" in result


def test_no_hits_leave_report_untouched():
    report = "# 诊断结果\n\n一切正常。"
    result = integration.append_fault_section(
        report, _state_with_log("2026-12-11 INFO request completed status=200"))
    assert result == report


def test_section_is_not_duplicated():
    report = "# 诊断结果\n\n## 故障类型定位\n已有内容"
    assert integration.append_fault_section(report, _state_with_log("OutOfMemoryError")) == report


def test_empty_report_is_returned_as_is():
    assert integration.append_fault_section("", {}) == ""


def test_existing_diagnosis_localization_is_reused(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("已算好的定位不应重复计算")

    monkeypatch.setattr(integration, "fault_localization", boom)
    state = {
        "diagnosis": {"fault_localization": {
            "summary": "## 故障类型定位\n- **K04 OOMKilled**（D 级，主定位）——容器被杀",
            "findings": [{"fault_type_id": "K04"}],
        }},
        "raw_evidence": [],
    }
    result = integration.append_fault_section("# 诊断结果", state)
    assert "K04 OOMKilled" in result


def test_localization_failure_keeps_report(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("采集异常")

    monkeypatch.setattr(integration, "fault_localization", boom)
    report = "# 诊断结果\n\n结论"
    assert integration.append_fault_section(report, {"raw_evidence": []}) == report
