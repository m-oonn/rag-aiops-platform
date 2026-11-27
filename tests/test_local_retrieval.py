from pathlib import Path
import json

import pytest

from src.agent.aiops import local_retrieval


@pytest.mark.parametrize("bad", [None, [], {"symptoms": [None]}, {"root_cause_category": 7},
    {"root_cause_category": "network", "mitigation_principle": 7},
    {"root_cause_category": "network", "mitigation_principle": {"action": "bad"}}],
    ids=["null", "array", "bad-symptom", "bad-category", "bad-mitigation-number", "bad-mitigation-object"])
def test_bad_jsonl_record_does_not_hide_following_valid_material(tmp_path, bad):
    path = tmp_path / "network.jsonl"
    path.write_text(json.dumps(bad) + '\n' + json.dumps({"root_cause_category": "network", "symptoms": ["connection refused"], "mitigation_principle": "check listener"}), encoding="utf-8")
    assert "check listener" in "".join(local_retrieval._search_jsonl(path, "network", 2))


def test_hf_bad_record_does_not_hide_following_valid_material(tmp_path, monkeypatch):
    path = tmp_path / "sre-navigator" / "train.jsonl"
    path.parent.mkdir()
    path.write_text('broken\nnull\n' + json.dumps({"messages": [{"role": "user", "content": "Database outage"}, {"role": "assistant", "content": "check database listener"}]}), encoding="utf-8")
    monkeypatch.setattr(local_retrieval, "_HF_DIR", tmp_path)
    assert "check database listener" in "".join(local_retrieval._retrieve_hf("database"))


def test_hf_retrieval_requires_matching_scenario_instead_of_first_rows(tmp_path, monkeypatch):
    path = tmp_path / "sre-navigator" / "train.jsonl"
    path.parent.mkdir()
    records = [{"messages": [{"role": "user", "content": scenario},
                             {"role": "assistant", "content": answer}]}
               for scenario, answer in [("Database outage", "database answer"),
                                        ("APIGateway outage", "gateway answer"),
                                        ("Kernel panic", "kernel answer")]]
    path.write_text("\n".join(json.dumps(row) for row in records), encoding="utf-8")
    monkeypatch.setattr(local_retrieval, "_HF_DIR", tmp_path)
    assert local_retrieval._retrieve_hf("zzunmatchedsymptom") == []
    assert local_retrieval._retrieve_hf("kernel") == ["【HF/sre-navigator】(难度:?) kernel answer"]
    combined = " ".join(local_retrieval._retrieve_hf("database api"))
    assert "database answer" in combined and "gateway answer" in combined
    assert "kernel answer" not in combined


@pytest.mark.parametrize("messages", [
    [None], [3], [{"content": 7}], [{"content": ["Database"]}],
    [{"role": "user", "content": "Database outage"}, None],
    [{"role": "user", "content": "Database outage"}, {"role": "assistant", "content": 7}],
])
def test_bad_hf_message_does_not_hide_following_valid_material(tmp_path, monkeypatch, messages):
    path = tmp_path / "sre-navigator" / "train.jsonl"
    path.parent.mkdir()
    valid = {"messages": [{"role": "user", "content": "Database outage"},
                          {"role": "assistant", "content": "check database listener"}]}
    path.write_text(json.dumps({"messages": messages}) + "\n" + json.dumps(valid), encoding="utf-8")
    monkeypatch.setattr(local_retrieval, "_HF_DIR", tmp_path)
    assert "check database listener" in "".join(local_retrieval._retrieve_hf("database"))


def test_duplicate_or_empty_previews_do_not_use_available_slots(tmp_path, monkeypatch):
    paths = [tmp_path / f"guide{i}.md" for i in range(5)]
    for path, text in zip(paths, ["", "same", "same", "second", "third"]):
        path.write_text(text, encoding="utf-8")
    monkeypatch.setattr(local_retrieval, "_iter_runbook_files", lambda: paths)
    monkeypatch.setattr(local_retrieval, "_score_file", lambda *args: 1)
    monkeypatch.setattr(local_retrieval, "_RUNBOOKS_DIR", tmp_path)
    monkeypatch.setattr(local_retrieval, "_jsonl_index", None)
    monkeypatch.setattr(local_retrieval, "_retrieve_kaggle", lambda *args, **kwargs: [])
    monkeypatch.setattr(local_retrieval, "_retrieve_hf", lambda *args, **kwargs: [])
    result = local_retrieval.retrieve_local("network")
    assert "second" in result and "third" in result


def test_chinese_query_uses_the_jsonl_category_index(tmp_path, monkeypatch):
    path = tmp_path / "network.jsonl"
    path.write_text(json.dumps({"root_cause_category": "network", "symptoms": ["连接失败"], "mitigation_principle": "核对监听"}), encoding="utf-8")
    monkeypatch.setattr(local_retrieval, "_RUNBOOKS_DIR", tmp_path)
    monkeypatch.setattr(local_retrieval, "_jsonl_index", None)
    monkeypatch.setattr(local_retrieval, "_retrieve_kaggle", lambda *args, **kwargs: [])
    monkeypatch.setattr(local_retrieval, "_retrieve_hf", lambda *args, **kwargs: [])
    assert "核对监听" in local_retrieval.retrieve_local("下游连接失败")


