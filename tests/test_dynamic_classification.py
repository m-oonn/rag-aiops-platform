"""DynamicClassificationStrategy / HypothesisManager 单元测试。

覆盖毕设创新点「旁开式动态分类故障诊断机制」的可验证行为，分两组：

A. 信念更新机制（``HypothesisManager``，纯确定性，不依赖 LLM 与关键词）
   - 批次顺序无关性：同一批证据任意排列，结果一致（log-odds 原子更新）
   - 去重语义：同关系重复命中折叠取最大强度；相反关系不折叠、净效应生效
   - 保护期：保护轮数未耗尽时，矛盾证据不得淘汰假设
   - 淘汰判定：保护耗尽且最终概率低于阈值时才置 falsified
   - 竞争归一：多候选按 logit softmax 归一（概率和为 1）；单候选保持独立
   - 深度回溯复活：仅 falsified 可复活，并累计重解释次数

B. 决策规则（``DynamicClassificationStrategy`` + 可编程裁判）
   - 首步初始化 7 条默认假设
   - 计划执行完毕 / 步数上限 / 高置信度 → respond
   - 低置信且计划未毕 → continue
   - 领先假设被矛盾 → replan（旁开）
   - 信念显著跃迁 → replan
   - ``reset()`` 清空内部状态，供同实例复用于下一次诊断

设计说明：
  决策类用例注入 ``ScriptedJudge``（按步号返回预置证据）而非真实关键词裁判，
  使断言只依赖机制逻辑、不依赖关键词表内容，避免"改词表即挂测试"的脆弱性。
"""

import json

import pytest

from src.agent.aiops.core.evidence_judge import EvidenceJudge
from src.agent.aiops.core.hypothesis import Evidence, Hypothesis, HypothesisManager
from src.agent.aiops.state import PlanExecuteState
from src.agent.aiops.strategies.dynamic_classification import (
    DynamicClassificationStrategy,
    _CHANGE_HYPOTHESIS,
    _MAX_STEPS,
    _REPLAN_TRIGGER_DELTA,
    _RESPOND_THRESHOLD,
    _apply_change_layer_arbitration,
    _change_conflict_evidences,
    _change_layer_verdict,
    _evidence_sufficiency_problem,
    _is_knowledge_step,
    _is_summary_step,
    _local_respond,
)

# 默认假设空间的期望构成（与 _DEFAULT_HYPOTHESES 对齐，改动此处即测试失败）
_EXPECTED_HYPOTHESIS_IDS = {
    "h_infra",
    "h_app",
    "h_net",
    "h_config",
    "h_dep",
    "h_container",
    "h_api",
}


# ── 测试替身与构造助手 ────────────────────────────────────


class ScriptedJudge(EvidenceJudge):
    """按步号返回预置证据的裁判替身。

    ``script`` 形如 ``{step: [(hypothesis_id, relation, strength), ...]}``；
    未声明的步号返回空证据（= 该步不产生信念变化），因此可精确控制
    每一步对假设空间的影响。
    """

    def __init__(self, script: dict[int, list[tuple[str, str, float]]] | None = None) -> None:
        super().__init__(llm=None)
        self.script = script or {}

    async def judge_async(  # type: ignore[override]
        self, hypotheses, observation, step: int = 0, source: str = "executor"
    ) -> list[Evidence]:
        return [
            Evidence(
                source=source,
                target_hypothesis_id=hid,
                relation=relation,
                strength=strength,
                step=step,
            )
            for hid, relation, strength in self.script.get(step, [])
        ]


def _state(input_text="CPU 负载过高", plan=None, past_steps=None, response=""):
    """构造最小可用的 PlanExecuteState。"""
    return PlanExecuteState(
        input=input_text,
        plan=plan if plan is not None else [],
        past_steps=past_steps or [],
        response=response,
    )


def _seed(strategy: DynamicClassificationStrategy, specs: list[tuple[str, float, int]]) -> None:
    """把假设空间替换为受控的一组假设（id, probability, protection_rounds）。"""
    strategy.reset()
    strategy.manager.add_hypotheses(
        [
            Hypothesis(id=hid, name=f"假设{hid}", probability=prob, protection_rounds=prot)
            for hid, prob, prot in specs
        ]
    )


def _manager(specs: list[tuple[str, float, int]]) -> HypothesisManager:
    """构造一个预置假设的 HypothesisManager。"""
    manager = HypothesisManager()
    manager.add_hypotheses(
        [
            Hypothesis(id=hid, name=f"假设{hid}", probability=prob, protection_rounds=prot)
            for hid, prob, prot in specs
        ]
    )
    return manager


@pytest.mark.asyncio
@pytest.mark.parametrize('supported', [False, True])
async def test_revival_uses_judged_observations_instead_of_summary_keywords(supported):
    relation = 'support' if supported else 'neutral'
    judge = ScriptedJudge({2: [('lost', relation, 0.8)], 3: [('lost', relation, 0.8)]})
    strategy = DynamicClassificationStrategy(judge=judge)
    _seed(strategy, [('a', 0.3, 2), ('b', 0.2, 2)])
    strategy.manager.add_hypotheses([Hypothesis(id='lost', name='内存故障',
        status='falsified', falsified_step=1, probability=0.01,
        expected_findings=['oom', 'memory'])])
    strategy._consumed_steps = 1
    # 助手摘要与裁判结果相反，不能单靠摘要的词语复活。
    observation = '实际堆容量持续耗尽' if supported else '未发现oom或memory故障'
    past = [('旧检查', '普通结果'), ('检查1', observation)]
    await strategy.decide(_state(plan=['继续检查'], past_steps=past))
    restored = DynamicClassificationStrategy(judge=judge)
    restored.restore_checkpoint(strategy.checkpoint())
    past.append(('检查2', observation))
    await restored.decide(_state(plan=['继续检查'], past_steps=past))
    lost = restored.manager.get_hypothesis('lost')
    assert (lost.status == 'active') is supported
    assert lost.reinterpret_count == int(supported)
    assert len([ev for ev in lost.evidence_log if ev.step > 1]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['spawn', 'reactivate'])
