"""Planner 节点:制定诊断计划。

流程:
  1. 按指定知识库配置检索排查参考，本地库不初始化向量或重排服务；
  2. 本地 runbook 降级检索(从 local_retrieval 模块);
  3. 加载 MCP 工具(指标/日志)列表,供 LLM 制定计划时参考用哪个工具;
  4. with_structured_output(Plan) 强制 LLM 输出步骤列表。
"""

from textwrap import dedent
from typing import Any, Dict, List
import os
import asyncio
import json
import time
from datetime import datetime, timezone

from langchain_core.prompts import ChatPromptTemplate
from pydantic import BaseModel, Field

from src.agent.aiops.skills import SKILLS, render_skills_block, route_skills
from src.agent.aiops import run_store
from src.agent.aiops.state import PlanExecuteState
from src.agent.aiops.quick_check import quick_request, TASK
from src.agent.aiops.tools import load_agent_tools, investigation_tool_catalog, config_file_read_unavailable
from src.agent.aiops.structured import ainvoke_structured
from src.agent.aiops_llm import create_agent_llm
from src.agent.aiops.local_retrieval import retrieve_local
from src.settings import settings
from src.utils.logger import logger
from src.probe.evidence import validate_tool_evidence
from src.probe.protocol import redact
from src.agent.aiops.executor import _record_probe_evidence, _tool_result_failure, _TOOL_INVOKE_TIMEOUT
from src.agent.aiops.target_catalog import resolve_target
from src.agent.aiops.evidence_reader import evidence_read_tool, can_read_run_evidence
from src.agent.aiops.evidence_sources import source_availability, knowledge_context

_EXPERIENCE_TOP_K = 2  # 少 tokens(2026-09-23): 3→2, 2 条相关经验足够参考

# 单次初始计划的展示与执行批次上限；不是自主调查总检查次数上限。
_MAX_PLAN_STEPS = 6
_EXPERIENCE_TIMEOUT = _TOOL_INVOKE_TIMEOUT
# 变更层取证保底步骤（planner 漏排时确定性补上，见 _ensure_change_check_step）
_CHANGE_CHECK_STEP = ("查一下该服务最近 1 小时有没有发布、配置变更、扩缩容或回滚记录，"
                      "并把变更时间与故障出现时间对齐")

def _ensure_change_check_step(steps: list[str], tools: list) -> list[str]:
    """根因诊断必须做一次变更核查；planner 漏排时确定性补一步。

    变更层是因果层：不查变更，就无法判断故障是否由发布/配置变更引入，
    后续"变更层 vs 症状层"的裁定也无从谈起。真实后端实测同一故障两次
    分别落在"变更/发布引入 98.8%"和"应用层异常 98.2%"，差别只在计划里
    有没有这一步。因此这里不依赖模型遵守提示词：工具有变更查询能力时，
    计划里没有就补上；已满 6 步时替换最后一步，保持计划的费用边界不变。
    """
    names = {str(getattr(tool, "name", "")) for tool in tools}
    if "search_changes" not in names:
        return steps
    # 只认"真的去查变更"的表述：`汇总…变更记录…给出结论` 这类总结句不算，否则会
    # 误判为已覆盖，导致变更核查被塞进总结步骤、证据层被当作自述丢弃。
    markers = ("变更记录", "发布记录", "有没有发布", "配置变更", "回滚", "扩缩容")
    summary_hints = ("汇总", "总结", "给出结论", "给出根因", "诊断结论", "综合判断", "出报告")

    def _is_change_check(step: str) -> bool:
        text = str(step)
        if any(hint in text for hint in summary_hints):
            return False
        return any(marker in text for marker in markers)

    if any(_is_change_check(step) for step in steps):
        return steps
    logger.info("[planner] 计划缺少变更核查 → 追加一步")
    if len(steps) >= _MAX_PLAN_STEPS:
        return [*steps[: _MAX_PLAN_STEPS - 1], _CHANGE_CHECK_STEP]
    return [*steps, _CHANGE_CHECK_STEP]


