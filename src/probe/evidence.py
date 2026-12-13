"""Deterministic validation for Probe evidence before it reaches the judge."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from .protocol import OPERATIONS, raw_hash, utc_now


class EvidenceValidationError(ValueError):
    pass


PROBE_TOOL_OPERATIONS = {
    'probe_inventory': 'inventory', 'probe_resource_snapshot': 'resources',
    'probe_service_status': 'services', 'probe_process_snapshot': 'processes',
    'probe_port_snapshot': 'ports', 'probe_event_log': 'event_logs',
    'probe_text_log': 'text_logs', 'probe_dependency_probe': 'dependency_probe',
    'probe_config_snapshot': 'configuration', 'probe_network_snapshot': 'network',
}

# Site probes observe a URL, not the enrolled Windows host.  They keep their own
# source and operation namespace so the host-probe trust boundary stays intact.
SITE_OPERATIONS = {'website_check', 'port_check', 'service_health', 'api_endpoint'}
SITE_TOOL_OPERATIONS = {
    'check_website': 'website_check', 'check_ports': 'port_check',
    'check_service_health': 'service_health', 'check_api_endpoint': 'api_endpoint',
}
SITE_MARKER_KEYS = {'data_source', 'operation'}
SITE_TARGET_PREFIX = 'site:'


def diagnostic_fingerprint(item: dict[str, Any]) -> str:
    """Compare observations without treating probe duration jitter as a state change."""
    payload = dict(item.get('payload') or {})
    if item.get('operation') == 'dependency_probe':
        payload.pop('elapsed_ms', None)
    return raw_hash({'payload': payload, 'truncated': bool(item.get('truncated'))})


def validate_tool_evidence(result: Any, *, tool_name: str, target_id: str, now: datetime | None = None) -> dict[str, Any]:
    """Decode one MCP return and bind its evidence operation to the invoked tool."""
    import json
    value = result
    for _ in range(5):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError as exc:
                raise EvidenceValidationError('Probe tool did not return JSON evidence') from exc
        elif isinstance(value, list) and len(value) == 1 and isinstance(value[0], dict) and value[0].get('type') == 'text':
            value = value[0].get('text')
        else:
            break
    return validate_evidence(value, target_id=target_id, expected_operation=PROBE_TOOL_OPERATIONS[tool_name], now=now)


def site_evidence(result: Any, *, tool_name: str, now: datetime | None = None) -> dict[str, Any]:
    """Wrap one site probe return as storable evidence under its own source.

    Site probes observe a URL or host:port rather than the enrolled Windows host,
    so they never pass ``validate_evidence``'s probe_target/windows boundary.
    The wrapper keeps the raw return untouched (``tests/test_site_probe.py``
    asserts its shape) and only adds the envelope the ledger needs.
    """
    import json
    value = result
    for _ in range(5):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                break
        elif isinstance(value, list) and len(value) == 1 and isinstance(value[0], dict) and value[0].get('type') == 'text':
            value = value[0].get('text')
        else:
            break
    if not isinstance(value, dict):
        return {}
    # A site observation always names the thing it observed; anything else on
    # the line before the artifact is not this tool's return.
    if not any(value.get(key) for key in ('url', 'base_url', 'host')):
        return {}
    payload = value
    item = {
        'target_id': SITE_TARGET_PREFIX + str(payload.get('url') or payload.get('base_url') or payload.get('host') or '')[:180],
        'operation': SITE_TOOL_OPERATIONS[tool_name],
        'data_source': 'site_probe',
        'collected_at': utc_now() if now is None else now.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z'),
        'payload': payload,
    }
    item['raw_hash'] = raw_hash(payload)
    return item


def validate_site_evidence(item: dict[str, Any], *, expected_operation: str | None = None,
                           now: datetime | None = None) -> dict[str, Any]:
    """Site evidence gets its own checks; the Windows trust boundary stays closed."""
    if not isinstance(item, dict) or not str(item.get('target_id') or '').startswith(SITE_TARGET_PREFIX):
        raise EvidenceValidationError('evidence target_id is not a site target')
    operation = item.get('operation')
    if item.get('data_source') != 'site_probe':
        raise EvidenceValidationError('evidence is not from a site probe')
    if expected_operation is not None and operation != expected_operation:
        raise EvidenceValidationError('evidence operation does not match the invoked tool')
    if operation not in SITE_OPERATIONS:
        raise EvidenceValidationError('site operation is not allow-listed')
    payload = item.get('payload')
    if not isinstance(payload, dict):
        raise EvidenceValidationError('evidence payload must be an object')
    if item.get('raw_hash') != raw_hash(payload):
        raise EvidenceValidationError('evidence raw_hash mismatch')
    try:
        timestamp = probe_collection_time(item.get('collected_at'))
    except (TypeError, ValueError) as exc:
        raise EvidenceValidationError('evidence collected_at is invalid') from exc
    if (timestamp - (now or datetime.now(timezone.utc))).total_seconds() > 30:
        raise EvidenceValidationError('evidence timestamp is in the future')
    return item


def validate_observation_window(item: dict[str, Any], boundary: str) -> None:
    """Strict evaluation boundary for the disposable application's timestamped logs."""
    import json
    start = datetime.fromisoformat(boundary.replace('Z', '+00:00'))
    end = datetime.fromisoformat(str(item.get('collected_at')).replace('Z', '+00:00'))
    if start.tzinfo is None or end.tzinfo is None or end < start:
        raise EvidenceValidationError('Probe observation predates this run boundary or lacks timezone')
    payload = item.get('payload') or {}
    if item['operation'] == 'event_logs':
        times = [event.get('collected_at') for event in payload.get('events') or []]
    elif item['operation'] == 'text_logs':
        times = [json.loads(line).get('at') for line in payload.get('lines') or []]
    else:
        times = []
    for value in times:
        observed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if observed.tzinfo is None or observed < start:
            raise EvidenceValidationError('Probe log row predates this run boundary or lacks timezone')
        if observed > end:
            raise EvidenceValidationError('Probe log row is later than collection')