async def test_same_step_belief_matches_final_hypotheses_after_membership_change(change):
    strategy = DynamicClassificationStrategy(judge=ScriptedJudge({
        2: [('revived', 'support', 0.8)], 3: [('revived', 'support', 0.8)]
    } if change == 'reactivate' else {}))
    _seed(strategy, [('a', 0.3, 2), ('b', 0.2, 2)])
    if change == 'reactivate':
        strategy.manager.add_hypotheses([Hypothesis(
            id='revived', name='内存问题', status='falsified', falsified_step=1,
            expected_findings=['oom', 'memory'], probability=0.01)])
    state = _state(input_text='定时任务重叠' if change == 'spawn' else '检查服务',
                   plan=['继续取证', '核对日志'],
                   past_steps=[('旧检查', '普通结果'), ('新检查', 'OOM memory exhausted'),
                               ('复核', '仍存在同样故障')])
    result = await strategy.decide(state)
    expected = {h['id']: h['probability'] for h in result['hypothesis_space']}
    assert ('h_cron_overlap' if change == 'spawn' else 'revived') in expected
    assert result['belief_history'][-1]['probabilities'] == expected
    assert [b['step'] for b in result['belief_history']].count(3) == 1
    restored = DynamicClassificationStrategy(judge=ScriptedJudge())
    restored.restore_checkpoint(strategy.checkpoint())
    reread = await restored.decide(state)
    assert reread['belief_history'] == result['belief_history']
    assert reread['hypothesis_space'] == result['hypothesis_space']


@pytest.mark.asyncio
@pytest.mark.parametrize('terminal,completed', [(False, True), (True, True), (True, False)])
async def test_sidebar_status_tracks_executed_steps_without_another_replan(terminal, completed):
    from src.agent.aiops.strategies.sidebar import SidebarBranch

    strategy = DynamicClassificationStrategy(judge=ScriptedJudge())
    _seed(strategy, [('a', 0.3, 2), ('b', 0.2, 2)])
    strategy._sidebar_branches = [SidebarBranch(id='side-1', target_hypothesis_id='b',
        target_hypothesis_name='假设b', plan=['支线核查'] if completed else ['尚未执行'])]
    state = _state(plan=[] if terminal else ['继续核对'], past_steps=[('支线核查', '普通结果')])
    result = await strategy.decide(state)
    expected = 'completed' if completed else 'abandoned'
    assert result['sidebar_branches'][0]['status'] == expected
    assert strategy.checkpoint()['sidebar_branches'][0]['status'] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize('relation', ['support', 'contradict'])
async def test_zero_strength_evidence_cannot_trigger_protection_or_replanning(relation):
    strategy = DynamicClassificationStrategy(judge=ScriptedJudge({1: [('a', relation, 0.0)]}))
    _seed(strategy, [('a', 0.3, 2), ('b', 0.2, 2)])
    result = await strategy.decide(_state(plan=['继续取证', '核对日志'], past_steps=[('核查', '无信息')]))
    assert 'plan' not in result
    assert not strategy._evidence_seen
    assert strategy.manager.get_hypothesis('a').probability == 0.3


@pytest.mark.asyncio
async def test_parallel_batch_consumes_every_result_once_across_restore():
    from src.agent.aiops.replanner import create_replanner

    class RecordingJudge(ScriptedJudge):
        def __init__(self):
            super().__init__({1: [("h_infra", "support", 0.2)], 2: [("h_app", "support", 0.2)]})
            self.calls = []

        async def judge_async(self, hypotheses, observation, step=0, source="executor"):
            self.calls.append((step, source))
            return await super().judge_async(hypotheses, observation, step, source)

    judge = RecordingJudge()
    strategy = DynamicClassificationStrategy(judge=judge)
    node = create_replanner(strategy)
    state = _state(plan=["继续核对", "继续查日志"], past_steps=[("CPU", "cpu 高"), ("应用", "应用异常")])
    update = await node(state)
    assert judge.calls == [(1, "CPU"), (2, "应用")]
    before = strategy.checkpoint()
    again = await node({**state, "strategy_checkpoint": update["strategy_checkpoint"]})
    assert judge.calls == [(1, "CPU"), (2, "应用")]
    assert again["hypothesis_space"] == update["hypothesis_space"]
    assert strategy.checkpoint()["belief_history"] == before["belief_history"]


@pytest.mark.asyncio
async def test_repeated_history_does_not_count_again():
    judge = ScriptedJudge({1: [("h_infra", "support", 0.4)]})
    strategy = DynamicClassificationStrategy(judge=judge)
    state = _state(plan=["继续检查", "核对日志"], past_steps=[("CPU", "cpu 高")])
    await strategy.decide(state)
    before = strategy.checkpoint()
    restored = DynamicClassificationStrategy(judge=judge)
    restored.restore_checkpoint(before)
    await restored.decide(state)
    assert restored.checkpoint() == before


def _probabilities(manager: HypothesisManager) -> dict[str, float]:
    return {h.id: h.probability for h in manager.get_all_hypotheses()}


# ══════════════════════════════════════════════════════════
# A. 信念更新机制
# ══════════════════════════════════════════════════════════