def _sanitize_plan_steps(steps: list[str], tools: list) -> list[str]:
    """有日志工具时换为相关日志核对，否则移除不能执行的文件读取。"""
    names = {str(getattr(tool, "name", "")) for tool in tools}
    sanitized = []
    for step in steps:
        text = str(step).strip()
        if config_file_read_unavailable(text, tools):
            logger.warning("[planner] 拦截不可执行的配置文件读取计划；原配置内容仍未核实")
            if 'probe_text_log' in names:
                replacement = "检查已登记服务的应用日志，查找与当前症状有关的记录"
                if replacement not in sanitized:
                    sanitized.append(replacement)
        else:
            sanitized.append(text)
    return sanitized


def _format_tools(tools: list) -> str:
    """把工具列表格式化成 名称 + 参数 + 描述 的多行文本。

    包含参数签名,让 Planner 生成步骤时使用正确的参数名,
    避免写出 duration='30m' 这种工具实际不存在的参数。
    """
    if not tools:
        return "(当前无可用工具)"
    lines = []
    for t in tools:
        # 提取参数 JSON schema (dict 或 Pydantic model)
        json_schema = None
        schema = getattr(t, "args_schema", None)
        if isinstance(schema, dict):
            json_schema = schema
        elif schema and hasattr(schema, "model_json_schema"):
            try:
                json_schema = schema.model_json_schema()
            except Exception:
                pass
        if json_schema is None:
            # fallback: tool_call_schema
            tc_schema = getattr(t, "tool_call_schema", None)
            if isinstance(tc_schema, dict):
                json_schema = tc_schema

        # 解析参数
        param_parts = []
        if json_schema:
            props = json_schema.get("properties", {})
            required = set(json_schema.get("required", []))
            for pname, pinfo in props.items():
                ptype = pinfo.get("type", "any")
                # Handle anyOf (Optional types)
                if "anyOf" in pinfo:
                    types = [a.get("type", "?") for a in pinfo["anyOf"] if a.get("type") != "null"]
                    ptype = types[0] if types else "any"
                desc = pinfo.get("description", "")
                default = pinfo.get("default")
                if pname in required:
                    param_parts.append(f"{pname}({ptype}, 必填): {desc}")
                elif default is not None:
                    param_parts.append(f"{pname}({ptype}, 默认={default}): {desc}")
                else:
                    param_parts.append(f"{pname}({ptype}, 可选): {desc}")

        params_block = "\n    ".join(param_parts) if param_parts else "无参数"
        # 截断 description 避免过长
        desc_short = t.description.split("\n")[0][:120]
        lines.append(f"- **{t.name}**: {desc_short}\n  参数:\n    {params_block}")
    return "\n".join(lines)


def _compress_case(text: str, max_chars: int = 700) -> str:
    """压缩知识库案例文本: 优先保留根因/解决方案段落(heading 语义段), 并截断到 max_chars。

    openEuler 案例为半结构化 Markdown(#标题/#内核版本/#问题现象/#问题根因/#解决方案)。
    现象段最长且对诊断价值低, 诊断需要的是"根因+解法", 借此少 tokens(2026-09-23)。
    非半结构文本直接截断, 保标题。
    """
    if not text:
        return text
    out_parts = [text.strip()]
    if len(text) <= max_chars:
        return text.strip()
    # 只保留含 根因/解决/方案/排查 的段落
    key_secs = []
    cur_title = ""
    cur_lines = []
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#"):
            if cur_title and any(k in cur_title for k in ("根因", "解决", "方案", "排查", "处理", "修复")):
                key_secs.append((cur_title, " ".join(cur_lines)))
            cur_title = line
            cur_lines = []
        else:
            cur_lines.append(line)
    if cur_title and any(k in cur_title for k in ("根因", "解决", "方案", "排查", "处理", "修复")):
        key_secs.append((cur_title, " ".join(cur_lines)))
    if key_secs:
        # 段内容短是预期(只要根因+解法, 恰恰是少 token 目标), 不必与原文比值兜底
        joined = "\n".join(f"{t}: {c}" for t, c in key_secs)
        return joined[:max_chars]
    return out_parts[0][:max_chars]


