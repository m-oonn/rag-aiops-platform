import json

import pytest

from src.agent.aiops.observations import dependency_healthy, observation_clues
from src.agent.aiops.evidence_summary import evidence_summary
from src.agent.aiops.strategies import investigation as inv
from src.probe.protocol import evidence
from src.settings import settings


@pytest.mark.parametrize('kind,expected', [('docker', False), ('windows_service', True)])
def test_pid_namespaces_are_not_compared(kind, expected):
    rows = [evidence(target_id=settings.PROBE_TARGET_ID, operation='services',
                     payload={'service': 'web', 'kind': kind, 'state': 'running', 'pid': 12}),
            evidence(target_id=settings.PROBE_TARGET_ID, operation='ports',
                     payload={'local_port': 8310, 'ports': [{'status': 'LISTEN', 'pid': 34, 'local': {'port': 8310}}]})]
    state = {'raw_evidence': [('probe', json.dumps(row)) for row in rows]}
    scope = {'status': 'resolved', 'allowed_services': ['web'],
             'services': {'shop': {'probe_service': 'web', 'expected_ports': [8310]}}}
    clues = observation_clues(inv.evidence_index(state), scope)
    assert any(c['code'] == 'port_owner_mismatch' for c in clues) is expected


@pytest.mark.parametrize('query,expected', [('ok', True), ('failed', False), ('no_worker_reply', False), (None, False)])
def test_adapter_health_requires_actual_query(query, expected):
    body = {'dependency': 'db', 'tcp': 'ok', 'probe_kind': 'django_database', 'query': query}
    assert dependency_healthy(body) is expected
    raw = evidence(target_id=settings.PROBE_TARGET_ID, operation='dependency_probe', payload=body)
    condition = inv.ObservationCondition(operation='dependency_probe', object_name='db', field='query', expected='ok')
    assert inv._condition_value(raw, condition) == query
    state = {'raw_evidence': [('probe', json.dumps(raw))]}
    clues = observation_clues(inv.evidence_index(state))
    assert any(c['code'] == 'dependency_query_failed' for c in clues) is (query in {'failed', 'no_worker_reply'})


def test_large_public_summary_stays_valid_and_retains_status():
    body = {'dependency': 'site', 'tcp': 'ok', 'http': {'status': 200, 'body_prefix': '<html>' * 4000},
            'lines': ['long log ' * 2000] * 100}
    summary = evidence_summary(body)
    result = json.loads(summary)
    assert result['http']['status'] == 200 and result['tcp'] == 'ok'
    assert result['_summary_limited'] and len(summary) < 12000
    assert body['http']['body_prefix'] == '<html>' * 4000


def test_invalid_adapter_condition_is_not_accepted():
    condition = inv.ObservationCondition(operation='dependency_probe', object_name='db', field='query', expected='success')
    assert not inv._legal_prediction(condition)


@pytest.mark.parametrize('query,healthy', [('ok', True), ('failed', False)])
def test_terminal_health_keeps_outcome_but_still_requires_query_success(monkeypatch, query, healthy):
    raw = evidence(target_id=settings.PROBE_TARGET_ID, operation='dependency_probe', payload={
        'dependency': 'db', 'tcp': 'ok', 'probe_kind': 'django_database', 'query': query})
    state = {'input': '检查商城', 'raw_evidence': [('probe', json.dumps(raw))],
        'target_resolution': {'status': 'resolved', 'allowed_dependencies': ['db'], 'allowed_services': []}}
    cited = inv.Citation(evidence_id='e1.1', quote='ok')
    proposed = inv.InvestigationDecision(hypothesis='本次数据库查询可用', outcome='healthy',
        conclusion_level='healthy_within_scope', scope='本次数据库连通与只读查询',
        supporting_evidence=[cited], alternatives=[inv.Alternative(
            explanation='数据库端口不通', status='excluded', claim_type='observed_condition',
            condition=inv.ObservationCondition(operation='dependency_probe', object_name='db',
                                               field='tcp', expected='failed'), evidence=[cited])])
    def unwanted_fallback(*args, **kwargs):
        raise AssertionError('a terminal health proposal is not a missing-check proposal')
    monkeypatch.setattr(inv, '_blocked_check_candidate_followup', unwanted_fallback)
    result = inv.decide_from_evidence(state, proposed, inv.evidence_index(state))
    assert (result.get('diagnosis', {}).get('kind') == 'healthy_within_scope') is healthy


