"""报告页面渲染：规则定位必须进入 render_report 的确定性正文与 bundle。"""

from src.agent.aiops.reporting import build_bundle, render_report, rule_layout


def _diagnosis(localization=None):
    diagnosis = {
        'kind': 'localized_fault', 'scope': 'localapp', 'conclusion': '已定位故障层',
        'observed_findings': [], 'recommendations': [], 'observation_notes': [],
        'evidence': [], 'alternatives': [], 'unresolved_questions': [], 'limitations': [],
        'validation_issues': [], 'contradictions': [], 'observation_conflicts': [],
        'stop_reason': '本轮检查已结束。', 'mechanisms': {},
    }
    if localization is not None:
        diagnosis['fault_localization'] = localization
    return diagnosis


LOCALIZATION = {
    'findings': [{
        'fault_type_id': 'K04', 'name': 'OOMKilled', 'section': 'container',
        'level': 'D', 'role': 'primary',
        'conclusion': '容器因超过内存 limit 被内核杀死',
        'evidence_ids': [], 'fields': ['k.container.oom_killed.any'],
        'sources': ['docker'],
    }, {
        'fault_type_id': 'O01', 'name': 'CPU 饱和', 'section': 'host',
        'level': 'I', 'role': 'symptom',
        'conclusion': 'CPU 使用率持续偏高',
        'evidence_ids': ['ev-abc'], 'fields': ['m.cpu.util'], 'sources': ['prometheus'],
    }],
    'unknown_count': 242,
    'missing_fields': ['c.change.recent'],
}


def test_report_page_renders_fault_localization_section():
    bundle = build_bundle(_diagnosis(LOCALIZATION))
    text = render_report(bundle, rule_layout(bundle))
    assert '## 故障类型定位' in text
    assert 'K04 OOMKilled（D 级，主定位）' in text
    assert 'O01 CPU 饱和（I 级，症状）' in text
    assert '来源 docker（直采，未落盘为证据编号）' in text
    assert '证据 [ev-abc]' in text
    assert '另有 242 类故障因缺少采集字段未判定' in text
    # 规则定位要排在处理建议之前，不能把技术定位塞进建议里
    assert text.index('## 故障类型定位') < text.index('人工处理建议')


def test_bundle_carries_localization_for_detail_page():
    bundle = build_bundle(_diagnosis(LOCALIZATION))
    assert bundle['fault_localization']['unknown_count'] == 242


def test_report_without_localization_keeps_original_structure():
    bundle = build_bundle(_diagnosis())
    text = render_report(bundle, rule_layout(bundle))
    assert '## 故障类型定位' not in text


def test_empty_findings_do_not_add_section():
    bundle = build_bundle(_diagnosis({'findings': [], 'unknown_count': 240}))
    text = render_report(bundle, rule_layout(bundle))
    assert '## 故障类型定位' not in text