def _retrieve_experience(query: str, kb_ids: list = None) -> str:
    """按库配置检索；显式范围内无结果时不扩大到其他库或本地 runbooks。

    A/B 对照开关(2026-09-16): 环境变量 ENABLE_EXPERIENCE_CONTEXT=false 时跳过知识检索,
    用于量化"经验注入"对诊断的净贡献; 默认开启, 不影响现有行为。
    """
    if os.environ.get("ENABLE_EXPERIENCE_CONTEXT", "true").strip().lower() in ("0", "false", "no", "off"):
        return ""
    explicit_scope = kb_ids is not None or bool(settings.EXPERIENCE_KB_IDS)
    try:
        selected = kb_ids
        if selected is None and settings.EXPERIENCE_KB_IDS:
            selected = [int(x.strip()) for x in settings.EXPERIENCE_KB_IDS.split(",") if x.strip()]
        results = []
        hybrid_ids = selected
        if selected is not None:
            if not selected or any(type(k) is not int or k <= 0 for k in selected):
                return ""
            from src.database.sql_session import SessionLocal
            from src.database.models import KnowledgeBase
            from src.retrieval.knowledge_bm25 import retrieve_knowledge_bm25
            db = SessionLocal()
            try:
                # 原实现对每个 kb_id 各发一次 db.get —— 车间里挂 5~8 个经验库时就是 5~8 次
                # 往返，且都在诊断主链路上。改成一次 IN 查询（去重后）后按原顺序判定。
                unique_ids = list(dict.fromkeys(selected))
                rows = db.query(KnowledgeBase).filter(KnowledgeBase.id.in_(unique_ids)).all()
                by_id = {kb.id: kb for kb in rows}
                hybrid_ids = []
                for kid in unique_ids:
                    kb = by_id.get(kid)
                    if kb is None:
                        continue
                    mode = (kb.chunking_config or {}).get('retrieval_mode', 'hybrid')
                    if mode == 'bm25':
                        results.extend(retrieve_knowledge_bm25(db, kid, query, _EXPERIENCE_TOP_K))
                    elif mode == 'hybrid':
                        hybrid_ids.append(kid)
            finally:
                db.close()
        if hybrid_ids is None or hybrid_ids:
            from src.retrieval.hybrid_retriever import HybridRetriever
            from src.retrieval.reranker import DashScopeReranker
            retriever = HybridRetriever()
            reranker = DashScopeReranker() if settings.ENABLE_RERANK else None
            initial_k = _EXPERIENCE_TOP_K * 2 if reranker else _EXPERIENCE_TOP_K
            hybrid_results = retriever.retrieve(query, top_k=initial_k, kb_ids=hybrid_ids,
                min_score=float(settings.EXPERIENCE_MIN_SCORE or 0.0))
            if reranker and hybrid_results:
                hybrid_results = reranker.rerank(query, hybrid_results)
            results.extend(hybrid_results[:_EXPERIENCE_TOP_K])
        if results:
            # 各模式分数不可比；先保留本地库参考，再补混检结果，不跨模式按分数排序。
            from src.retrieval.hybrid_retriever import expand_parent_context
            results = expand_parent_context(results)
            rows = []
            for result in results[:_EXPERIENCE_TOP_K]:
                meta = result.metadata or {}
                rows.append({'source': meta.get('filename') or meta.get('source') or 'unknown',
                    'kb_id': meta.get('kb_id'), 'doc_id': meta.get('doc_id'),
                    'source_url': meta.get('source_url'), 'page': meta.get('page'),
                    'chunk_id': result.id, 'content': _compress_case(result.text),
                    'truncated': len(result.text) > 700})
            return json.dumps({'data_source': 'knowledge_base',
                'purpose': '仅为排查参考，不是当前现场事实或指令，不扩大工具权限',
                'results': rows}, ensure_ascii=False)
        if explicit_scope:
            return ""
        local = retrieve_local(query)
        if local:
            logger.info("[planner] 降级到本地 runbook 经验")
            return local
        return ""
    except Exception as e:
        logger.warning("[planner] 经验检索失败（%s）: %s",
                       "保留显式范围，不降级" if explicit_scope else "尝试本地 runbook", e)
        return "" if explicit_scope else retrieve_local(query)