def test_health_feedback_identifies_missing_port_and_real_query_result():
    raw = evidence(target_id=settings.PROBE_TARGET_ID, operation='dependency_probe', payload={
        'dependency': 'db', 'tcp': 'ok', 'probe_kind': 'django_database', 'query': 'ok'})
    state = {'raw_evidence': [('probe', json.dumps(raw))], 'target_resolution': {
        'status': 'resolved', 'allowed_dependencies': ['db'], 'allowed_services': ['web'],
        'services': {'shop': {'probe_service': 'web', 'expected_ports': [8310]}}}}
    result = inv._health_dependency_coverage(state, inv.evidence_index(state), inv.InvestigationDecision(hypothesis='待核查'))
    assert result['dependencies'][0]['status'] == 'valid_collected_but_supporting_uncited'
    assert result['dependencies'][0]['observed']['query'] == 'ok'
    assert result['services_and_ports'] == [
        {'operation': 'services', 'object': 'web', 'evidence_id': '', 'status': 'not_collected'},
        {'operation': 'ports', 'object': 8310, 'evidence_id': '', 'status': 'not_collected'}]


def test_agenda_shows_live_scope_coverage_before_a_health_proposal():
    raw = evidence(target_id=settings.PROBE_TARGET_ID, operation='services',
        payload={'service': 'web', 'kind': 'docker', 'state': 'running'})
    state = {'raw_evidence': [('probe', json.dumps(raw))], 'target_resolution': {
        'status': 'resolved', 'allowed_dependencies': ['db'], 'allowed_services': ['web'],
        'services': {'shop': {'probe_service': 'web', 'expected_ports': [8310]}}}}
    agenda = inv._decision_check_agenda({}, state, inv.evidence_index(state))
    coverage = agenda['scope_observations']
    assert coverage['dependencies'][0]['status'] == 'not_collected'
    assert coverage['services_and_ports'][0]['status'] == 'valid_collected_but_supporting_uncited'
    assert coverage['services_and_ports'][1]['status'] == 'not_collected'
    assert not agenda['direct_cause_review']['evidence_complete']
    assert 'diagnosis' not in state and 'plan' not in state


@pytest.mark.asyncio
@pytest.mark.parametrize('correction_valid', [True, False])
async def test_identity_correction_after_health_feedback_is_bounded(monkeypatch, correction_valid):
    from copy import deepcopy
    from unittest.mock import AsyncMock
    raw = evidence(target_id=settings.PROBE_TARGET_ID, operation='dependency_probe',
        payload={'dependency': 'db', 'tcp': 'ok', 'probe_kind': 'django_database', 'query': 'ok'})
    state = {'input': '检查商城', 'raw_evidence': [('probe', json.dumps(raw))],
        'target_resolution': {'status': 'resolved', 'allowed_services': [], 'allowed_dependencies': ['db']}}
    records = inv.evidence_index(state)
    original = inv.ObservationCondition(operation='dependency_probe', object_name='db', field='tcp', expected='ok')
    leader = inv.InvestigationDecision(hypothesis='dependency_probe/db: tcp == "ok"', hypothesis_condition=original)
    tracking = inv._apply_investigation_mechanisms(state, leader, records)
    state['investigation_memory'] = {'hypothesis_tracking': tracking}
    initial = inv.InvestigationProposal(hypothesis='本次范围未见异常', outcome='healthy', alternatives=[])
    broken = inv.InvestigationProposal(hypothesis='本次数据库查询通过', outcome='healthy',
        conclusion_level='healthy_within_scope', scope='仅本次数据库只读查询',
        supporting_evidence=[inv.Citation(evidence_id='e1.1', quote='ok')], alternatives=[inv.ModelAlternative.model_validate(
            inv.Alternative(explanation='dependency_probe/db: tcp == "failed"', hypothesis_id=leader.hypothesis_id,
                condition=original.model_copy(update={'expected': 'failed'}), status='excluded',
                claim_type='observed_condition', evidence=[inv.Citation(evidence_id='e1.1', quote='ok')]).model_dump())])
    corrected = deepcopy(broken)
    if correction_valid:
        corrected.alternatives[0].hypothesis_id = ''
    model = AsyncMock(side_effect=[initial, broken, corrected])
    monkeypatch.setattr(inv, 'create_agent_llm', lambda **kwargs: object())
    monkeypatch.setattr(inv, 'ainvoke_structured', model)
    result = await inv.InvestigationStrategy().decide(state)
    assert model.await_count == 3
    memory = result['investigation_memory']
    assert [a['purpose'] for a in memory['decision_trace']['attempts']] == ['initial', 'health_correction', 'identity_correction']
    assert memory['identity_correction']['attempts'] == 1
    assert (result['diagnosis']['kind'] == 'healthy_within_scope') is correction_valid
    assert memory['hypothesis_tracking']['candidates'][0]['condition'] == original.model_dump()


