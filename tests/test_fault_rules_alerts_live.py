"""Alertmanager 真实实例核对（需 ALERT_EVIDENCE_ENABLED 与 ALERTMANAGER_URL；否则跳过）。"""

import pytest

from src.agent.aiops.collectors.alerts import collect_alerts
from src.settings import settings


@pytest.mark.integration
def test_live_alertmanager_fields():
    if not (settings.ALERT_EVIDENCE_ENABLED and settings.ALERTMANAGER_URL.strip()):
        pytest.skip("未配置 Alertmanager（ALERT_EVIDENCE_ENABLED / ALERTMANAGER_URL）")
    values, notes = collect_alerts()
    if notes and not values:
        pytest.skip(f"Alertmanager 不可用: {notes[0]}")
    assert "x.alert.count_5m" in values
    assert "x.alert.active_count" in values
    assert values["x.alert.count_5m"] <= values["x.alert.active_count"]
