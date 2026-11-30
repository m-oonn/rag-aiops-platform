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


def test_registered_section_is_empty_outside_a_container_scope():
    assert cause_contracts.registered_section(False) == ''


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
