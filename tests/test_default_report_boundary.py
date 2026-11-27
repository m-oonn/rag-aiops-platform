from unittest.mock import AsyncMock

import pytest

from src.agent.aiops.strategies import default


@pytest.mark.asyncio
@pytest.mark.parametrize('model_failure', [False, True])
async def test_default_report_keeps_source_limitations_even_when_model_omits_them(monkeypatch, model_failure):
    monkeypatch.setattr(default, 'create_agent_llm', lambda **kwargs: object())
    invoke = AsyncMock(side_effect=ValueError('invalid model output')) if model_failure else AsyncMock(
        return_value=default.Response(response='已检查当前网页。'))
    monkeypatch.setattr(default, 'ainvoke_structured', invoke)
    state = {'input': '检查服务', 'plan': [], 'past_steps': [('网页', 'HTTP 200')],
             'evidence_source_availability': [
                 {'source': 'logs', 'label': '日志', 'available': False, 'status': 'unavailable'},
                 {'source': 'metrics', 'label': '指标', 'available': True, 'status': 'registered'}]}
    result = await default.DefaultReplanStrategy().decide(state)
    assert '日志：缺席' in result['response']
    assert '指标：已注册（未核验）' in result['response']
    if not model_failure:
        assert '日志：缺席' in str(invoke.call_args.args[3])


@pytest.mark.asyncio
@pytest.mark.parametrize('response', ['', '  \n\t'])
async def test_empty_model_report_uses_collected_results_before_appending_references(monkeypatch, response):
    monkeypatch.setattr(default, 'create_agent_llm', lambda **kwargs: object())
    monkeypatch.setattr(default, 'ainvoke_structured', AsyncMock(return_value=default.Response(response=response)))
    result = await default.DefaultReplanStrategy().decide({'input': '检查服务', 'plan': [],
        'past_steps': [('网页核查', '响应503，请求未完成')],
        'evidence_source_availability': [{'source': 'logs', 'label': '日志', 'available': False}]})
    assert '网页核查' in result['response']
    assert '503' in result['response']
    assert '日志：缺席' in result['response']
