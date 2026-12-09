"""Cause-contract wording kept beside the prompt instead of inside it.

The evidence-chain requirements for the nine confirmable cause codes are
domain knowledge: adding a fault class should be a data edit, not a prompt
edit.  ``cause_contracts.yaml`` stores the exact text; the helpers here decide
which sections a round actually needs.
"""
import json
from functools import lru_cache
from pathlib import Path

import yaml

CONTRACTS_PATH = Path(__file__).with_name('cause_contracts.yaml')


@lru_cache(maxsize=1)
def load_contracts():
    """Read the contract file once per process."""
    return yaml.safe_load(CONTRACTS_PATH.read_text(encoding='utf-8'))


def direct_codes():
    return tuple(load_contracts()['direct'])


def registered_codes():
    return tuple(load_contracts()['registered'])


def direct_section(in_scope=False):
    """The four direct cause chains, the code-selection rule, and the scope sentence.

    The selection rule travels with the direct chains because it is the only
    text a pure-process target gets about which codes are open to it: the
    registered contracts are withheld there, so without this sentence the
    schema still offers nine codes and names them all for a target that can
    only ever satisfy four.
    """
    document = load_contracts()
    lines = list(document['direct'].values())
    lines.append(document['code_selection_container' if in_scope else 'code_selection_process'])
    lines.append(document['direct_scope'])
    return '\n'.join(lines)


def registered_section(in_scope):
    """Registered-service contracts only when a container target is present.

    These five codes describe Docker/registered-service situations.  Sending
    them for a pure Windows-service scenario only spends prompt tokens.
    """
    if not in_scope:
        return ''
    document = load_contracts()
    codes = list(document['registered'])
    # The limitation sentence belongs right after the first contract: it
    # qualifies what "the chain failed" covers before the remaining codes.
    lines = [document['registered'][codes[0]], document['registered_limitation']]
    lines.extend(document['registered'][code] for code in codes[1:])
    lines.append(document['registered_scope'])
    return '\n'.join(lines)


def code_selection(in_scope, chains=()):
    """Which code families this round may use, stated where the round can read it.

    The review round renders neither contract section, so it needs the same
    rule as a standalone sentence: registered_* codes are closed both when the
    target has no container and when the round lists no complete chain.  A
    model that guessed a registered_* code from a matching service name is
    then corrected by the text it was actually shown.
    """
    document = load_contracts()
    if not in_scope:
        return document['code_selection_process']
    if not chains:
        return document['code_selection_no_chain']
    return document['code_selection_container']


def docker_in_scope(state, records):
    """True when a resolved or observed service is a container."""
    services = (state.get('target_resolution') or {}).get('services') or {}
    if any((config or {}).get('kind') == 'docker' for config in services.values()):
        return True
    for record in records.values():
        try:
            body = (json.loads(record['payload']).get('payload') or {})
        except (TypeError, ValueError):
            continue
        if body.get('kind') == 'docker':
            return True
    return False
