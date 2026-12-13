"""P0：本轮工具返回原文落盘后，规则命中才带可核对证据编号。

背景：raw_evidence 的第一项是计划步骤描述，不是证据编号；不落盘时
`_traceable_findings` 会把日志/变更类命中整体排除，结论永远升不上去。
"""

import json

from src.agent.aiops import run_store
from src.agent.aiops.fault_rules import integration

THREAD = "thread-tool-evidence"
LABEL = "search_log 近 15 分钟错误日志"


def _state(text: str) -> dict:
    return {"thread_id": THREAD, "user_id": None, "raw_evidence": [(LABEL, text)]}


def test_tool_output_is_persisted_and_traceable():
    text = json.dumps({"total": 1, "logs": ["write failed: No space left on device"]},
                      ensure_ascii=False)
    localization = integration.fault_localization(_state(text), {}, collect=False)
    finding = next(item for item in localization["findings"] if item["fault_type_id"] == "O03")
    refs = finding["evidence_ids"]
    assert refs and all(ref.startswith("ev-") for ref in refs)

    rows = run_store.list_evidence(THREAD, None)
    stored = {row["evidence_id"]: row for row in rows}
    assert set(refs) <= set(stored)
    assert stored[refs[0]]["kind"] == "collect:tool_output"

    raw = run_store.get_evidence(THREAD, refs[0], include_raw=True)
    assert "No space left on device" in json.dumps(raw["raw"], ensure_ascii=False)

    result = {"kind": "unlocated", "conclusion": "未定位根因",
              "fault_localization": localization}
    upgraded = integration.apply_rule_localization(result, stored)
    assert upgraded["kind"] == "localized_fault"


def test_persistence_is_deduplicated_within_thread():
    text = json.dumps({"total": 1, "logs": ["No space left on device"]}, ensure_ascii=False)
    integration.fault_localization(_state(text), {}, collect=False)
    integration.fault_localization(_state(text), {}, collect=False)
    rows = [row for row in run_store.list_evidence(THREAD, None)
            if row["kind"] == "collect:tool_output"]
    assert len(rows) == 1


def test_persistence_failure_keeps_label_and_does_not_upgrade(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("evidence store unavailable")

    monkeypatch.setattr(run_store, "add_evidence", boom)
    localization = integration.fault_localization(
        _state("write failed: No space left on device"), {}, collect=False)
    finding = next(item for item in localization["findings"] if item["fault_type_id"] == "O03")
    assert finding["evidence_ids"] == [LABEL]

    result = {"kind": "unlocated", "conclusion": "未定位根因",
              "fault_localization": localization}
    assert integration.apply_rule_localization(result, {})["kind"] == "unlocated"