def test_batch_order_independence():
    """同一批证据无论排列顺序如何，更新后的概率完全一致。

    这是 log-odds 批次原子更新的核心保证：旧实现逐条就地改写概率，
    先处理者先饱和、先淘汰，使批次顺序成为隐性偏置。
    """
    evidences = [
        Evidence(source="s1", target_hypothesis_id="a", relation="support", strength=1.0, step=1),
        Evidence(source="s2", target_hypothesis_id="a", relation="contradict", strength=0.8, step=2),
        Evidence(source="s3", target_hypothesis_id="b", relation="support", strength=0.9, step=1),
        Evidence(source="s4", target_hypothesis_id="b", relation="contradict", strength=0.4, step=3),
        Evidence(source="s5", target_hypothesis_id="a", relation="support", strength=0.6, step=4),
    ]
    specs = [("a", 0.30, 0), ("b", 0.45, 0)]

    forward = _manager(specs)
    forward.update_beliefs(evidences)

    backward = _manager(specs)
    backward.update_beliefs(list(reversed(evidences)))

    pf, pb = _probabilities(forward), _probabilities(backward)
    for hid in ("a", "b"):
        assert pf[hid] == pytest.approx(pb[hid], abs=1e-12), (
            f"假设 {hid} 的概率受证据排列顺序影响: 正序={pf[hid]}, 逆序={pb[hid]}"
        )


@pytest.mark.parametrize('relation,strength', [('neutral', 1.0), ('support', 0.0), ('contradict', 0.0)])
def test_uninformative_observations_do_not_change_existing_beliefs(relation, strength):
    manager = _manager([('a', 0.65, 2), ('b', 0.35, 2)])
    before = _probabilities(manager)
    for step in range(1, 6):
        manager.update_beliefs([Evidence(source='unrelated check', target_hypothesis_id='a',
            relation=relation, strength=strength, step=step)])
        assert _probabilities(manager) == pytest.approx(before)
    assert len(manager.get_hypothesis('a').evidence_log) == 5
    assert manager.get_hypothesis('a').protection_rounds == 2


@pytest.mark.asyncio
async def test_neutral_steps_cannot_trigger_high_confidence_report():
    strategy = DynamicClassificationStrategy(judge=ScriptedJudge({
        step: [('h_app', 'neutral', 0.0)] for step in range(1, 5)}))
    _seed(strategy, [('h_app', 0.65, 2), ('h_dep', 0.35, 2)])
    past = []
    for step in range(1, 5):
        past.append((f'辅助检查{step}', '没有与故障有关的新信息'))
        result = await strategy.decide(_state(plan=['尚未完成的现场检查'], past_steps=past))
        assert not result.get('response'), '无实质新证据不能提高置信度并提前收束报告'
    assert strategy.manager.get_hypothesis('h_app').probability == pytest.approx(0.65)


def test_dedupe_same_relation_keeps_max_strength():
    """同一 (来源, 步号, 目标, 关系) 的重复命中只保留强度最高的一条。"""
    manager = _manager([("a", 0.50, 0)])

    manager.update_beliefs(
        [
            Evidence(source="s", target_hypothesis_id="a", relation="support", strength=0.30, step=1),
            Evidence(source="s", target_hypothesis_id="a", relation="support", strength=0.90, step=1),
        ]
    )

    logged = manager.get_hypothesis("a").evidence_log
    assert len(logged) == 1, "重复命中未折叠为一条"
    assert logged[0].strength == pytest.approx(0.90), "未保留强度更高的那条"


def test_opposite_relations_are_not_deduped():
    """同一观测给出的支持与矛盾证据含义相反，不得互相折叠。"""
    manager = _manager([("a", 0.50, 0)])

    manager.update_beliefs(
        [
            Evidence(source="s", target_hypothesis_id="a", relation="support", strength=0.60, step=1),
            Evidence(source="s", target_hypothesis_id="a", relation="contradict", strength=0.60, step=1),
        ]
    )

    logged = manager.get_hypothesis("a").evidence_log
    assert len(logged) == 2, "相反关系的证据被错误折叠"
    relations = {ev.relation for ev in logged}
    assert relations == {"support", "contradict"}
    # 净效应：矛盾系数(2.5) > 支持系数(1.5)，概率应低于先验
    assert manager.get_hypothesis("a").probability < 0.50


def test_protection_period_blocks_falsification():
    """保护期内矛盾证据照常更新信念，但不得淘汰假设（针对 E1 过早放弃）。"""
    manager = _manager([("a", 0.50, 2)])

    manager.update_beliefs(
        [Evidence(source="s", target_hypothesis_id="a", relation="contradict", strength=1.0, step=1)]
    )

    h = manager.get_hypothesis("a")
    assert h.status == "active", "保护期内的假设被错误淘汰"
    assert h.protection_rounds == 1, "保护轮数未按矛盾命中数消耗"
    assert h.probability < 0.20, "矛盾证据未正常降低概率"


def test_falsification_after_protection_exhausted():
    """保护耗尽后，矛盾证据把概率压到阈值以下才置 falsified。"""
    manager = _manager([("a", 0.10, 0)])

    manager.update_beliefs(
        [Evidence(source="s", target_hypothesis_id="a", relation="contradict", strength=1.0, step=7)]
    )

    h = manager.get_hypothesis("a")
    assert h.status == "falsified"
    assert h.falsified_step == 7, "未记录淘汰步数（深度回溯复查依赖该字段）"


def test_softmax_normalization_over_candidates():
    """多候选时按 logit 竞争归一：概率之和为 1，且保持排序。"""
    manager = _manager([("a", 0.50, 0), ("b", 0.30, 0), ("c", 0.20, 0)])

    manager.update_beliefs(
        [Evidence(source="s", target_hypothesis_id="a", relation="support", strength=0.5, step=1)]
    )

    probs = _probabilities(manager)
    assert sum(probs.values()) == pytest.approx(1.0, abs=1e-9), "竞争归一后概率和不为 1"
    assert probs["a"] > probs["b"] > probs["c"], "归一化破坏了假设排序"


def test_single_candidate_keeps_independence():
    """单候选不参与归一：概率只由自身证据决定（保持独立性语义）。"""
    manager = _manager([("a", 0.30, 0)])

    manager.update_beliefs(
        [Evidence(source="s", target_hypothesis_id="a", relation="support", strength=1.0, step=1)]
    )

    # 期望 = sigmoid(logit(0.30) + 1.0 × support_strength(1.5))
    import math

    expected = 1.0 / (1.0 + math.exp(-(math.log(0.30 / 0.70) + 1.5)))
    assert manager.get_hypothesis("a").probability == pytest.approx(expected, abs=1e-6)


