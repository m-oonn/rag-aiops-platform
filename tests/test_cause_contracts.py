"""Cause contracts stay in data, and every code the schema accepts has text."""
import re

import pytest

from src.agent.aiops import cause_contracts
from src.agent.aiops.strategies import investigation


def _schema_codes():
    """The cause codes the decision schema will accept, from the field literal."""
    from typing import get_args

    field = investigation.InvestigationProposal.model_fields['root_cause_code']
    return {code for code in get_args(field.annotation) if code}


def test_every_schema_cause_has_a_contract_sentence():
    declared = {code for code in _schema_codes() if code}
    documented = set(cause_contracts.direct_codes()) | set(cause_contracts.registered_codes())
    assert documented == declared


def test_direct_section_lists_each_code_and_the_shared_scope():
    section = cause_contracts.direct_section()
    for code in cause_contracts.direct_codes():
        assert code in section
    assert cause_contracts.load_contracts()['direct_scope'] in section


def test_a_process_target_is_told_not_to_use_registered_codes():
    """The schema still offers nine codes; the prompt must close the five it withholds."""
    document = cause_contracts.load_contracts()
    section = cause_contracts.direct_section(False)
    assert document['code_selection_process'] in section
    assert document['code_selection_container'] not in section
    assert 'registered_*' in document['code_selection_process']
    assert 'downstream_stopped_after_request' in document['code_selection_process']


def test_a_container_target_is_told_registered_codes_need_a_published_chain():
    document = cause_contracts.load_contracts()
    section = cause_contracts.direct_section(True)
    assert document['code_selection_container'] in section
    assert document['code_selection_process'] not in section
    assert 'registered_chains' in document['code_selection_container']


def test_registered_section_is_empty_outside_a_container_scope():
    assert cause_contracts.registered_section(False) == ''


def test_the_review_round_is_told_registered_codes_are_closed_without_a_chain():
    """A container target with no published chain must not invite registered_*.

    run13 chose registered_service_stopped for a plain process; the review
    round renders no contract section, so this sentence is its only rule.
    """
    document = cause_contracts.load_contracts()
    sentence = cause_contracts.code_selection(True, [])
    assert sentence == document['code_selection_no_chain']
    assert 'downstream_stopped_after_request' in sentence
    assert cause_contracts.code_selection(True, [{'code': 'registered_service_stopped'}]) == (
        document['code_selection_container'])
    assert cause_contracts.code_selection(False) == document['code_selection_process']


def test_the_review_prompt_renders_the_rule_instead_of_naming_registered_codes():
    """The review round builds its own system text, so pin the placeholder there."""
    import inspect

    source = inspect.getsource(investigation)
    assert '{code_selection}' in source
    assert 'code_selection=code_selection(' in source
    assert 'registered_*原因仅按registered_chains核验' not in source


def test_registered_section_carries_limitation_before_the_remaining_codes():
    document = cause_contracts.load_contracts()
    section = cause_contracts.registered_section(True)
    first = document['registered'][next(iter(document['registered']))]
    limitation = document['registered_limitation']
    assert section.index(first) < section.index(limitation)
    assert section.index(next(iter(document['registered']))) < section.index('registered_host_rejected')


def test_container_scope_is_detected_from_named_services_and_evidence():
    docker = {'target_resolution': {'services': {'api': {'kind': 'docker'}}}}
    assert cause_contracts.docker_in_scope(docker, {}) is True

    record = {'payload': '{"payload": {"kind": "docker"}}'}
    assert cause_contracts.docker_in_scope({}, {'ev-1': record}) is True
    assert cause_contracts.docker_in_scope({}, {}) is False


def test_the_rendered_prompt_keeps_both_placeholders():
    template = investigation._PROMPT.messages[0].prompt.template
    assert '{direct_contracts}' in template
    assert '{registered_contracts}' in template
    # The inline copies are gone: no contract sentence is baked into the file.
    assert 'configured_downstream_endpoint_mismatch：必须引用' not in template


def test_prompt_renders_without_the_container_block(monkeypatch):
    rendered = investigation._PROMPT.format(
        input='x', references='[]', target_resolution='{}', knowledge='[]',
        evidence='{}', memory='{}', completed='[]', plan='[]', capabilities='[]',
        text_log_paths='{}', checks='[]', clues='[]', progress='[]', observations='[]',
        prediction_contract='contract', direct_contracts=cause_contracts.direct_section(),
        registered_contracts='')
    assert 'configured_downstream_endpoint_mismatch' in rendered
    assert 'registered_service_stopped' not in rendered
    # Withholding the contracts must still tell the model those codes are closed.
    assert cause_contracts.load_contracts()['code_selection_process'] in rendered
