"""规则原因合同：把"已定位的故障类型"升级为"可确认的直接原因"。

与既有 direct/registered 原因码并列，不替代。确认要求三条同时成立：
- 对应规则命中且为 D 级；
- 命中引用的证据编号能在本轮落盘证据里找到；
- 至少一条证据原文能逐字定位到约定的见证词，引用的是日志原文而不是规则结论。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import yaml

CAUSE_SPEC = Path(__file__).with_name("causes.yaml")
_CONTRACTS: list["CauseContract"] | None = None


@dataclass(frozen=True)
class CauseContract:
    code: str
    fault_type: str
    subject: str
    witness_tokens: tuple[str, ...]
    conclusion: str
    action: str = ""
    verification: tuple[str, ...] = ()


@dataclass
class ConfirmedCause:
    code: str
    fault_type: str
    subject: str
    conclusion: str
    citations: list[dict]
    witness_token: str
    recommendation: dict

    def as_dict(self) -> dict:
        return {
            "code": self.code,
            "fault_type": self.fault_type,
            "subject": self.subject,
            "conclusion": self.conclusion,
            "evidence": list(self.citations),
            "witness_token": self.witness_token,
            "recommendation": dict(self.recommendation),
        }


class CauseSpecError(ValueError):
    """原因合同写错时不静默跳过，直接报错。"""


def load_contracts(path: Path | None = None) -> list[CauseContract]:
    global _CONTRACTS
    if path is None and _CONTRACTS is not None:
        return _CONTRACTS
    spec_path = Path(path or CAUSE_SPEC)
    data = yaml.safe_load(spec_path.read_text(encoding="utf-8")) or {}
    items = data.get("causes")
    if not isinstance(items, list) or not items:
        raise CauseSpecError(f"{spec_path.name}: causes 必须是非空列表")
    contracts: list[CauseContract] = []
    seen: set[str] = set()
    for raw in items:
        if not isinstance(raw, dict):
            raise CauseSpecError(f"{spec_path.name}: 合同必须是对象")
        code = str(raw.get("code") or "").strip()
        if not code or code in seen:
            raise CauseSpecError(f"{spec_path.name}: 原因码缺失或重复: {code!r}")
        seen.add(code)
        tokens = raw.get("witness_tokens")
        if not isinstance(tokens, list) or not tokens or not all(
                isinstance(token, str) and token for token in tokens):
            raise CauseSpecError(f"{spec_path.name}: {code} 的 witness_tokens 必须是非空字符串列表")
        contracts.append(CauseContract(
            code=code,
            fault_type=str(raw.get("fault_type") or ""),
            subject=str(raw.get("subject") or "目标对象"),
            witness_tokens=tuple(tokens),
            conclusion=str(raw.get("conclusion") or "").strip(),
            action=str(raw.get("action") or "").strip(),
            verification=tuple(str(item) for item in (raw.get("verification") or [])),
        ))
    if path is None:
        _CONTRACTS = contracts
    return contracts


def _record_payload(records: Mapping[str, Any], evidence_id: str) -> str | None:
    row = (records or {}).get(evidence_id)
    if not isinstance(row, dict):
        return None
    payload = row.get("payload")
    if isinstance(payload, str):
        return payload
    if isinstance(payload, dict):
        return json.dumps(payload, ensure_ascii=False)
    return None


def _citations(localization: Mapping[str, Any], contract: CauseContract,
               records: Mapping[str, Any]) -> tuple[list[dict], str]:
    """在命中的证据里逐字找见证词；引用片段取自证据原文。"""
    citations: list[dict] = []
    matched = ""
    for finding in localization.get("findings") or []:
        if finding.get("fault_type_id") != contract.fault_type or finding.get("level") != "D":
            continue
        for evidence_id in finding.get("evidence_ids") or []:
            text = _record_payload(records, evidence_id)
            if not text:
                continue
            lowered = text.lower()
            for token in contract.witness_tokens:
                position = lowered.find(token.lower())
                if position < 0:
                    continue
                quote = text[position:position + len(token)]
                citations.append({"evidence_id": evidence_id, "quote": quote})
                matched = matched or quote
                break
    return citations, matched


def _recommendation(contract: CauseContract, citations: list[dict]) -> dict:
    """确认原因对应的处置建议：可执行、带前提与风险，不冒充已执行。"""
    verification = list(contract.verification) or [
        "处理后复测同一对象：指标/健康检查恢复，接口返回正常。"]
    return {
        "finding_code": contract.code,
        "scope": {"field": contract.subject},
        "action": contract.action or f"按已确认原因处理：{contract.conclusion}",
        "preconditions": ["保留本轮证据与原始日志；修改前备份配置并确认可回退。"],
        "risks": ["重启或修改配置可能中断请求；在维护窗口内执行。"],
        "verification_steps": verification,
    }


def confirm(localization: Mapping[str, Any], records: Mapping[str, Any] | None,
            contracts: list[CauseContract] | None = None) -> list[ConfirmedCause]:
    """按合同确认原因；证据不足一律不确认。"""
    contracts = contracts if contracts is not None else load_contracts()
    records = records or {}
    confirmed: list[ConfirmedCause] = []
    for contract in contracts:
        citations, token = _citations(localization or {}, contract, records)
        if not citations:
            continue
        confirmed.append(ConfirmedCause(
            code=contract.code, fault_type=contract.fault_type, subject=contract.subject,
            conclusion=contract.conclusion, citations=citations, witness_token=token,
            recommendation=_recommendation(contract, citations)))
    return confirmed