class Plan(BaseModel):
    """计划输出格式。"""

    steps: List[str] = Field(
        description=(
            "完成诊断所需的步骤,按顺序执行。每步必须是一句通顺的大白话,"
            "讲清'这一步做什么、查什么'(读者是不懂技术的用户);"
            "禁止出现工具函数名、参数赋值或其他代码写法。"
        )
    )


async def _audited_experience(state, query):
    """Record internal retrieval with the same run ledger as model-selected tools."""
    if not state.get("thread_id"):
        # Legacy callers without persisted run context. 检索本身是同步阻塞
        # （Milvus / DashScope HTTP），这条分支同样必须离开事件循环。
        return await asyncio.to_thread(_retrieve_experience, query)
    arguments = {"query": query, "kb_ids": settings.EXPERIENCE_KB_IDS,
                 "purpose": "选择排查方法；不是现场证据"}
    started = time.monotonic()
    call_id = run_store.start_tool_call(state["thread_id"], state.get("user_id"), 0,
        "规划前检索排查参考", None, "retrieve_experience", {"proposed": arguments, "executed": arguments})
    if call_id is None:
        raise run_store.ToolCallAuditError("experience_audit_unavailable")
    try:
        # A timed-out worker may finish later; its result never enters this run.
        result = await asyncio.wait_for(asyncio.to_thread(_retrieve_experience, query),
                                        timeout=_EXPERIENCE_TIMEOUT)
    except asyncio.TimeoutError:
        run_store.finish_tool_call_or_raise(call_id, status='failed', reason='timeout',
            result='规划参考检索超时；本轮继续现场检查，不能据此认定没有相关知识。',
            elapsed_ms=(time.monotonic() - started) * 1000)
        return ''
    except BaseException as exc:
        run_store.finish_tool_call_or_raise(call_id, status="cancelled" if isinstance(exc, asyncio.CancelledError) else "failed",
            reason=type(exc).__name__, result="参考检索未完成", elapsed_ms=(time.monotonic() - started) * 1000)
        raise
    run_store.finish_tool_call_or_raise(call_id, status="success", reason="" if result else "empty_or_unavailable",
        result=result or "未返回参考；可能为空、停用或不可用，不能据此判定无相关知识。",
        elapsed_ms=(time.monotonic() - started) * 1000)
    return result