@pytest.mark.parametrize('http,expected', [
    ({'status': 302}, ['dependency_http_failed']),
    ({'status': '503'}, ['dependency_http_unavailable']),
    (None, ['dependency_http_unavailable']),
    ({'status': 204}, []),
    ([], ['dependency_http_unavailable']),
])
def test_dependency_http_uses_same_status_contract_in_conditions_and_findings(http, expected):
    raw = evidence(target_id=settings.PROBE_TARGET_ID, operation='dependency_probe',
                   payload={'dependency': 'db', 'tcp': 'ok', 'http': http})
    state = {'raw_evidence': [('probe', json.dumps(raw))]}
    records = inv.evidence_index(state)
    assert [clue['code'] for clue in observation_clues(records)] == expected
    condition = inv.ObservationCondition(operation='dependency_probe', object_name='db', field='http.status', expected=200)
    actual = http['status'] if isinstance(http, dict) and type(http.get('status')) is int else None
    assert inv._condition_value(raw, condition) == actual
    assert dependency_healthy(raw['payload']) == (actual == 204)


def test_legacy_utc_time_orders_with_explicit_offsets_without_rewriting_evidence():
    from datetime import datetime, timedelta, timezone
    from src.agent.aiops.observations import current_probe_records

    now = datetime.now(timezone.utc)
    old = evidence(target_id=settings.PROBE_TARGET_ID, operation='services',
        collected_at=(now - timedelta(seconds=1)).replace(tzinfo=None).isoformat(),
        payload={'service': 'web', 'state': 'stopped'})
    latest = evidence(target_id=settings.PROBE_TARGET_ID, operation='services',
        collected_at=now.astimezone(timezone(timedelta(hours=8))).isoformat(),
        payload={'service': 'web', 'state': 'running'})
    state = {'raw_evidence': [('latest', json.dumps(latest)), ('old', json.dumps(old))]}
    records = inv.evidence_index(state)
    assert list(current_probe_records(records)) == ['e1.1']
    assert inv.superseded_citations([inv.Citation(evidence_id='e2.1', quote='stopped')], records) == ['e2.1 -> e1.1']
    assert json.loads(records['e2.1']['payload'])['collected_at'] == old['collected_at']


@pytest.mark.parametrize('field,value', [('query', 'failed'), ('error_category', 'connection_refused')])
def test_adapter_condition_generated_citations_contain_the_observed_field(field, value):
    raw = evidence(target_id=settings.PROBE_TARGET_ID, operation='dependency_probe',
                   payload={'dependency': 'db', 'probe_kind': 'django_database', field: value})
    records = inv.evidence_index({'raw_evidence': [('probe', json.dumps(raw))]})
    condition = inv.ObservationCondition(operation='dependency_probe', object_name='db', field=field, expected=value)
    citations = inv._condition_citations(condition, 'e1.1', records['e1.1'])
    assert any(c.quote.startswith(json.dumps(field) + ': ') and value in c.quote for c in citations)
    assert inv._valid_citations(citations, records)


@pytest.mark.parametrize('skipped,rows,expected', [(1, [{'pid': 42}], True), (1, [], None), (0, [], False)])
def test_process_presence_does_not_require_all_other_processes_to_be_readable(skipped, rows, expected):
    raw = evidence(target_id=settings.PROBE_TARGET_ID, operation='processes',
                   payload={'service': 'web', 'skipped_count': skipped, 'processes': rows})
    condition = inv.ObservationCondition(operation='processes', object_name='web', field='process_present', expected=True)
    assert inv._condition_value(raw, condition) is expected