def test_reactivate_falsified_hypothesis():
    """深度回溯复活：falsified → active，重置概率、重获保护期并累计次数。"""
    manager = _manager([("a", 0.10, 0)])

    manager.update_beliefs(
        [Evidence(source="s", target_hypothesis_id="a", relation="contradict", strength=1.0, step=1)]
    )
    assert manager.get_hypothesis("a").status == "falsified"

    restored = manager.reactivate("a", new_probability=0.35, protection_rounds=2)

    assert restored is not None
    assert restored.status == "active"
    assert restored.probability == pytest.approx(0.35)
    assert restored.protection_rounds == 2
    assert restored.reinterpret_count == 1


def test_reactivate_rejects_non_falsified():
    """只有已淘汰的假设可被复活，active 假设调用 reactivate 应返回 None。"""
    manager = _manager([("a", 0.60, 0)])

    assert manager.reactivate("a", new_probability=0.9, protection_rounds=2) is None
    assert manager.get_hypothesis("a").reinterpret_count == 0


def test_falsified_hypothesis_excluded_from_ranking():
    """已淘汰的假设不再进入 active 列表与 top-k 排序。"""
    manager = _manager([("a", 0.80, 0), ("b", 0.10, 0)])

    manager.update_beliefs(
        [Evidence(source="s", target_hypothesis_id="b", relation="contradict", strength=1.0, step=1)]
    )

    assert manager.get_hypothesis("b").status == "falsified"
    assert "b" not in {h.id for h in manager.get_active_hypotheses()}
    assert "b" not in {h.id for h in manager.get_top_hypotheses(k=5)}
    # 全量查询仍需包含被淘汰假设，供深度回溯复查
    assert "b" in {h.id for h in manager.get_all_hypotheses()}


# ══════════════════════════════════════════════════════════
# B. 决策规则
# ══════════════════════════════════════════════════════════


@pytest.fixture
def strategy():
    return DynamicClassificationStrategy(judge=ScriptedJudge())


@pytest.mark.asyncio
async def test_first_decide_initializes_default_hypotheses():
    """首次 decide 应初始化 7 条默认假设，且 id 集合与预期一致。"""
    strategy = DynamicClassificationStrategy(judge=ScriptedJudge())

    await strategy.decide(_state(plan=["检查 CPU"], past_steps=[("检查 CPU", "ok")]))

    active = strategy.manager.get_active_hypotheses()
    assert len(active) == 7
    assert {h.id for h in active} == _EXPECTED_HYPOTHESIS_IDS


@pytest.mark.asyncio
async def test_plan_exhausted_responds():
    """计划为空且已有执行步骤 → 输出诊断报告。"""
    strategy = DynamicClassificationStrategy(judge=ScriptedJudge())

    result = await strategy.decide(
        _state(plan=[], past_steps=[("检查 CPU", "CPU 使用率 95%")])
    )

    assert "response" in result
    assert result["response"].strip()


@pytest.mark.asyncio
async def test_max_steps_forces_respond():
    """达到步数上限 → 强制输出报告（绝对兜底）。"""
    strategy = DynamicClassificationStrategy(judge=ScriptedJudge())
    past_steps = [(f"步骤{i}", "ok") for i in range(_MAX_STEPS)]

    result = await strategy.decide(_state(plan=["继续排查"], past_steps=past_steps))

    assert "response" in result


@pytest.mark.asyncio
async def test_autonomous_investigation_does_not_end_at_legacy_step_cap():
    """自主终端调查不能把旧固定步数上限当成根因结论。"""
    strategy = DynamicClassificationStrategy(judge=ScriptedJudge())
    past_steps = [(f"步骤{i}", "未取得可鉴别证据") for i in range(_MAX_STEPS)]
    state = _state(plan=["继续检查现场"], past_steps=past_steps)
    state["autonomous_investigation"] = True

    result = await strategy.decide(state)

    assert "response" not in result


@pytest.mark.asyncio
async def test_high_confidence_responds():
    """领先假设越过阈值且次选已被充分排除、计划收尾 → respond。"""
    strategy = DynamicClassificationStrategy(judge=ScriptedJudge())
    _seed(
        strategy,
        [("h_infra", 0.86, 0), ("h_app", 0.08, 0), ("h_net", 0.04, 0), ("h_dep", 0.02, 0)],
    )

    result = await strategy.decide(
        _state(plan=["检查网络"], past_steps=[("检查 CPU", "cpu 高"), ("检查内存", "内存高"), ("检查磁盘", "磁盘正常")])
    )

    assert "response" in result
    assert result["response"].strip()


@pytest.mark.asyncio
async def test_low_confidence_continues():
    """概率分布扁平且计划未执行完 → continue（不产出 plan，也不产出 response）。"""
    strategy = DynamicClassificationStrategy(judge=ScriptedJudge())
    _seed(
        strategy,
        [("h_infra", 0.22, 0), ("h_app", 0.21, 0), ("h_net", 0.20, 0), ("h_config", 0.19, 0), ("h_dep", 0.18, 0)],
    )

    result = await strategy.decide(
        _state(plan=["检查内存", "检查磁盘"], past_steps=[("检查 CPU", "cpu 正常")])
    )

    assert "response" not in result, "低置信度不应出报告"
    assert "plan" not in result, "不应触发重新规划"
    assert "hypothesis_space" in result, "continue 需回传最新假设空间快照"


