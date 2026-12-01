"""五态分流与文案本地化：加载中 ≠ 没有数据 ≠ 搜索无结果。

2026-12-01 现场问题（都是「把不同状态画成同一张脸」）：
- `/platform` 首屏同时显示「API 未知 / 依赖 —」与「正在加载」；
- `/knowledge-bases` 一个知识库都没有时显示「没有匹配的知识库」并给「清除搜索」；
- 智能体试运行失败时把机器码 `tools_unavailable` 原文渲染给用户。
"""
from pathlib import Path


def _repo(*parts) -> Path:
    return Path(__file__).resolve().parents[1].joinpath(*parts)


def test_degradation_text_is_localized():
    """机器码不能直接给用户看，但未知码要原样透出，避免吞掉真实信息。"""
    text = _repo("frontend", "src", "lib", "ui.js").read_text(encoding="utf-8")

    assert "degradationText" in text
    for code in ("llm_fallback", "tools_unavailable", "tools_partial"):
        assert code in text, f"{code} 必须有中文说明"
    # 未知码兜底：返回原值而不是空串
    assert "})[value] ||" in text


def test_knowledge_bases_distinguishes_empty_from_no_match():
    text = _repo("frontend", "src", "views", "KnowledgeBases.vue").read_text(encoding="utf-8")

    assert "还没有知识库" in text
    assert "没有匹配的知识库" in text
    assert "v-if=\"filter\"" in text, "只有真的在搜索时才显示「清除搜索」"


def test_platform_shows_loading_before_any_state():
    text = _repo("frontend", "src", "views", "Platform.vue").read_text(encoding="utf-8")

    assert 'v-if="loading && !health && !dependencies && !queues"' in text
    assert ':loading="true"' in text


def test_evaluation_polls_so_the_table_updates_itself():
    text = _repo("frontend", "src", "views", "Evaluation.vue").read_text(encoding="utf-8")

    assert "{ interval: 15000 }" in text


def test_chat_bubble_uses_the_session_assistant_not_the_form():
    text = _repo("frontend", "src", "views", "Chat.vue").read_text(encoding="utf-8")

    assert "function assistantLabel(message)" in text
    # 气泡署名必须走 assistantLabel；空状态问候语读表单值是对的，不算问题。
    label = text.split('class="message-label assistant-label"', 1)[1].split("</div>", 1)[0]
    assert "assistantLabel(message)" in label
    assert "form.assistant_id" not in label


def test_auth_errors_are_in_chinese():
    text = _repo("src", "api", "routers", "auth.py").read_text(encoding="utf-8")

    assert "Incorrect email or password" not in text
    assert "Inactive user" not in text
    assert "用户名或密码不正确" in text
