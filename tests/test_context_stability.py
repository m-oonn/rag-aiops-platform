"""The prompt projection must grow by appending, not by reshuffling.

A provider prompt cache only matches an unchanged prefix.  Each decision round
adds evidence, so the serialized evidence index has to keep everything from the
previous round byte-identical and put the new observation at the end; otherwise
every round invalidates the cache even though nothing was rewritten.
"""
import json

from src.agent.aiops.strategies import investigation as inv
from src.probe.protocol import evidence
from src.settings import settings


def payloads(items):
    """Materialize raw evidence once; re-creating it would mint new timestamps."""
    return [(str(index), json.dumps(evidence(target_id=settings.PROBE_TARGET_ID,
                                             operation=operation, payload=body)))
            for index, (operation, body) in enumerate(items)]


def state(raw, memory=None):
    return {'input': 'entry unavailable', 'past_steps': [],
            'investigation_memory': memory or {}, 'raw_evidence': raw}


def context_text(raw, memory=None):
    current = state(raw, memory)
    return json.dumps(inv.investigation_context(current, inv.evidence_index(current)),
                      ensure_ascii=False)


def test_appending_evidence_keeps_the_previous_projection_as_a_prefix():
    raw = payloads([('inventory', {'configured_services': {'app': {'text_logs': ['/tmp/app.log']}}}),
                    ('dependency_probe', {'dependency': 'db', 'host': '127.0.0.1',
                                          'dns': ['127.0.0.1'], 'tcp': 'failed'})])
    later = payloads([('ports', {'service': 'app', 'listening': [8080]})])
    before = context_text(raw)
    after = context_text(raw + later)
    # A JSON object closes with '}'; a pure append must reproduce every byte
    # before that brace exactly, because that span is the prompt cache prefix.
    assert after.startswith(before[:-1])


def test_citation_order_does_not_change_the_projection():
    raw = payloads([('dependency_probe', {'dependency': 'db', 'dns': ['127.0.0.1'],
                                          'tcp': 'failed'}),
                    ('ports', {'service': 'app', 'listening': [8080]})])
    records = inv.evidence_index(state(raw))
    citations = [{'evidence_id': key, 'quote': records[key]['payload'][:20]} for key in sorted(records)]
    first = inv.investigation_context(
        state(raw, {'supporting_evidence': citations}), records)
    second = inv.investigation_context(
        state(raw, {'supporting_evidence': list(reversed(citations))}), records)
    assert json.dumps(first, ensure_ascii=False) == json.dumps(second, ensure_ascii=False)


def test_new_sources_append_after_existing_keys():
    raw = payloads([('text_logs', {'service': 'app', 'path': '/tmp/app.log', 'lines': ['boom']})])
    later = payloads([('text_logs', {'service': 'edge', 'path': '/tmp/edge.log', 'lines': ['503']})])
    before = inv.investigation_context(state(raw), inv.evidence_index(state(raw)))
    after = inv.investigation_context(state(raw + later),
                                      inv.evidence_index(state(raw + later)))
    assert list(after)[:len(before)] == list(before)


def test_only_quotes_absent_from_the_excerpt_add_to_prompt_size():
    raw = payloads([('ports', {'service': 'app', 'listening': [8080],
                              'detail': 'x' * 2500 + 'tail observation'})])
    current = state(raw)
    records = inv.evidence_index(current)
    key, = records
    visible = '"listening": [8080]'
    hidden = 'tail observation'
    def projected(quote):
        return inv.investigation_context(
            state(raw, {'supporting_evidence': [{'evidence_id': key, 'quote': quote}]}), records)

    original = inv.investigation_context(current, records)
    assert visible in original[key]['excerpt']
    assert projected(visible) == original
    assert hidden not in original[key]['excerpt']
    assert projected(hidden)[key]['verified_quote'] == hidden
    later = raw + payloads([('ports', {'service': 'app', 'listening': [9090 + i]})
                           for i in range(8)])
    later_state = state(later, {'supporting_evidence': [{'evidence_id': key, 'quote': visible}]})
    older = inv.investigation_context(later_state, inv.evidence_index(later_state))
    assert 'excerpt' not in older[key]
    assert older[key]['verified_quote'] == visible