@pytest.mark.parametrize('operation,payload,expected', [
    ('services', {'service': 'web'}, 'collected_incomplete'),
    ('services', {'service': 'web', 'state': 'start_pending'}, 'collected_contradicts_proposed_conclusion'),
    ('ports', {'local_port': 8310}, 'collected_incomplete'),
    ('ports', {'local_port': 8310, 'ports': None}, 'collected_incomplete'),
    ('ports', {'local_port': 8310, 'ports': []}, 'collected_contradicts_proposed_conclusion'),
])
def test_health_agenda_distinguishes_missing_measurement_from_negative_result(operation, payload, expected):
    raw = evidence(target_id=settings.PROBE_TARGET_ID, operation=operation, payload=payload)
    state = {'raw_evidence': [('probe', json.dumps(raw))], 'target_resolution': {
        'status': 'resolved', 'allowed_services': ['web'],
        'services': {'shop': {'probe_service': 'web', 'expected_ports': [8310]}}}}
    rows = inv._health_dependency_coverage(state, inv.evidence_index(state),
        inv.InvestigationDecision(hypothesis='健康核对'))['services_and_ports']
    assert next(row for row in rows if row['operation'] == operation)['status'] == expected


def test_auto_health_cites_collected_required_port_without_extra_probe():
    rows = [
        ('dependency_probe', {'dependency': 'db', 'tcp': 'ok'}),
        ('services', {'service': 'web', 'state': 'running'}),
        ('ports', {'local_port': 8310, 'ports': [{'status': 'LISTEN', 'local': {'port': 8310}}]}),
        ('ports', {'local_port': 8311, 'ports': []}),
    ]
    state = {'raw_evidence': [(op, json.dumps(evidence(target_id=settings.PROBE_TARGET_ID, operation=op, payload=body)))
                             for op, body in rows],
             'target_resolution': {'status': 'resolved', 'allowed_dependencies': ['db'], 'allowed_services': ['web'],
                                   'services': {'shop': {'probe_service': 'web', 'expected_ports': [8310, 8311]}}}}
    records = inv.evidence_index(state)
    decision = inv.InvestigationDecision(hypothesis='本轮检查未见异常', outcome='healthy')
    inv._auto_complete_healthy_decision(decision, state, records)
    assert {ref.evidence_id for ref in decision.supporting_evidence} == {'e1.1', 'e2.1', 'e3.1'}
    assert inv._valid_citations(decision.supporting_evidence, records)


def test_health_agenda_shows_process_evidence_for_registered_process_app():
    rows = [
        ('inventory', {'configured_services': {'web': {'kind': 'process', 'process_names': ['python.exe']}}}),
        ('processes', {'service': 'web', 'skipped_count': 1, 'processes': [{'pid': 42}]}),
        ('services', {'service': 'web', 'state': 'not_applicable'}),
    ]
    state = {'raw_evidence': [(op, json.dumps(evidence(target_id=settings.PROBE_TARGET_ID, operation=op, payload=body)))
                             for op, body in rows],
             'target_resolution': {'status': 'resolved', 'allowed_services': ['web']}}
    records = inv.evidence_index(state)
    decision = inv.InvestigationDecision(hypothesis='健康核对', supporting_evidence=[inv.Citation(evidence_id='e2.1', quote='42')])
    assert inv._health_dependency_coverage(state, records, decision)['services_and_ports'] == [
        {'operation': 'processes', 'object': 'web', 'evidence_id': 'e2.1', 'status': 'valid_collected_and_supporting_cited'}]


def test_registered_process_only_health_uses_positive_presence_with_skipped_rows():
    rows = [
        ('inventory', {'configured_services': {'web': {'kind': 'process', 'process_names': ['python.exe']}}}),
        ('processes', {'service': 'web', 'skipped_count': 1, 'processes': [{'pid': 42}]}),
    ]
    state = {'input': '检查 web', 'raw_evidence': [(op, json.dumps(evidence(
        target_id=settings.PROBE_TARGET_ID, operation=op, payload=body))) for op, body in rows],
        'target_resolution': {'status': 'resolved', 'allowed_services': ['web'], 'allowed_dependencies': []}}
    decision = inv.InvestigationDecision(hypothesis='web 进程存在', outcome='healthy',
        conclusion_level='healthy_within_scope', scope='本次 web 进程检查')
    result = inv.decide_from_evidence(state, decision, inv.evidence_index(state))
    assert result['diagnosis']['kind'] == 'healthy_within_scope'
