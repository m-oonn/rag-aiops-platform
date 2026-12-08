"""站点探测结果入账：executor 配对 → site_probe 账本行 → 原文完整性校验。"""
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.agent.aiops import run_store
from src.agent.aiops.executor import _record_probe_evidence
from src.database.sql_session import Base
from src.probe.evidence import site_evidence, validate_site_evidence
from src.probe.protocol import raw_hash


def _website(url='https://app.test/', **extra):
    payload = {'url': url, 'timeout_s': 5, 'deep': False, 'summary': 'HTTP 200',
               'reachable': True, 'final_url': url, 'http_status': 200, 'response_ms': 12}
    payload.update(extra)
    return payload


def _artifact(tool='check_website', status='success'):
    return {'data_source': 'tool_execution', 'tool': tool, 'arguments': {}, 'status': status,
            'reason': '', 'action': 'observation_query',
            'checked_at': datetime.now(timezone.utc).isoformat(), 'elapsed_ms': 12}


def _raw_text(*rows):
    return '\n'.join(json.dumps(row, ensure_ascii=False) for row in rows)


@pytest.fixture
def site_store(tmp_path, monkeypatch):
    """真实 sqlite 账本 + 真实受保护原文目录，避免只测到手写字典。"""
    engine = create_engine('sqlite:///' + str(tmp_path / 'site.sqlite'))
    Base.metadata.create_all(engine)
    monkeypatch.setattr(run_store, 'SessionLocal', sessionmaker(bind=engine))
    monkeypatch.setattr(run_store.settings, 'PROBE_EVIDENCE_DIR', str(tmp_path / 'evidence'))
    yield engine
    engine.dispose()


def test_site_probe_result_is_stored_next_to_its_tool_artifact(monkeypatch):
    writes = []
    monkeypatch.setattr(run_store, 'add_evidence',
                        lambda *args, **kwargs: writes.append((args, kwargs)) or 'ev-site')
    text = _raw_text(_website(), _artifact())
    events = _record_probe_evidence({'thread_id': 'site-thread'}, text, 'website_check')
    assert len(events) == 1
    assert events[0]['source'] == 'site_probe'
    assert events[0]['kind'] == 'website_check'
    assert events[0]['target_id'] == 'site:https://app.test/'
    assert events[0]['evidence_id'] == 'ev-site'
    assert len(writes) == 1
    assert writes[0][1]['source'] == 'site_probe'
    assert writes[0][0][2] == 'site:https://app.test/'
    assert writes[0][0][3] == 'website_check'


@pytest.mark.parametrize('status', ['failed', 'error', ''])
def test_site_probe_without_success_is_not_stored(monkeypatch, status):
    writes = []
    monkeypatch.setattr(run_store, 'add_evidence', lambda *args, **kwargs: writes.append(args) or 'ev')
    text = _raw_text(_website(), _artifact(status=status))
    assert _record_probe_evidence({'thread_id': 't'}, text, 'website_check') == []
    assert writes == []


def test_site_probe_needs_the_observation_line_immediately_before_the_artifact(monkeypatch):
    writes = []
    monkeypatch.setattr(run_store, 'add_evidence', lambda *args, **kwargs: writes.append(args) or 'ev')
    # 中间夹了别的一行，说明配对关系已被打断，不能把上一行的内容当这次探测的结果。
    text = _raw_text(_website(), {'unrelated': True}, _artifact())
    assert _record_probe_evidence({'thread_id': 't'}, text, 'website_check') == []
    assert writes == []


def test_windows_probe_rows_keep_their_own_source(monkeypatch):
    from src.probe.protocol import evidence
    from src.settings import settings
    writes = []
    monkeypatch.setattr(run_store, 'add_evidence',
                        lambda *args, **kwargs: writes.append((args, kwargs)) or 'ev-host')
    item = evidence(target_id=settings.PROBE_TARGET_ID, operation='resources', payload={'cpu_percent': 3})
    events = _record_probe_evidence({'thread_id': 't'}, json.dumps(item), 'resources')
    assert [event['source'] for event in events] == ['windows_probe']
    assert writes[0][1]['source'] == 'windows_probe'


@pytest.mark.parametrize('tool, operation', [
    ('check_website', 'website_check'), ('check_ports', 'port_check'),
    ('check_service_health', 'service_health'), ('check_api_endpoint', 'api_endpoint')])
def test_every_site_tool_maps_to_its_own_operation(tool, operation):
    payload = {'url': 'https://app.test/', 'reachable': True, 'http_status': 200}
    item = site_evidence(payload, tool_name=tool)
    assert item['operation'] == operation
    assert validate_site_evidence(item, expected_operation=operation)['data_source'] == 'site_probe'


def test_site_evidence_rejects_a_non_site_target():
    payload = {'url': 'https://app.test/', 'reachable': True}
    item = site_evidence(payload, tool_name='check_website')
    item['target_id'] = 'windows-local-01'
    with pytest.raises(Exception):
        validate_site_evidence(item)


def test_stored_site_evidence_reads_back_with_its_original_payload(site_store):
    payload = _website()
    item = site_evidence(payload, tool_name='check_website')
    evidence_id = run_store.add_evidence('site-read-thread', None, item['target_id'],
                                         item['operation'], item, source='site_probe')
    row = run_store.get_evidence('site-read-thread', evidence_id, include_raw=True)
    assert row['source'] == 'site_probe'
    assert row['raw_status'] == 'available'
    assert row['raw']['data_source'] == 'site_probe'
    assert row['raw']['payload'] == payload
    assert row['raw']['raw_hash'] == item['raw_hash'] == raw_hash(payload)


def test_stored_site_evidence_fails_closed_when_the_file_is_tampered(site_store):
    item = site_evidence(_website(), tool_name='check_website')
    evidence_id = run_store.add_evidence('site-tamper-thread', None, item['target_id'],
                                         item['operation'], item, source='site_probe')
    row = run_store.get_evidence('site-tamper-thread', evidence_id)
    path = Path(row['raw_ref'])
    tampered = json.loads(path.read_text(encoding='utf-8'))
    tampered['payload']['http_status'] = 500
    path.write_text(json.dumps(tampered, ensure_ascii=False), encoding='utf-8')
    assert run_store.get_evidence('site-tamper-thread', evidence_id, include_raw=True)['raw_status'] == 'integrity_failed'


def test_site_source_cannot_read_a_windows_probe_file(site_store):
    """来源与原文结构必须一致，否则按 site_probe 声明的行不能读到宿主探测内容。"""
    from src.probe.protocol import evidence
    from src.settings import settings
    host = evidence(target_id=settings.PROBE_TARGET_ID, operation='resources', payload={'cpu_percent': 1})
    evidence_id = run_store.add_evidence('cross-source-thread', None, settings.PROBE_TARGET_ID,
                                         'resources', host, source='site_probe')
    row = run_store.get_evidence('cross-source-thread', evidence_id, include_raw=True)
    assert row['raw_status'] == 'integrity_failed'