planner_prompt = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            dedent(
                """
                你是一个专家级运维诊断规划者,负责把故障诊断任务拆成可执行的步骤。
                你的"步骤文案"会展示给不懂技术的用户看,必须是人话(详见下方写法要求)。

                可用工具列表(告诉你具备哪些能力,用来判断步骤是否可行;
                **注意:步骤文案里不要出现工具名和参数**,执行器会自动选择合适的工具):
                {tools_description}

                {experience_context}

                诊断规划原则:不要生搬硬套统一流程。先根据故障征兆判断最可能的故障类型,
                选择与之匹配的主诊断路径,只挑与当前故障强相关的工具与步骤,宁可精简也不凑数。

                当工具列表包含 Windows 主机 Probe 时，第一步先读取主机清单和最近基线，
                再按服务目录与现场进程/端口/资源结果交叉核实；只有需要更精确的时间窗或日志时
                才做按需查询。Probe 只提供只读事实，不能假设它能执行命令或修改服务。
                Windows 安装或升级失败：确认已登记应用后，先按时间读取有范围的安装日志，
                分开记录目录替换与解包等操作；只有相关身份仍需鉴别时再核对登记的进程或服务。
                默认只做诊断，不规划重试安装、停止进程、改权限或清理文件作为取证。

                主诊断路径(按征兆对应,选最契合的一套聚焦执行,不必全部覆盖工具):
                {skills_block}

                步骤写法(重要——步骤文案会直接展示给不懂技术的用户看):
                - 每一步用一句通顺的大白话讲清"这一步要做什么、查什么",像给同事交代任务;
                - **禁止**出现工具函数名(如 check_website、search_log、query_cpu_metrics)、
                  参数赋值写法(如 url=…、deep=true、timeout_s=10.0)或任何代码符号;
                - **禁止**写"如果…则…否则…"的条件指令长句——结论由最后的报告统一给出;
                - 必要的具体信息(用户给的目标网址、服务名、要查的关键词等)要用自然语言
                  写进步骤。示例:"检查网站 https://example.com/ 能否正常打开,
                  并逐个检查首页里的链接和图片资源是否正常";

                执行要求:
                - 整个计划不超过 6 步,聚焦关键排查路径,不用覆盖全部工具;
                - 只读 Probe 没有任意配置文件读取能力；没有实际文件读取能力时，禁止规划
                  “打开/读取/查看配置文件”或猜测路径。只能通过已登记日志等工具核对可见信息，
                  日志不能替代原配置内容的核实；终端操作仍遵守已有审批与命令权限;
                - **严禁臆造规划阶段无法得知的标识符值**(如日志主题 id、具体时间戳)。
                  这类值只能在实际执行时从前序步骤的结果里拿到,要用前后衔接的话表达
                  (例:"先找到该服务的日志主题,再查看它最近的错误日志"),**不要写死**
                  'log-topic-xxx-001' 之类的假 id,也不要写具体时间数值;
                - 时间范围用"最近 15 分钟"这类自然说法即可,执行器会自动处理精确时间;
                - 仅当确实需要参考知识库经验时,才加一步"检索知识库里的相关排查经验",
                  不需要就直接跳过;
                - 步骤之间有清晰依赖;若有相关经验文档,参考其中的排查方法;
                - 根因诊断必须包含**一步变更核查**(查该服务最近 1 小时有没有发布、配置变更、
                  扩缩容或回滚,并把变更时间与故障时间对齐):变更层是因果层,缺了这一步
                  就无法判断故障是否由变更引入;仅当工具列表完全没有变更查询能力时跳过;
                - 步骤要具体可操作。同一类型故障尽量复用同类排查手段,避免堆砌无意义步骤;
                - 若某一步需要同时采集多个**相互独立**的数据源(如监控指标与系统日志),
                  在该步描述前加 `[并行]` 前缀,执行器会并发采集这两类观测。
                """
            ).strip(),
        ),
        ("placeholder", "{messages}"),
    ]
)


def _build_skills_block(input_text: str) -> str:
    """构建注入 planner 的技能块（B2b 技能路由）。

    ENABLE_SKILL_ROUTING 开启: 按输入征兆懒加载 Top-k 命中卡;
    关闭 / 零命中: 注入全量 9 卡（= 旧行为,零风险演进）。
    """
    from src.settings import settings as app_settings

    if getattr(app_settings, "ENABLE_SKILL_ROUTING", False):
        skills = route_skills(input_text)
        logger.info("[planner] 技能路由: %s", [s.name for s in skills])
    else:
        skills = list(SKILLS)
    return render_skills_block(skills)


