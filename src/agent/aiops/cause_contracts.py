"""Cause-contract wording kept beside the prompt instead of inside it.

The evidence-chain requirements for the eight confirmable cause codes are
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


def direct_section():
    """The three direct cause chains plus the shared scope sentence."""
    document = load_contracts()
    lines = list(document['direct'].values())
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