@pytest.mark.asyncio
async def test_leading_hypothesis_contradiction_triggers_replan():
    """领先假设被矛盾证据否定且步数尚少 → replan（旁开）。"""
    strategy = DynamicClassificationStrategy(judge=ScriptedJudge({
        1: [("h_infra", "contradict", 1.0)],
    }))
    _seed(
        strategy,
        [("h_infra", 0.60, 0), ("h_app", 0.15, 0), ("h_net", 0.15, 0), ("h_dep", 0.10, 0)],
    )

    result = await strategy.decide(
        _state(plan=["检查网络", "检查依赖"], past_steps=[("检查 CPU", "cpu 正常，无资源瓶颈")])
    )

    assert "plan" in result, "领先假设被矛盾后未触发旁开式 replan"
    assert result["plan"], "replan 应给出非空验证计划"


@pytest.mark.asyncio
async def test_significant_belief_shift_triggers_replan():
    """信念分布出现 ≥ 阈值的跃迁 → replan。"""
    strategy = DynamicClassificationStrategy(judge=ScriptedJudge({
        2: [("h_app", "support", 1.0)],
    }))
    _seed(
        strategy,
        [("h_infra", 0.25, 0), ("h_app", 0.20, 0), ("h_net", 0.20, 0), ("h_config", 0.20, 0), ("h_dep", 0.15, 0)],
    )

    # 第一步：建立基线（记录 _last_top_prob），此时不应 replan
    baseline = await strategy.decide(
        _state(plan=["检查内存", "检查磁盘"], past_steps=[("检查 CPU", "ok")])
    )
    assert "plan" not in baseline

    # 第二步：应用支持证据，h_app 概率大幅上升（跃迁 ≥ _REPLAN_TRIGGER_DELTA）
    result = await strategy.decide(
        _state(
            plan=["检查内存", "检查磁盘"],
            past_steps=[("检查 CPU", "ok"), ("检查日志", "应用抛异常")],
        )
    )

    top = strategy.manager.get_top_hypotheses(k=1)[0]
    assert top.probability - 0.25 >= _REPLAN_TRIGGER_DELTA, "测试前提不成立：跃迁幅度不足"
    assert "plan" in result, "信念显著跃迁后未触发 replan"


@pytest.mark.asyncio
async def test_reset_clears_state_for_reuse():
    """reset() 应清空假设空间与内部计数，使同一实例可复用于下一次诊断。"""
    strategy = DynamicClassificationStrategy(judge=ScriptedJudge())

    await strategy.decide(_state(plan=["检查 CPU"], past_steps=[("检查 CPU", "cpu 高")]))
    assert strategy.manager.get_active_hypotheses()
    assert strategy._belief_history

    strategy.reset()

    assert strategy.manager.get_active_hypotheses() == []
    assert strategy._belief_history == []
    assert strategy._step_count == 0
    assert strategy._last_top_prob is None
    assert strategy._evidence_seen is False


# ── C. 变更/发布事件的矛盾触发判定（_change_conflict_evidences） ──────────
# 实际取得事件才支持变更线索；时间共现不能反驳症状证据。
# 空查询或查询失败不能排除变更原因。


def test_change_evidence_supports_change_hypothesis():
    """窗口内存在变更 → 对 h_change 判支持。"""
    evs = _change_conflict_evidences(
        "查询最近变更记录", "命中 1 条变更事件: config change by ops", None, 1, "查询变更"
    )
    assert len(evs) == 1
    assert evs[0].target_hypothesis_id == _CHANGE_HYPOTHESIS.id
    assert evs[0].relation == "support"


def test_change_absent_does_not_exclude_unobserved_changes():
    """查询为空仅表示本次未命中，不能排除未采集的变更。"""
    evs = _change_conflict_evidences("查询变更记录", "窗口内无变更记录", None, 1, "查询变更")
    assert evs == []


@pytest.mark.parametrize("result", [
    "正在准备查询", "HTTP 500", "", None,
    "本次查询未命中变更记录；不能据此排除窗口内存在变更",
    {"data_source": "elasticsearch", "total": 0, "changes": []},
    {"data_source": "elasticsearch", "total": 2, "changes": []},
    {"changes": [None, {}]},
    {"error": "HTTP 500", "changes": [{"change_id": "c1"}]},
    {"data_source": "unavailable", "changes": [{"change_id": "c1"}]},
    {"message": "变更记录查询中"},
])
def test_change_step_intent_is_not_observed_event(result):
    assert _change_conflict_evidences("查询变更记录", result, "h_infra", 3, "变更") == []


@pytest.mark.parametrize("wrap", [
    lambda value: value,
    lambda value: json.dumps(value),
    lambda value: [{"type": "text", "text": json.dumps(value)}],
    lambda value: json.dumps([{"type": "text", "text": json.dumps(value)}]),
])
def test_actual_change_records_survive_mcp_wrappers(wrap):
    value = {"data_source": "elasticsearch", "total": 1,
             "changes": [{"change_id": "c1", "description": "调整连接超时"}]}
    evs = _change_conflict_evidences("查询变更记录", wrap(value), "h_infra", 3, "变更")
    assert [(ev.target_hypothesis_id, ev.relation) for ev in evs] == [("h_change", "support")]


@pytest.mark.asyncio
@pytest.mark.parametrize("raw, summary, observed", [
    ({"changes": [], "total": 0}, "命中 1 条变更事件: config change", False),
    ({"changes": [{"change_id": "c1"}], "total": 1}, "已完成查询", True),
])
async def test_change_classification_uses_matching_raw_result(raw, summary, observed):
    strategy = DynamicClassificationStrategy(judge=ScriptedJudge())
    state = _state(plan=["继续核查"], past_steps=[("查询变更记录", summary)])
    state["raw_evidence"] = [("查询变更记录", json.dumps(raw))]
    await strategy.decide(state)
    assert (strategy.manager.get_hypothesis("h_change") is not None) is observed


