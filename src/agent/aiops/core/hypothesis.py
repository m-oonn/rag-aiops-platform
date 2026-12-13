"""假设空间管理：显式信念表示、log-odds 更新、保护期与状态管理。"""

from __future__ import annotations

from math import exp, log
from typing import Literal, Optional

from pydantic import BaseModel, Field


class Evidence(BaseModel):
    """单次观测对某个假设的证据关系。"""

    source: str = Field(description="来源工具/查询")
    target_hypothesis_id: str = Field(description="目标假设 ID")
    relation: Literal["support", "contradict", "neutral"] = Field(
        description="证据关系：支持/矛盾/中性"
    )
    strength: float = Field(ge=0.0, le=1.0, description="证据强度")
    specificity: float = Field(
        default=1.0,
        ge=0.0,
        le=1.0,
        description="证据特异性：具体组件/复合信号为 1.0，纯泛化症状词降权（默认 1.0）",
    )
    description: str = Field(default="", description="自然语言描述")
    pattern: str = Field(
        default="",
        description="命中的具体模式标识（规则裁判按模式逐条累计时用于去重，LLM 判定为空）",
    )
    step: int = Field(default=0, description="产生证据的步数")


class Hypothesis(BaseModel):
    """一条诊断假设。"""

    id: str = Field(description="唯一标识")
    name: str = Field(description="简短名称，如'CPU 过载'")
    description: str = Field(default="", description="详细描述")
    expected_findings: list[str] = Field(
        default_factory=list,
        description="若该假设为真，预期应观察到的证据",
    )
    contradictions: list[str] = Field(
        default_factory=list,
        description="若该假设为真，不应出现的证据",
    )
    probability: float = Field(default=0.5, ge=0.0, le=1.0)
    birth_step: int = Field(default=0, description="第几步被创建")
    status: Literal["active", "falsified", "confirmed", "dormant"] = Field(
        default="active"
    )
    protection_rounds: int = Field(
        default=0,
        description="剩余保护轮数，防止早期被证据不足误杀",
    )
    falsified_step: Optional[int] = Field(
        default=None,
        description="被淘汰时的步数（供深度回溯重解释复查）",
    )
    reinterpret_count: int = Field(
        default=0,
        description="深度回溯重解释次数（防抖：超过上限后不再复活）",
    )
    status_reason: str = Field(
        default="",
        description="状态说明：为什么保留、待查或因何被排除（供候选排序与报告展示）",
    )
    evidence_log: list[Evidence] = Field(default_factory=list)