def test_running_planner_sees_added_and_replaced_jsonl_material(tmp_path, monkeypatch):
    directory = tmp_path / "runbooks"
    monkeypatch.setattr(local_retrieval, "_RUNBOOKS_DIR", directory)
    monkeypatch.setattr(local_retrieval, "_jsonl_index", None)
    monkeypatch.setattr(local_retrieval, "_retrieve_kaggle", lambda *a, **k: [])
    monkeypatch.setattr(local_retrieval, "_retrieve_hf", lambda *a, **k: [])
    assert local_retrieval.retrieve_local("下游连接失败") == ""
    directory.mkdir()
    first = directory / "network.jsonl"
    record = {"root_cause_category": "network", "symptoms": ["连接失败"],
              "mitigation_principle": "核对监听"}
    first.write_text(json.dumps(record), encoding="utf-8")
    assert "核对监听" in local_retrieval.retrieve_local("下游连接失败")
    first.unlink()
    replacement = directory / "network-updated.jsonl"
    replacement.write_text(json.dumps({**record, "mitigation_principle": "核对新入口"}), encoding="utf-8")
    result = local_retrieval.retrieve_local("下游连接失败")
    assert "核对新入口" in result and "核对监听" not in result


def test_generic_jsonl_fallback_respects_excluded_directories(tmp_path, monkeypatch):
    hidden = tmp_path / ".git" / "large.jsonl"
    hidden.parent.mkdir()
    hidden.write_text(json.dumps({"root_cause_category": "service outage", "symptoms": ["outage"],
                                  "mitigation_principle": "excluded history"}), encoding="utf-8")
    monkeypatch.setattr(local_retrieval, "_RUNBOOKS_DIR", tmp_path)
    monkeypatch.setattr(local_retrieval, "_jsonl_index", None)
    monkeypatch.setattr(local_retrieval, "_retrieve_kaggle", lambda *a, **k: [])
    monkeypatch.setattr(local_retrieval, "_retrieve_hf", lambda *a, **k: [])
    assert local_retrieval.retrieve_local("zzunknown") == ""
    visible = tmp_path / "guide.jsonl"
    visible.write_text(hidden.read_text(encoding="utf-8").replace("excluded history", "visible guide"), encoding="utf-8")
    result = local_retrieval.retrieve_local("zzunknown")
    assert "visible guide" in result and "excluded history" not in result


def test_chinese_probe_symptom_prefers_matching_handwritten_runbook(tmp_path, monkeypatch):
    runbooks = tmp_path / "runbooks"
    runbooks.mkdir()
    (runbooks / "generic.md").write_text("通用运维经验。", encoding="utf-8")
    (runbooks / "windows-port-conflict.md").write_text(
        "Windows 端口冲突时检查端口归属、PID、服务状态和启动失败日志。",
        encoding="utf-8",
    )
    imported = runbooks / "Incident-Playbook" / "Playbooks" / "MITRE-ATTACK"
    imported.mkdir(parents=True)
    for index in range(4):
        (imported / f"network-port-{index}.md").write_text(
            "Network port security incident", encoding="utf-8"
        )
    monkeypatch.setattr(local_retrieval, "_RUNBOOKS_DIR", runbooks)
    monkeypatch.setattr(local_retrieval, "_KAGGLE_SOURCES", [])
    monkeypatch.setattr(local_retrieval, "_retrieve_kaggle", lambda *args, **kwargs: [])
    monkeypatch.setattr(local_retrieval, "_retrieve_hf", lambda *args, **kwargs: [])
    monkeypatch.setattr(local_retrieval, "_jsonl_index", None)
    monkeypatch.setattr(local_retrieval, "_EXPERIENCE_TOP_K", 1)

    result = local_retrieval.retrieve_local("端口冲突")

    assert "windows-port-conflict" in result
    assert "端口归属" in result
    assert "network-port-" not in result


def test_imported_high_score_does_not_bypass_handwritten_priority(tmp_path, monkeypatch):
    local = tmp_path / "guide.md"
    local.write_text("只读排查方法", encoding="utf-8")
    imported = tmp_path / "Incident-Playbook" / "security.md"
    imported.parent.mkdir()
    imported.write_text("导入安全资料", encoding="utf-8")
    monkeypatch.setattr(local_retrieval, "_iter_runbook_files", lambda: [imported, local])
    monkeypatch.setattr(local_retrieval, "_score_file", lambda p, q: 100 if p == imported else 1)
    monkeypatch.setattr(local_retrieval, "_EXPERIENCE_TOP_K", 1)
    result = local_retrieval.retrieve_local("端口冲突")
    assert "只读排查方法" in result
    assert "导入安全资料" not in result


@pytest.mark.parametrize("query, guide", [
    ("端口冲突", "windows-port-conflict"),
    ("下游数据库不可达", "windows-dependency-unreachable"),
    ("HTTP 503 应用错误", "windows-http-5xx"),
    ("Windows 服务停止", "windows-service-stopped"),
    ("CPU 内存磁盘异常", "windows-resource-anomaly"),
    ("Windows Event Log 错误", "windows-event-log"),
    ("应用文本日志报错", "windows-text-log"),
])
def test_shipped_windows_guides_retrievable_without_external_services(query, guide, monkeypatch):
    directory = Path(__file__).resolve().parents[1] / "data/runbooks/windows-probe"
    monkeypatch.setattr(local_retrieval, "_RUNBOOKS_DIR", directory)
    monkeypatch.setattr(local_retrieval, "_retrieve_kaggle", lambda *a, **k: [])
    monkeypatch.setattr(local_retrieval, "_retrieve_hf", lambda *a, **k: [])
    result = local_retrieval.retrieve_local(query)
    assert f"windows-probe/{guide}】" in result