@pytest.mark.asyncio
async def test_summary_step_keeps_deterministic_change_record():
    """总结步骤里查到的变更记录仍要产出证据，否则变更层裁定永远不触发。"""
    strategy = DynamicClassificationStrategy(judge=ScriptedJudge())
    label = "检索知识库并结合变更情况给出结论"
    state = _state(plan=["继续核查"], past_steps=[(label, "已完成")])
    state["raw_evidence"] = [(label, json.dumps({"changes": [{"change_id": "c1"}]}))]
    await strategy.decide(state)
    assert strategy.manager.get_hypothesis("h_change") is not None


def test_change_unavailable_not_treated_as_absent():
    """变更数据不可用/未取得 → 不产出任何证据(不得当成'无变更'判矛盾)。"""
    for text in ("变更服务不可用", "未取得变更数据", "search_changes 调用失败"):
        evs = _change_conflict_evidences("查询变更记录", text, "h_infra", 3, "查询变更")
        assert evs == [], f"'{text}' 不应被当成无变更"


def test_concurrent_change_does_not_disprove_existing_symptom_evidence():
    """同期发布只提供候选线索，不能推翻真实资源或依赖故障证据。"""
    evs = _change_conflict_evidences(
        "查询变更记录", "命中变更事件: 灰度发布", "h_infra", 3, "查询变更"
    )
    targets = {(e.target_hypothesis_id, e.relation) for e in evs}
    assert (_CHANGE_HYPOTHESIS.id, "support") in targets
    assert targets == {(_CHANGE_HYPOTHESIS.id, "support")}


def test_change_evidence_does_not_contradict_before_two_steps():
    """首步(step_no<2)时不对领先假设判矛盾,避免任意先验导致的误触发。"""
    evs = _change_conflict_evidences(
        "查询变更记录", "命中变更事件: 部署", "h_infra", 1, "查询变更"
    )
    assert evs
    assert all(e.target_hypothesis_id == _CHANGE_HYPOTHESIS.id for e in evs)
    assert all(e.relation == "support" for e in evs)


def test_non_change_step_produces_no_evidence():
    """非变更步骤且结果无变更标记 → 不产出证据(避免污染假设空间)。"""
    evs = _change_conflict_evidences(
        "查询 CPU 指标", "cpu 使用率 96%", "h_infra", 3, "查询 CPU 指标"
    )
    assert evs == []


def test_replan_preserves_pending_change_check():
    """初始计划里的变更核查不能被 replan 重建时挤掉。"""
    strategy = DynamicClassificationStrategy(judge=ScriptedJudge())
    strategy.reset()
    plan = ["查一下服务日志", "查一下最近有没有发布或配置变更"]
    steps = strategy._build_replan([("查指标", "cpu 正常")], plan)
    assert any("变更" in step for step in steps)


# ── C2. 变更层裁定（因果分层，2026-12-12） ─────────────────────
# 同一组证据必须稳定落到同一层：变更内容与症状同源 → 变更层为根因；
# 只有时间共现 → 变更层封顶为候选，不能夺走症状层的根因位。


def _change_result(description: str, change_type: str = "config") -> dict:
    return {"data_source": "elasticsearch", "total": 1, "changes": [{
        "change_id": "chg-1", "change_type": change_type, "description": description,
        "timestamp": "2026-12-11T07:10:05Z", "service": "order-service",
    }]}


def test_change_layer_confirmed_when_change_shares_symptom_concept():
    verdict, concepts = _change_layer_verdict(
        _change_result("调整 JVM 堆参数(-Xmx 2g→1g)并触发索引全量重建"),
        "order-service 出现大量 OOM 告警与 GC 停顿",
    )
    assert verdict == "confirmed" and concepts == ["内存"]


def test_change_layer_parses_double_encoded_tool_return():
    """执行器把工具返回的 JSON 字符串再 dumps 一次，裁定必须能解包。"""
    payload = json.dumps({"changes": [{"change_id": "c1", "change_type": "config",
                                       "description": "调整 JVM 堆参数"}]},
                         ensure_ascii=False)
    verdict, concepts = _change_layer_verdict(json.dumps(payload), "OOM 告警与 GC 停顿")
    assert verdict == "confirmed" and concepts == ["内存"]


def test_change_layer_parses_multiline_tool_returns():
    """一步里拼接多个工具返回（每行一个 JSON）时，也要能找到变更记录。"""
    change = json.dumps([{"type": "text", "text": json.dumps(
        {"changes": [{"change_id": "c1", "change_type": "config",
                      "description": "调整 JVM 堆参数"}]}, ensure_ascii=False)}],
        ensure_ascii=False)
    artifact = json.dumps({"data_source": "tool_execution", "tool": "search_changes"})
    raw = "\n".join([json.dumps("1796975025286"), artifact, change])
    verdict, concepts = _change_layer_verdict(raw, "OOM 告警与 GC 停顿")
    assert verdict == "confirmed" and concepts == ["内存"]


def test_change_layer_correlation_when_change_has_no_shared_concept():
    verdict, concepts = _change_layer_verdict(
        _change_result("常规版本发布: 无结构性变更", change_type="deploy"),
        "order-service 出现大量 OOM 告警与 GC 停顿",
    )
    assert verdict == "correlation" and concepts == []


def test_change_layer_verdict_ignores_unavailable_and_text_hints():
    assert _change_layer_verdict(
        {"data_source": "unavailable", "error": "ES 查询失败", "changes": []},
        "OOM",
    ) == (None, [])
    assert _change_layer_verdict("正在准备查询变更记录", "OOM") == (None, [])


def test_confirmed_change_layer_outranks_symptom_layer():
    manager = HypothesisManager()
    manager.add_hypotheses([
        Hypothesis(id="h_app", name="应用层异常", probability=0.90),
        Hypothesis(id=_CHANGE_HYPOTHESIS.id, name="变更/发布引入", probability=0.33),
    ])
    adjusted = _apply_change_layer_arbitration(manager, "confirmed", ["内存"])
    assert adjusted and adjusted["new"] > 0.90
    assert manager.get_hypothesis(_CHANGE_HYPOTHESIS.id).probability > \
        manager.get_hypothesis("h_app").probability