class HypothesisManager:
    """管理诊断假设空间，提供信念更新与查询接口。"""

    def __init__(
        self,
        support_strength: float = 1.5,
        contradiction_strength: float = 2.5,
        strong_contradiction_threshold: float = 0.7,
        softmax_temperature: float = 1.0,
    ) -> None:
        self._hypotheses: dict[str, Hypothesis] = {}
        self.support_strength = support_strength
        self.contradiction_strength = contradiction_strength
        self.strong_contradiction_threshold = strong_contradiction_threshold
        # softmax 温度（置信度校准，2026-10-12）：T>1 平滑、T<1 尖锐。
        # 竞争归一时 logits 除以 T。默认 1.0 = 旧行为不变。
        # 用途: 证据真空下 7 条假设先验相近(0.20 vs 0.10), 纯 softmax 会把
        #       微小先验差异放大成 99% 的虚高置信度(实测"0 证据却 99%")。
        #       T>1 让置信度更贴合证据量, 避免过度自信。
        self.softmax_temperature = softmax_temperature

    def add_hypotheses(self, hypotheses: list[Hypothesis]) -> None:
        """安全添加新假设，避免重复覆盖。"""
        for h in hypotheses:
            if h.id not in self._hypotheses:
                self._hypotheses[h.id] = h

    def get_hypothesis(self, hypothesis_id: str) -> Optional[Hypothesis]:
        """按 ID 获取假设。"""
        return self._hypotheses.get(hypothesis_id)

    def get_active_hypotheses(self) -> list[Hypothesis]:
        """返回未被 falsified 的假设。"""
        return [h for h in self._hypotheses.values() if h.status != "falsified"]

    def get_all_hypotheses(self) -> list[Hypothesis]:
        """返回全部假设（含已淘汰），供深度回溯复查。"""
        return list(self._hypotheses.values())

    def get_top_hypotheses(self, k: int = 3) -> list[Hypothesis]:
        """返回概率最高的 k 个假设（仅含 active）。"""
        active = self.get_active_hypotheses()
        sorted_h = sorted(active, key=lambda h: h.probability, reverse=True)
        return sorted_h[:k]

    def rank_candidates(self, k: int = 3) -> list[dict]:
        """按证据质量排序候选，保留低概率但无反证的假设。"""
        return rank_candidates(self._hypotheses.values(), k=k)

    def update_beliefs(self, evidences: list[Evidence]) -> None:
        """应用证据更新所有相关假设的信念。

        **批次内顺序无关**（确定性回放暴露的原始缺陷修复）：
        旧实现逐条应用证据并就地改写 h.probability，同批证据的处理顺序
        影响结果——先处理者先饱和/先触发 falsified，被淘汰的假设随即退出
        竞争归一，使批次顺序成为隐性偏置（606-net 场景 h_dep 反超 h_net
        的原始缺陷）。修复：对同一假设的整批证据，以 log-odds 为累积量
        一次累加换算概率（log-odds 加法可交换 → 序无关），falsified 统一
        在批次末基于**最终概率**判定，归一化仍对批次结束后存活的 active
        假设执行。

        1b 同步证据去重：同一 (source, step, target) 只保留强度最高的一条，
        避免同一步内对同一假设的重复命中被当成独立证据累加、加速饱和。
        1c 竞争归一：仅有多个候选假设时，对全空间按 logit 做 softmax，
        使概率和为 1，正确拉开领先与次选假设的差距；单候选时不归一，
        保持独立性。
        """
        # 已淘汰假设保留新裁判记录供复查，复活前不改变其信念。
        grouped: dict[str, list[Evidence]] = {}
        for ev in self._dedupe(evidences):
            h = self._hypotheses.get(ev.target_hypothesis_id)
            if h is None:
                continue
            h.evidence_log.append(ev)
            if h.status == "falsified":
                continue
            grouped.setdefault(ev.target_hypothesis_id, []).append(ev)

        if not grouped:
            return

        # 中性或零强度观测只留审计记录，不能凭归一化制造新置信度。
        if not any(self._evidence_logit_delta(ev) != 0 for evs in grouped.values() for ev in evs):
            return

        # 2) 批次原子更新：累加 log-odds 后一次性换算概率并统一判定 falsified
        for hid, evs in grouped.items():
            h = self._hypotheses[hid]
            n_contradict = sum(1 for ev in evs if ev.relation == "contradict" and ev.strength > 0)
            has_effect = any(self._evidence_logit_delta(ev) != 0 for ev in evs)

            if has_effect:
                logit = log(
                    max(h.probability, 1e-12) / max(1.0 - h.probability, 1e-12)
                )
                logit += sum(self._evidence_logit_delta(ev) for ev in evs)
                h.probability = self._clamp(1.0 / (1.0 + exp(-logit)))

            # 保护期逻辑：保护轮数 > 0 时，矛盾证据**不得淘汰**假设。
            # 修复(对抗测试 premature_falsify)：之前强矛盾(>=threshold)会穿透保护期
            # 直接把概率压到 <0.05 触发 falsified，单条观测(可能是误报/局部正常)
            # 即可永久淘汰一个假设。现在保护期内矛盾照常更新信念、消耗保护轮数，
            # 但 falsified 判定只在保护轮数耗尽后生效。
            if n_contradict > 0 and h.protection_rounds > 0:
                h.protection_rounds = max(0, h.protection_rounds - n_contradict)

            # 判定 falsified：本批内存在矛盾证据、保护已耗尽且最终概率 < 0.05。
            # 统一在批次末基于最终概率判定，消除"矛盾先处理→当批即淘汰、
            # 后处理→残留"的顺序差异。
            #
            if (
                n_contradict > 0
                and h.protection_rounds <= 0
                and h.probability < 0.05
            ):
                h.status = "falsified"
                h.falsified_step = max(ev.step for ev in evs)
                h.status_reason = (
                    f"保护耗尽后仍有 {n_contradict} 条反证，概率降至 "
                    f"{h.probability:.0%}，判定排除"
                )

        self._normalize_active()

        # 归一化后统一补写“为什么还留着”。概率是互斥归一的结果，低概率不等于被
        # 排除；这里把“低概率但无反证”的候选明确标成待查，避免报告只按概率把它
        # 丢掉，也避免与 falsified 混为一谈。
        for h in self.get_active_hypotheses():
            evs = grouped.get(h.id, [])
            if h.probability < 0.05:
                h.status_reason = (
                    f"概率仅 {h.probability:.0%}，但没有足够强的反证，"
                    "保留为待查候选，不提前排除"
                )
            elif any(ev.relation == "support" and ev.strength > 0 for ev in evs):
                h.status_reason = "本轮获得支持证据，保留参与排序"

    def arbitrate_layer(self, hypothesis_id: str, target_probability: float) -> Optional[dict]:
        """按"因果层 vs 症状层"裁定调整概率，并让其余 active 假设按比例让位。

        证据只决定各假设有多少支持；**根因归到哪一层**是规则问题：变更记录与
        症状同源时变更层是根因层，仅时间共现时变更层只是候选。该调整不改证据、
        不改排序分，只改竞争归一后的概率分布，并保持 active 概率和为 1。
        """
        target = self._hypotheses.get(hypothesis_id)
        if target is None or target.status == "falsified":
            return None
        target_p = self._clamp(target_probability)
        active = self.get_active_hypotheses()
        if len(active) <= 1:
            old = target.probability
            target.probability = target_p
            return {"old": old, "new": target_p}
        others = [h for h in active if h.id != hypothesis_id]
        others_sum = sum(h.probability for h in others)
        if others_sum <= 0:
            return None
        old = target.probability
        if abs(old - target_p) < 1e-6:
            return None
        scale = (1.0 - target_p) / others_sum
        for h in others:
            h.probability = self._clamp(h.probability * scale)
        target.probability = target_p
        return {"old": old, "new": target_p}

    @staticmethod
    def _dedupe(evidences: list[Evidence]) -> list[Evidence]:
        """对重复命中去重：同一 (source, step, target, **relation**) 只保留
        strength 最高的一条。

        **按 relation 区分键**（顺序敏感修复的一部分）：同一观测对同一假设
        同时给出 support 与 contradict 时，二者含义相反、不能视为重复直接
        丢弃——去重只折叠**同关系**的重复命中；跨关系的相反证据保留，由
        update_beliefs 按整批净 log-odds 综合（序无关）。键中不含输入顺序
        信息，去重结果不受证据排列顺序影响。

        **按 pattern 区分键**（证据累计修复）：规则裁判会把同一步日志里的
        多个独立症状按模式逐条产出（1010 的 p99/endpoint/circuit/fallback），
        若仍按 (source, step, target, relation) 折叠，只剩强度最高的一条，
        多症状等于只算一票。加入 pattern 后只折叠**同一个模式**的重复命中。
        """
        best: dict[tuple[str, int, str, str, str], Evidence] = {}
        for ev in evidences:
            key = (ev.source, ev.step, ev.target_hypothesis_id, ev.relation, ev.pattern)
            cur = best.get(key)
            if cur is None or ev.strength > cur.strength:
                best[key] = ev
        return list(best.values())

    def _normalize_active(self) -> None:
        """对全部 active 假设按 logit 做 softmax 竞争归一（使概率和为 1）。

        仅在存在多个候选时生效；单候选(如绝大多数单元测试)保持独立性不动，
        避免破坏『一条假设的概率只由自身证据决定』的语义。

        温度校准（2026-10-12）：logits 先除以 self.softmax_temperature 再 softmax。
        T=1.0 保持旧行为；T>1 平滑分布、抑制"证据真空下的虚高置信度"。
        """
        active = self.get_active_hypotheses()
        if len(active) <= 1:
            return
        logits = [
            log(max(h.probability, 1e-12) / max(1.0 - h.probability, 1e-12))
            for h in active
        ]
        # 温度缩放：T>1 压缩 logits 差异（更平滑）；T<=0 视为 1.0（安全兜底）
        temp = self.softmax_temperature if self.softmax_temperature > 1e-6 else 1.0
        logits = [l / temp for l in logits]
        m = max(logits)
        exps = [exp(l - m) for l in logits]
        total = sum(exps)
        if total <= 0:
            return
        for h, e in zip(active, exps):
            h.probability = self._clamp(e / total)

    def reactivate(
        self, hypothesis_id: str, new_probability: float, protection_rounds: int
    ) -> Optional[Hypothesis]:
        """深度回溯重解释：复活一个已淘汰的假设。

        仅允许 falsified 状态的假设复活；复活后概率重置、重新获得保护期，
        并累计重解释次数（超过上限后不再允许复活，避免反复抖动）。
        """
        h = self._hypotheses.get(hypothesis_id)
        if h is None or h.status != "falsified":
            return None
        h.status = "active"
        h.probability = self._clamp(new_probability)
        h.protection_rounds = max(0, protection_rounds)
        h.reinterpret_count += 1
        return h

    def _evidence_logit_delta(self, evidence: Evidence) -> float:
        """返回单条证据在 log-odds 空间的增量（支持正向、矛盾负向、中性 0）。

        供 update_beliefs 以 log-odds 为累积量做**批次原子**更新：log-odds
        加法可交换，先累加全部增量再一次性换算概率，天然顺序无关。
        """
        if evidence.relation == "support":
            # 特异性只用于报告层候选排序，不进入 log-odds：它不是诊断证据，
            # 乘进信念会改变旧口径，而当前合成场景数据源尚未与 ground truth 打通，
            # 无法干净归因。这里保持旧信念口径，避免排序改造反向污染诊断结论。
            return evidence.strength * self.support_strength
        if evidence.relation == "contradict":
            return -evidence.strength * self.contradiction_strength
        return 0.0

    @staticmethod
    def _clamp(value: float, min_val: float = 0.01, max_val: float = 0.99) -> float:
        """将概率限制在 (min, max) 之间，避免饱和。"""
        return max(min_val, min(max_val, value))