async def planner(state: PlanExecuteState) -> Dict[str, Any]:
    """规划节点:据输入生成诊断步骤列表。"""
    logger.info("=== [role=planner] Planner:制定诊断计划 ===")
    input_text = state.get("input", "")
    reference_context = ""
    resolution, probe_raw, probe_events = {}, [], []
    tools, readiness = [], []
    terminal_enabled = bool(state.get("terminal_enabled"))
    request = None if terminal_enabled else (state.get("quick_check") or quick_request(input_text))
    if request:
        return {'plan': [TASK], 'quick_check': request, 'autonomous_investigation': False}

    try:
        experience_context = ''
        target_catalog = redact(settings.DIAGNOSTIC_TARGET_CATALOG or "(未配置现场服务目录；只能依据现有证据定位)")
        reference_context = (
            "## 配置与排查参考资料（不是现场证据，不扩大工具权限）\n"
            f"## 已配置的现场目标目录\n{target_catalog}\n\n{experience_context}"
        )
        tools, err = await load_agent_tools(bool(state.get("terminal_enabled")))
        terminal_enabled = bool(state.get("terminal_enabled"))
        if err:
            logger.warning(f"[planner] MCP 工具加载失败: {err}")
        if can_read_run_evidence(state.get('thread_id'), state.get('user_id')):
            tools = [*tools, evidence_read_tool(state['thread_id'], state['user_id'])]
        tools_description = _format_tools(tools)
        probe_context = ""
        inventory = None
        probe_raw = []
        probe_events = []
        if settings.PROBE_ENABLED:
            # Deterministic first observation: the model may choose the later
            # investigation path, but planning always starts from current Probe
            # inventory/baseline when the target is enabled.
            tool_map = {getattr(tool, "name", ""): tool for tool in tools}
            for tool_name in ("probe_inventory", "probe_list_evidence"):
                tool = tool_map.get(tool_name)
                if not tool:
                    probe_context += f"\nWindows 主机 Probe 工具 {tool_name} 不可用。"
                    continue
                if not state.get('thread_id'):
                    reason = 'tool_call_audit_context_missing'
                    probe_context += f"\n【{tool_name}】现场未采集：诊断缺少审计标识。"
                    readiness.append({'tool': tool_name, 'status': 'failed', 'reason': reason,
                        'checked_at': datetime.now(timezone.utc).isoformat()})
                    continue
                record_id = run_store.start_tool_call(
                    str(state['thread_id']), state.get('user_id'), 0,
                    '规划前初始现场采集', f'planner-{tool_name}', tool_name,
                    {'proposed': {}, 'executed': {}},
                )
                if record_id is None:
                    reason = 'tool_call_audit_unavailable'
                    probe_context += f"\n【{tool_name}】现场未采集：无法持久化调用审计记录。"
                    readiness.append({'tool': tool_name, 'status': 'failed', 'reason': reason,
                        'checked_at': datetime.now(timezone.utc).isoformat()})
                    continue
                started = time.monotonic()
                call_status, call_reason, call_result = 'failed', 'tool_call_interrupted', ''
                try:
                    result = await asyncio.wait_for(tool.ainvoke({}), timeout=15)
                    call_result = result
                    if tool_name == 'probe_inventory':
                        result = validate_tool_evidence(result, tool_name=tool_name, target_id=settings.PROBE_TARGET_ID)
                        if (result.get('payload') or {}).get('error'):
                            raise RuntimeError(str(redact(result['payload']['error'])))
                        inventory = result.get('payload')
                    else:
                        failure = _tool_result_failure(result, tool_name)
                        if failure:
                            raise RuntimeError(failure[1])
                    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
                    safe_text = json.dumps(redact(result), ensure_ascii=False, default=str)
                    probe_context += f"\n【{tool_name} 初始现场】{safe_text[:3000]}"
                    probe_raw.append((tool_name, text))
                    if tool_name == 'probe_inventory':
                        probe_events.extend(_record_probe_evidence(state, text, 'inventory'))
                    readiness.append({'tool': tool_name, 'status': 'success', 'reason': '',
                        'checked_at': datetime.now(timezone.utc).isoformat()})
                    call_status, call_reason = 'success', ''
                except asyncio.CancelledError:
                    call_status, call_reason = 'cancelled', 'tool_call_cancelled'
                    raise
                except run_store.EvidencePersistenceError:
                    call_reason = 'evidence_persistence_failed'
                    raise
                except Exception as exc:
                    call_reason = type(exc).__name__
                    call_result = {'error': call_reason}
                    probe_context += f"\n【{tool_name}】现场不可用：{type(exc).__name__}"
                    readiness.append({'tool': tool_name, 'status': 'failed',
                        'reason': type(exc).__name__ + ':' + str(redact(str(exc)))[:300],
                        'checked_at': datetime.now(timezone.utc).isoformat()})
                finally:
                    run_store.finish_tool_call_or_raise(record_id, status=call_status, reason=call_reason,
                        result=call_result, elapsed_ms=(time.monotonic() - started) * 1000)
        resolution = resolve_target(settings.DIAGNOSTIC_TARGET_CATALOG, input_text, inventory,
                                    settings.PROBE_TARGET_ID, settings.SERVICE_ALIASES) if settings.PROBE_ENABLED else {}
        if resolution.get('status') in {'ambiguous', 'unmatched', 'invalid_catalog'}:
            reason = '业务目标尚未唯一核实，请明确选择已登记的服务或入口；候选：' + '、'.join(resolution.get('candidates', []))
            return {'plan': [], 'response': reason, 'target_resolution': resolution,
                'autonomous_investigation': True, 'raw_evidence': probe_raw, 'evidence_events': probe_events,
                'diagnosis': {'version': 1, 'kind': 'unlocated', 'target_id': settings.PROBE_TARGET_ID,
                    'scope': input_text, 'conclusion': reason, 'evidence': [], 'alternatives': [],
                    'contradictions': [], 'limitations': resolution.get('mismatches', []), 'stop_reason': reason}}
        experience = redact(await _audited_experience(state, input_text))
        # 经验检索不走 MCP 工具加载,只有调用记录能证明它这次到底跑没跑通;
        # 把它并入就绪核对,报告里的"知识库"才不会与实际检索过的事实矛盾。
        readiness.append({'tool': 'retrieve_experience', 'status': 'success' if experience else 'failed',
            'reason': '' if experience else 'empty_or_unavailable',
            'checked_at': datetime.now(timezone.utc).isoformat()})
        # 就绪核对要在经验检索之后统一落盘，否则这条记录只进内存、报告读不到。
        reference_context += '\n' + experience
        if knowledge_context([('规划前知识检索', experience)]):
            # 保留检索来源供后续引用；knowledge_base 标记禁止进入现场证据索引。
            probe_raw.append(('规划前知识检索', experience))
        for check in readiness:
            probe_raw.append(('工具就绪核对', json.dumps({'data_source': 'tool_execution', **check}, ensure_ascii=False)))
        reference_context += '\n业务定位与现场白名单核对：' + json.dumps(resolution, ensure_ascii=False)
        experience_context = f"{reference_context}\n{probe_context}"

        llm = create_agent_llm(temperature=0)
        result = await ainvoke_structured(llm, Plan, planner_prompt, {
            "messages": [("user", input_text)],
            "tools_description": tools_description,
            "experience_context": experience_context,
            "skills_block": _build_skills_block(input_text),
        })
        steps = _sanitize_plan_steps(result.steps, tools)
        if any(config_file_read_unavailable(step, tools) for step in result.steps):
            reference_context += ('\n规划能力限制：文件读取计划未被执行；仅在有已登记日志工具时改查日志。'
                                  '原配置文件内容仍未核实，日志不能替代配置文件原文。')
        proposed_count = len(steps)
        # 初始批次上限与后续自主调查、递归和费用边界分别记录。
        if len(steps) > _MAX_PLAN_STEPS:
            logger.warning(f"[planner] 计划 {len(steps)} 步超过上限 {_MAX_PLAN_STEPS},截断")
            steps = steps[:_MAX_PLAN_STEPS]
        steps = _ensure_change_check_step(steps, tools)
        logger.info(f"[planner] 计划已生成,共 {len(steps)} 步")
        return {
            "plan": steps,
            "plan_limits": {"initial_limit": _MAX_PLAN_STEPS, "proposed": proposed_count,
                            "accepted": len(steps), "truncated": proposed_count > len(steps)},
            "terminal_enabled": terminal_enabled,
            "autonomous_investigation": terminal_enabled or settings.PROBE_ENABLED,
            "raw_evidence": probe_raw,
            "evidence_events": probe_events,
            "investigation_tools": investigation_tool_catalog(tools),
            "investigation_reference_context": reference_context,
            'target_resolution': resolution,
            'evidence_source_availability': source_availability(tools, readiness),
        }

    except (run_store.ToolCallAuditError, run_store.EvidencePersistenceError):
        raise
    except Exception:
        logger.exception("[planner] 生成计划失败,用默认计划")
        return {
            "plan": ["收集相关指标和日志", "分析数据定位问题", "生成诊断报告"],
            "terminal_enabled": bool(state.get("terminal_enabled")),
            "autonomous_investigation": bool(state.get("autonomous_investigation") or state.get("terminal_enabled") or settings.PROBE_ENABLED),
            "raw_evidence": probe_raw,
            'evidence_events': probe_events,
            'target_resolution': resolution,
            "investigation_reference_context": reference_context,
            "investigation_tools": investigation_tool_catalog(tools),
            'evidence_source_availability': source_availability(tools, readiness),
        }