def probe_collection_time(value: str) -> datetime:
    """Read legacy UTC timestamps and explicit offsets on the same timeline."""
    timestamp = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    return timestamp if timestamp.tzinfo is not None else timestamp.replace(tzinfo=timezone.utc)


def validate_evidence(item: dict[str, Any], *, target_id: str, now: datetime | None = None,
                      max_age_seconds: int = 180, expected_operation: str | None = None) -> dict[str, Any]:
    if not isinstance(item, dict) or item.get("target_id") != target_id:
        raise EvidenceValidationError("evidence target_id does not match the active target")
    operation = item.get("operation")
    if item.get('data_source') != 'probe_target' or item.get('platform') != 'windows':
        raise EvidenceValidationError('evidence is not from the Windows Probe')
    if expected_operation is not None and operation != expected_operation:
        raise EvidenceValidationError('evidence operation does not match the invoked tool')
    if operation not in OPERATIONS:
        raise EvidenceValidationError("evidence operation is not allow-listed")
    collected = item.get("collected_at")
    try:
        timestamp = probe_collection_time(collected)
    except (TypeError, ValueError) as exc:
        raise EvidenceValidationError("evidence collected_at is invalid") from exc
    current = now or datetime.now(timezone.utc)
    if (current - timestamp).total_seconds() > max_age_seconds:
        raise EvidenceValidationError("evidence is expired")
    if (timestamp - current).total_seconds() > 30:
        raise EvidenceValidationError("evidence timestamp is in the future")
    payload = item.get('payload')
    if not isinstance(payload, dict):
        raise EvidenceValidationError('evidence payload must be an object')
    expected = raw_hash(payload)
    if item.get("raw_hash") != expected:
        raise EvidenceValidationError("evidence raw_hash mismatch")
    return item