def rank_candidates(hypotheses, k: int = 3) -> list[dict]:
    """按证据质量排序候选，而不是只看归一化概率。

    背景：概率是互斥归一后的结果，多条真实原因同时成立时会被互相稀释；
    只按概率取 top-1 会把"前几个可能是耦合原因"的候选提前丢掉。这里改按
    "特异性支持质量 - 反证惩罚"排序，并保留低概率但无反证的候选。

    接受 Hypothesis 对象或 snapshot dict，返回可直接写进报告/接口的行。
    """
    rows: list[dict] = []
    for item in hypotheses:
        data = item.model_dump() if isinstance(item, Hypothesis) else dict(item)
        evidence_log = data.get("evidence_log") or []
        support = [
            ev for ev in evidence_log
            if (ev.get("relation") if isinstance(ev, dict) else ev.relation) == "support"
            and float((ev.get("strength") if isinstance(ev, dict) else ev.strength) or 0) > 0
        ]
        contradict = [
            ev for ev in evidence_log
            if (ev.get("relation") if isinstance(ev, dict) else ev.relation) == "contradict"
            and float((ev.get("strength") if isinstance(ev, dict) else ev.strength) or 0) > 0
        ]

        def _field(ev, name, default):
            value = ev.get(name, default) if isinstance(ev, dict) else getattr(ev, name, default)
            return default if value is None else value

        support_mass = sum(
            float(_field(ev, "strength", 0.0)) * float(_field(ev, "specificity", 1.0))
            for ev in support
        )
        contradict_mass = sum(float(_field(ev, "strength", 0.0)) for ev in contradict)
        specific_support = sum(
            1 for ev in support if float(_field(ev, "specificity", 1.0)) >= 0.8
        )
        probability = float(data.get("probability") or 0.0)
        status = str(data.get("status") or "active")

        if status == "falsified":
            retention = "excluded"
            reason = data.get("status_reason") or f"已有 {len(contradict)} 条反证，判定排除"
        elif support and not contradict:
            retention = "retained"
            reason = f"有 {len(support)} 条支持、无反证"
        elif support and contradict:
            retention = "retained"
            reason = f"支持 {len(support)} 条、反证 {len(contradict)} 条，尚未排除"
        elif contradict:
            retention = "unresolved"
            reason = f"仅有 {len(contradict)} 条反证、无支持，保留待查"
        else:
            retention = "unresolved"
            reason = "尚无鉴别证据，保留为待查候选"

        rows.append({
            "id": data.get("id"),
            "name": data.get("name") or data.get("description") or data.get("id"),
            "probability": round(probability, 4),
            "status": status,
            "retention": retention,
            "retention_reason": reason,
            "support_count": len(support),
            "contradict_count": len(contradict),
            "specific_support_count": specific_support,
            "support_mass": round(support_mass, 3),
            "contradict_mass": round(contradict_mass, 3),
            # 排序分：特异性支持为主，反证扣分，概率只作为很小的同分裁决项。
            "rank_score": round(support_mass - 0.5 * contradict_mass + 0.05 * probability, 4),
        })

    # 未排除的排前面；同状态下按证据质量，再按概率。
    rows.sort(
        key=lambda r: (r["status"] != "falsified", r["rank_score"], r["probability"]),
        reverse=True,
    )
    return rows[:k]


# 解决动态加载时 Pydantic v2 的前向引用问题
Hypothesis.model_rebuild()
Evidence.model_rebuild()