def test_correlation_only_change_layer_capped_below_conclusion_floor():
    manager = HypothesisManager()
    manager.add_hypotheses([
        Hypothesis(id="h_app", name="应用层异常", probability=0.10),
        Hypothesis(id=_CHANGE_HYPOTHESIS.id, name="变更/发布引入", probability=0.90),
    ])
    adjusted = _apply_change_layer_arbitration(manager, "correlation", [])
    assert adjusted and adjusted["new"] == 0.35
    total = sum(h.probability for h in manager.get_active_hypotheses())
    assert abs(total - 1.0) < 0.02


# ── D. 证据不足时的诚实声明（_evidence_sufficiency_problem / _local_respond） ──
# 纪律: 关键证据源(日志)缺失时,不得把并列猜测伪装成"已锁定根因"。


def test_sufficiency_problem_detects_missing_log_source():
    note = _evidence_sufficiency_problem([("查询日志", "工具 'search_log' 不存在,跳过")])
    assert note and "日志证据缺失" in note


def test_sufficiency_problem_detects_degraded_local_copy():
    note = _evidence_sufficiency_problem([("查询日志", "已降级读取本地副本降级(local_cache)")])
    assert note and ("降级" in note or "本地副本" in note)


def test_sufficiency_problem_none_when_log_present():
    assert _evidence_sufficiency_problem([("查询日志", "命中 3 条日志: OOM")]) is None


def test_local_respond_flags_uncertain_when_evidence_missing():
    """证据缺失 + 高概率 → 结论应标注为'推测',不伪装成确定结论。"""
    note = "日志证据缺失(检索工具不可用), 2 步观测中日志步骤无法取证"
    state = {"input": "服务异常", "plan": [], "past_steps": [("检查服务", "5xx 上升")], "response": ""}
    space = [{"id": "h_app", "name": "应用层异常", "probability": 0.80}]
    report = _local_respond(state, space, note)["response"]
    assert "推测" in report
    assert "日志证据缺失" in report


def test_local_respond_marks_degraded_source_as_auditable():
    """降级来源(本地副本)证据真实 → 输出结论但标注可审计。"""
    note = "日志证据来自本地降级副本(日志服务不可达), 2 步观测中日志步骤已本地兜底"
    state = {"input": "服务异常", "plan": [], "past_steps": [("查询日志", "OOM")], "response": ""}
    space = [{"id": "h_app", "name": "应用层异常", "probability": 0.80}]
    report = _local_respond(state, space, note)["response"]
    assert "本地副本" in report
    assert "复核" in report

# ── E. 证据门控扩展到多来源 + 报告不再自相矛盾 (2026-12-08) ──

def test_sufficiency_problem_detects_all_empty_observations():
    """整轮每步都只是"没查到" → 判为观测空洞, 说明必须指出把握来自先验。"""
    past = [
        ("检查端口", "端口 6988 未取得数据"),
        ("查询日志", "没有查到匹配的记录"),
        ("检索话题", "搜索词「database OR redis」没有查到匹配的记录"),
    ]
    note = _evidence_sufficiency_problem(past)
    assert note and "先验" in note
    assert "3 步" in note


def test_sufficiency_problem_lists_absent_sources():
    """可用性快照里缺席的来源要写进说明, 不只说"没数据"。"""
    availability = [
        {"source": "probe", "label": "站点/端口/接口探测", "available": False},
        {"source": "logs", "label": "日志(Elasticsearch)", "available": False},
        {"source": "metrics", "label": "指标(Prometheus)", "available": True},
    ]
    note = _evidence_sufficiency_problem([("检查端口", "未取得")], availability)
    assert note and "站点/端口/接口探测" in note and "日志" in note
    assert "指标" not in note


def test_sufficiency_problem_none_when_any_step_has_data():
    """只要有一步拿到真实数据, 就不算空洞。"""
    past = [("检查端口", "未取得"), ("查询指标", "cpu 使用率 36.1%")]
    assert _evidence_sufficiency_problem(past) is None


def test_sufficiency_problem_metric_only_is_not_missing():
    """纯指标诊断：有 data_points/statistics 就不是证据缺失（202-infra 回归）。"""
    metric = ('{"metric_name": "CPU使用率", "data_points": [{"value": 98.0}], '
              '"statistics": {"count": 1, "max": 98.0}, '
              '"summary": "CPU使用率偏高：资源使用率高"}')
    note = _evidence_sufficiency_problem([("查询 CPU 指标", metric)])
    assert note is None


def test_sufficiency_problem_log_rows_override_failed_topic_lookup():
    """一个日志步骤主题不存在，另一个步骤真拿到了日志 → 不判整体缺失。"""
    past = [
        ("查询日志主题", "主题 blind-svc 不存在"),
        ("查询日志", '{"logs": [{"level": "ERROR", "message": "dial tcp failed"}]}'),
    ]
    assert _evidence_sufficiency_problem(past) is None


def test_sufficiency_problem_empty_log_rows_still_missing():
    """日志条目为 0 且无其它数据 → 仍然是空洞。"""
    note = _evidence_sufficiency_problem([("查询日志", '{"logs": []}')])
    assert note and "先验" in note


def test_summary_step_is_not_observation():
    """汇总/结论步骤是模型自述，不能当现场证据参与裁判。"""
    assert _is_summary_step("汇总以上证据，给出根因判断和诊断结论")
    assert _is_summary_step("综合判断当前故障层级")
    assert not _is_summary_step("查看 blind-svc 最近 15 分钟的日志")


def test_knowledge_step_is_not_observation():
    """知识库检索是参考资料，不能把手册里的故障词当现场证据。"""
    assert _is_knowledge_step("检索知识库里关于接口变慢的排查经验")
    assert _is_knowledge_step("search_knowledge_base: CPU 高怎么排查")
    assert not _is_knowledge_step("查看 blind-svc 的 ERROR 日志")


