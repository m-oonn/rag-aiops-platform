"""云 API 真实只读核对（需配置只读 AK 与区域；没有则跳过）。"""

import pytest

from src.agent.aiops.collectors.cloud import collect_cloud
from src.settings import settings


@pytest.mark.integration
def test_live_aliyun_readonly_fields():
    if not (settings.CLOUD_EVIDENCE_ENABLED
            and settings.CLOUD_ACCESS_KEY_ID
            and settings.CLOUD_ACCESS_KEY_SECRET
            and settings.CLOUD_REGION):
        pytest.skip("未配置云只读凭据/区域")
    values, notes = collect_cloud()
    if notes and not values:
        pytest.skip(f"云 API 不可用: {notes[0]}")
    assert any(key.startswith(("x.volume.", "x.quota.", "x.iam.", "x.kms.",
                               "x.cloud_api.")) for key in values), values