def test_sufficiency_problem_support_evidence_overrides_log_failure():
    """top 假设已有正向支持证据时，日志来源缺席不再把结论降级；缺席由报告单独标注。"""
    past = [("查询日志", "主题 blind-svc-log 不存在")]
    assert _evidence_sufficiency_problem(past, has_support_evidence=True) is None


def test_sufficiency_problem_support_evidence_overrides_all_empty():
    past = [("检查端口", "未取得"), ("查询日志", "没有查到匹配的记录")]
    assert _evidence_sufficiency_problem(past, has_support_evidence=True) is None


def test_local_respond_does_not_list_top_as_unsupported():
    """top 假设不能同时出现在"其他可能"里, 也不能把并列候选说成已排除。"""
    state = {"input": "服务异常", "plan": [], "past_steps": [("检查服务", "5xx 上升")], "response": ""}
    space = [
        {"id": "h_dep", "name": "外部依赖故障", "probability": 0.93},
        {"id": "h_net", "name": "网络/连通性问题", "probability": 0.04},
        {"id": "h_api", "name": "接口/端点异常", "probability": 0.03},
    ]
    report = _local_respond(state, space)["response"]
    tail = report.split("## 其他可能（目前证据不支持）")[1]
    assert "外部依赖故障" not in tail
    assert "网络/连通性问题" in tail


def test_local_respond_flat_candidates_are_not_called_unsupported():
    """top 未达置信阈值时, 并列候选不是"证据不支持", 而是尚未区分。"""
    state = {"input": "服务异常", "plan": [], "past_steps": [("检查服务", "5xx 上升")], "response": ""}
    space = [
        {"id": "h_infra", "name": "基础设施/资源瓶颈", "probability": 0.20},
        {"id": "h_app", "name": "应用层异常", "probability": 0.18},
    ]
    report = _local_respond(state, space)["response"]
    assert "## 其他可能（当前并列，尚未区分）" in report
    assert "## 其他可能（目前证据不支持）" not in report


def test_local_respond_does_not_claim_evidence_when_all_steps_empty():
    """整轮没有可核对数据时, 结尾不能宣称"基于本次真实采集的证据"。"""
    state = {"input": "服务异常", "plan": [],
             "past_steps": [("翻日志", "没有查到匹配的记录，成功查询 0 条")], "response": ""}
    space = [{"id": "h_dep", "name": "外部依赖故障", "probability": 0.31}]
    report = _local_respond(state, space)["response"]
    assert "没有拿到可核对的现场数据" in report
    assert "都基于本次真实采集的证据" not in report


# ── F. 归一化陷阱: 零支持的假设不能靠 softmax 胜出 (2026-12-08) ──

def test_local_respond_rejects_top_without_support_evidence():
    """top 概率高但信念日志里没有任何 support → 不能写成根因结论。

    真实事故 web-c86594b3: 全部假设 support 为空, 容器问题只因其余假设被泛词
    contradictions 压低, softmax 后浮到 0.695 被当成结论。
    """
    state = {"input": "服务异常", "plan": [], "past_steps": [("检查服务", "5xx 上升")], "response": ""}
    space = [{"id": "h_container", "name": "容器问题", "probability": 0.695,
              "evidence_log": [{"relation": "contradict", "strength": 0.5, "step": 4}]},
             {"id": "h_infra", "name": "基础设施/资源瓶颈", "probability": 0.102,
              "evidence_log": [{"relation": "contradict", "strength": 0.55, "step": 4}]}]
    result = _local_respond(state, space)
    report = result["response"]
    assert "## 结论（未获支持）" in report
    assert "最像是" not in report
    assert '"conclusion_state": "no_support"' in report


def test_local_respond_accepts_top_with_support_evidence():
    """有真实支持证据时, 高概率照常给结论(门禁只挡"零支持")。"""
    state = {"input": "服务异常", "plan": [], "past_steps": [("检查服务", "5xx 上升")], "response": ""}
    space = [{"id": "h_dep", "name": "外部依赖故障", "probability": 0.72,
              "evidence_log": [{"relation": "support", "strength": 0.8, "step": 2},
                               {"relation": "contradict", "strength": 0.5, "step": 4}]}]
    result = _local_respond(state, space)
    report = result["response"]
    assert "## 结论（未获支持）" not in report
    assert "最像是 **外部依赖故障**" in report
    assert '"conclusion_state": "conclusive"' in report


def test_local_respond_tolerates_space_without_evidence_log():
    """旧快照/手工构造的假设 dict 没有 evidence_log 键时不做门禁, 保持原行为。"""
    state = {"input": "服务异常", "plan": [], "past_steps": [("检查服务", "5xx 上升")], "response": ""}
    space = [{"id": "h_app", "name": "应用层异常", "probability": 0.80}]
    report = _local_respond(state, space)["response"]
    assert "## 结论（未获支持）" not in report
    assert "最像是 **应用层异常**" in report


def test_local_respond_does_not_claim_evidence_when_top_unsupported():
    """观测存在但没一条支持 top 时, 结尾不能说"都基于本次真实采集的证据"。

    round9 真实页面: 报告已写「结论（未获支持）」，结尾却仍宣称基于真实证据，
    同一份报告自相矛盾。
    """
    state = {"input": "服务异常", "plan": [], "past_steps": [("检查端口", "端口均在监听")], "response": ""}
    space = [{"id": "h_infra", "name": "基础设施/资源瓶颈", "probability": 0.22,
              "evidence_log": [{"relation": "contradict", "strength": 0.55, "step": 2}]},
             {"id": "h_net", "name": "网络/连通性问题", "probability": 0.22,
              "evidence_log": [{"relation": "contradict", "strength": 0.55, "step": 2}]}]
    report = _local_respond(state, space)["response"]
    assert "## 结论（未获支持）" in report
    assert "都基于本次真实采集的证据" not in report
    assert "不是根因结论" in report
