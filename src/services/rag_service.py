import asyncio
from typing import List, Dict, Any, Optional
from src.retrieval.hybrid_retriever import HybridRetriever, expand_parent_context
from src.retrieval.reranker import DashScopeReranker
from src.llm.llm_client import LLMClient
from src.utils.logger import logger
from src.utils.tracing import get_trace_id, trace_span
from src.settings import settings
from src.services.question_analyzer import QuestionAnalyzer
from src.services.memory_service import MemorySystem
from src.services.agent_tool_service import execute_agent_query
from starlette.concurrency import iterate_in_threadpool

# 请求与助手都没指定检索条数时的默认值，来自 settings.TOP_K（原为硬编码 5）。
DEFAULT_TOP_K = settings.TOP_K


# ── 意图快过滤（规则命中则跳过 LLM 分类，0ms） ──

_CHAT_PATTERNS = [
    "你好", "hello", "hi", "谢谢", "感谢", "再见", "拜拜",
    "你是谁", "你叫什么", "早上好", "晚上好", "下午好",
]

_DIAGNOSIS_PATTERNS = [
    "cpu", "内存", "memory", "磁盘", "disk", "网络", "network",
    "告警", "alarm", "alert", "故障", "宕机", "down",
    "延迟高", "latency", "超时", "timeout", "oom", "泄漏", "leak",
    "慢", "slow", "报错", "异常", "error",
]


def _quick_intent_check(query: str) -> Optional[str]:
    """规则预过滤：对明显场景快速返回意图标签，不确定则返回 None 交给 LLM。

    Returns:
        "chat" / "diagnosis" / None
    """
    q = query.strip().lower()
    if not q:
        return None

    # 闲聊：短句 + 包含问候/致谢类关键词
    if len(q) < 15 and any(p in q for p in _CHAT_PATTERNS):
        return "chat"

    # 运维诊断：包含监控/故障类关键词
    if any(p in q for p in _DIAGNOSIS_PATTERNS):
        return "diagnosis"

    return None


def _route_kind(state: Dict[str, Any]) -> str:
    """把「意图 × 配置」决策矩阵压成一个结果：`agent` / `rag` / `chat`。

    - chat 意图 → 永远 chat，不管绑了什么
    - knowledge + 有 KB → rag；无 KB → chat
    - diagnosis + 有 Agent → agent；无 Agent + 有 KB → rag；都没有 → chat
    - 其余（含未知 intent）→ chat
    """
    intent = state["intent"]
    has_kb = state["has_kb"]
    has_agent = state["has_agent"]
    if intent == "chat":
        return "chat"
    if intent == "knowledge":
        return "rag" if has_kb else "chat"
    if intent == "diagnosis":
        if has_agent:
            return "agent"
        return "rag" if has_kb else "chat"
    return "chat"


def _merge_long_term(history_str: str, long_term_context: str) -> str:
    """把长期记忆拼到历史对话之前；没有长期记忆时原样返回。"""
    if not long_term_context:
        return history_str
    if history_str:
        return f"长期记忆:\n{long_term_context}\n\n历史对话:\n{history_str}"
    return f"长期记忆:\n{long_term_context}"


def _resolve_top_k(requested: Optional[int], rag_config: Dict[str, Any]) -> int:
    """决定这次检索取几条：请求显式传值优先，其次助手 rag_config，最后全局默认。

    只有 None 才算"调用方没指定"；`ChatRequest.top_k` 的默认值已改为 None，
    聊天页留空时前端也不发送该字段，助手配置的 top_k 才真正有机会生效。
    取值夹在 [1, 50]，与 `ChatRequest` 的字段约束保持一致。
    """
    candidates = (requested, rag_config.get("top_k"))
    for value in candidates:
        if value is None:
            continue
        try:
            resolved = int(value)
        except (TypeError, ValueError):
            logger.warning("[rag_config] 非法的 top_k=%r，忽略", value)
            continue
        if resolved >= 1:
            return min(resolved, 50)
        logger.warning("[rag_config] top_k=%r 小于 1，忽略", value)
    return DEFAULT_TOP_K


def _filter_relevant(results: List[Any], stage: str) -> List[Any]:
    """按 RAG_CHAT_MIN_SCORE 过滤弱相关片段。

    重排会把 score 覆盖为重排相关度，因此过滤必须放在重排之后。
    门槛取 0.30 依据 2026-11-24 现场记录：真实可答问题的 5 条来源落在
    0.489~0.742，而手册中根本不存在的提问 5 条来源落在 0.188~0.253，
    0.30 能干净分开两者。过滤后为空表示没有可靠依据，调用方应据此让模型
    说明无法回答，而不是把最低分候选当作来源。
    """
    kept = [r for r in results if r.score is not None and r.score >= settings.RAG_CHAT_MIN_SCORE]
    if len(kept) != len(results):
        logger.info(
            "[retrieval_gate] %s: 丢弃 %d 条低于 %.2f 的片段，保留 %d 条",
            stage, len(results) - len(kept), settings.RAG_CHAT_MIN_SCORE, len(kept),
        )
    return kept


def _assess_retrieval_quality(results: List[Any], top_k: int) -> None:
    """评价检索质量，输出结构化日志供监控告警。"""
    if not results:
        logger.warning("[retrieval_quality] 检索结果为空, top_k=%d", top_k)
        return
    scores = [r.score for r in results if r.score is not None]
    if not scores:
        logger.info("[retrieval_quality] 检索结果无评分, count=%d", len(results))
        return
    max_score = max(scores)
    avg_score = sum(scores) / len(scores)
    below_half = sum(1 for s in scores if s < 0.5)
    logger.info(
        "[retrieval_quality] count=%d max=%.3f avg=%.3f below_0.5=%d/%d",
        len(results), max_score, avg_score, below_half, len(scores),
    )


class RAGService:
    def __init__(self):
        self.retriever = HybridRetriever()
        self.llm_client = LLMClient()
        self.reranker = DashScopeReranker()
        self.analyzer = QuestionAnalyzer(self.llm_client)
        self.memory = MemorySystem()

    async def _prepare(
        self,
        query_text: str,
        top_k: Optional[int],
        session_id: str,
        kb_ids: Optional[List[int]],
        assistant_config: Optional[Dict[str, Any]],
        user_id: Optional[str],
    ) -> Dict[str, Any]:
        """同步 query() 与流式 query_stream() 共用的前置：配置解析、记忆召回、意图路由。"""
        system_prompt = assistant_config.get("system_prompt") if assistant_config else None
        agent_ids = assistant_config.get("agent_ids") if assistant_config else None
        agents = assistant_config.get("agents") if assistant_config else None
        llm_model = assistant_config.get("llm_model") if assistant_config else None  # 前端/助手切换的模型
        temperature = assistant_config.get("temperature") if assistant_config else None  # 助手配置的采样温度

        # 助手的检索参数：请求显式给了 top_k 就用请求的，否则回落到助手 rag_config，
        # 再否则用全局默认。重排开关同理，助手未配置时用 settings.ENABLE_RERANK。
        rag_config = (assistant_config.get("rag_config") if assistant_config else None) or {}
        top_k = _resolve_top_k(top_k, rag_config)
        enable_rerank = rag_config.get("enable_rerank")
        if enable_rerank is None:
            enable_rerank = settings.ENABLE_RERANK
        enable_rerank = bool(enable_rerank)

        memory_config = (assistant_config.get("memory_config") if assistant_config else None) or {}
        enable_short_term = memory_config.get("enable_short_term", True)
        window_size = memory_config.get("window_size", 10)

        history = []
        if enable_short_term:
            # Redis 读取是同步阻塞调用，丢到线程池，避免卡住事件循环。
            history = await asyncio.to_thread(
                self.memory.get_short_term_memory, session_id, limit=window_size
            )

        history_str = "\n".join([f"{m['role']}: {m['content']}" for m in history])

        enable_long_term = memory_config.get("enable_long_term", False)
        long_term_context = ""
        if enable_long_term:
            if user_id:
                long_term_context = await self.memory.recall(user_id, query_text)
            else:
                # 没有 user_id 就无法按用户隔离，宁可不用也不跨用户串记忆
                logger.warning(
                    "Long-term memory is enabled but no user_id was supplied; skipping recall"
                )

        # ── 意图路由（Step 6） ──
        # 第一层：规则快过滤（0ms）
        intent = _quick_intent_check(query_text)

        # 第二层：LLM 意图分类（仅在规则未命中时调用）
        analysis = None
        if intent is None:
            contextual_query = f"历史对话:\n{history_str}\n当前问题: {query_text}" if history else query_text
            # LLM 分类是一次同步 HTTP 调用，必须离开事件循环。
            analysis = await asyncio.to_thread(self.analyzer.analyze, contextual_query)
            intent = analysis.get("intent", "chat")
            logger.info(f"Question Analysis: {analysis}")
        else:
            logger.info(f"Quick intent check: {intent}")

        return {
            "system_prompt": system_prompt,
            "agent_ids": agent_ids,
            "agents": agents,
            "llm_model": llm_model,
            "temperature": temperature,
            "top_k": top_k,
            "enable_rerank": enable_rerank,
            "enable_short_term": enable_short_term,
            "history": history,
            "history_str": history_str,
            "enable_long_term": enable_long_term,
            "long_term_context": long_term_context,
            "intent": intent,
            "analysis": analysis,
            "has_kb": bool(kb_ids),
            "has_agent": bool(agent_ids and agents),
        }

    async def query(
        self,
        query_text: str,
        top_k: Optional[int] = None,
        session_id: str = "default",
        kb_ids: Optional[List[int]] = None,
        assistant_config: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        async with trace_span("rag_service.query", session_id=session_id):
            state = await self._prepare(
                query_text, top_k, session_id, kb_ids, assistant_config, user_id
            )
            result = await self._dispatch(query_text, session_id, kb_ids, state)

            # 长期记忆：把这一轮问答沉淀下来，供后续问题召回。
            if state["enable_long_term"] and user_id:
                await self._remember_turn_safely(user_id, query_text, result.get("answer", ""))

            return result

    async def _dispatch(
        self,
        query_text: str,
        session_id: str,
        kb_ids: Optional[List[int]],
        state: Dict[str, Any],
    ) -> Dict[str, Any]:
        """按意图把请求路由到具体路径。

        下面每条路径整段都是同步阻塞调用：embeddings、Milvus 检索、DashScope 重排、
        LLM HTTP。此前直接在 async 端点里跑，一个 192s 的问答会把整个事件循环
        （含 /health）一起拖死，所以除 _agent_path 自己内部已是 async 外统一丢线程池。
        """
        kind = _route_kind(state)

        if kind == "agent":
            return await self._agent_path(
                query_text, state["top_k"], kb_ids, session_id,
                state["agent_ids"], state["agents"], state["enable_rerank"],
                state["long_term_context"])

        if kind == "rag":
            return await asyncio.to_thread(
                self._rag_path, query_text, state["top_k"], state["history_str"], kb_ids,
                state["system_prompt"], session_id, state["llm_model"], state["analysis"],
                state["temperature"], state["enable_rerank"], state["long_term_context"])

        return await asyncio.to_thread(
            self._general_chat, query_text, state["history"], state["history_str"],
            state["long_term_context"], state["system_prompt"], session_id,
            state["llm_model"], state["temperature"])

    async def query_stream(
        self,
        query_text: str,
        top_k: Optional[int] = None,
        session_id: str = "default",
        kb_ids: Optional[List[int]] = None,
        assistant_config: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None,
    ):
        """流式问答：与 query() 同一套意图路由与检索链路，逐 token 产出。

        yield (kind, payload)，kind 取值：
        - `meta`    {"session_id", "intent"}
        - `sources` 来源列表（`id/text/score/metadata`，与同步响应同构；纯聊天不产出）
        - `token`   文本片段
        - `done`    {"answer", "source_documents"}
        """
        async with trace_span("rag_service.query_stream", session_id=session_id):
            state = await self._prepare(
                query_text, top_k, session_id, kb_ids, assistant_config, user_id
            )
            yield ("meta", {"session_id": session_id, "intent": state["intent"]})

            kind = _route_kind(state)
            results: List[Any] = []
            source_documents: List[Dict[str, Any]] = []
            answer_parts: List[str] = []

            if kind == "agent":
                # Agent 路径内部是多步工具编排，暂不逐 token；整段答案作为单个 token 下发。
                result = await self._agent_path(
                    query_text, state["top_k"], kb_ids, session_id,
                    state["agent_ids"], state["agents"], state["enable_rerank"],
                    state["long_term_context"])
                results = result.get("source_documents") or []
                source_documents = results
                answer = result.get("answer", "")
                if answer:
                    answer_parts.append(answer)
                    yield ("token", answer)
            else:
                if kind == "rag":
                    results, context = await asyncio.to_thread(
                        self._rag_context, query_text, state["top_k"], state["history_str"],
                        kb_ids, state["system_prompt"], state["analysis"],
                        state["enable_rerank"], state["long_term_context"])
                    if results:
                        source_documents = self._format_sources(results)
                        yield ("sources", source_documents)
                    token_iter = self.llm_client.generate_response_stream(
                        query_text, context, state["system_prompt"],
                        model=state["llm_model"], temperature=state["temperature"])
                else:
                    context = self._general_chat_context(
                        state["history"], state["history_str"],
                        state["long_term_context"], state["system_prompt"])
                    token_iter = self.llm_client.generate_general_response_stream(
                        query_text, context, model=state["llm_model"],
                        temperature=state["temperature"])

                # LLM 流式生成器是同步迭代器，必须离开事件循环消费。
                async for token in iterate_in_threadpool(token_iter):
                    answer_parts.append(token)
                    yield ("token", token)

            answer = "".join(answer_parts)
            await asyncio.to_thread(self.memory.add_short_term_memory, session_id, "user", query_text)
            await asyncio.to_thread(self.memory.add_short_term_memory, session_id, "assistant", answer)
            if state["enable_long_term"] and user_id:
                await self._remember_turn_safely(user_id, query_text, answer)

            yield ("done", {"answer": answer, "source_documents": source_documents})

    async def _remember_turn_safely(self, user_id: str, question: str, answer: str) -> None:
        """写长期记忆失败不影响回答，只记日志。"""
        try:
            await self.memory.remember_turn(user_id, question, answer)
        except Exception as e:
            logger.warning(f"Long-term memory write failed: {e}")

    # ── 路由路径实现 ──

    def _general_chat(
        self, query_text: str, history: list, history_str: str,
        long_term_context: str, system_prompt: str, session_id: str,
        llm_model: Optional[str] = None, temperature: Optional[float] = None
    ) -> Dict[str, Any]:
        """General Chat 路径：直接 LLM 对话，不检索不调工具。"""
        context = self._general_chat_context(history, history_str, long_term_context, system_prompt)

        answer = self.llm_client.generate_general_response(query_text, context, model=llm_model, temperature=temperature)
        self.memory.add_short_term_memory(session_id, "user", query_text)
        self.memory.add_short_term_memory(session_id, "assistant", answer)
        return {"query": query_text, "answer": answer, "source_documents": []}

    def _rag_path(
        self, query_text: str, top_k: int, history_str: str,
        kb_ids: List[int], system_prompt: str, session_id: str,
        llm_model: Optional[str] = None,
        analysis: Optional[Dict] = None,
        temperature: Optional[float] = None,
        enable_rerank: Optional[bool] = None,
        long_term_context: str = "",
    ) -> Dict[str, Any]:
        """RAG 路径：混合检索 + 生成。支持单跳和多跳。

        enable_rerank 由 query() 按「助手 rag_config > 全局开关」解析后传入；
        直接调用本方法的旧代码传 None 时仍回落到 settings.ENABLE_RERANK。
        long_term_context 是 query() 召回的长期记忆，拼在历史背景之前。
        """
        rerank = settings.ENABLE_RERANK if enable_rerank is None else enable_rerank
        history_str = _merge_long_term(history_str, long_term_context)
        if analysis and settings.ENABLE_MULTI_HOP and analysis.get("is_multi_hop"):
            result = self._multi_hop_query(
                query_text, analysis.get("sub_queries", []),
                top_k, history_str, kb_ids, system_prompt, llm_model, temperature, rerank
            )
        else:
            result = self._single_hop_query(
                query_text, top_k, history_str, kb_ids, system_prompt, llm_model, temperature, rerank
            )

        self.memory.add_short_term_memory(session_id, "user", query_text)
        self.memory.add_short_term_memory(session_id, "assistant", result["answer"])
        return result

    async def _agent_path(
        self, query_text: str, top_k: int, kb_ids: Optional[List[int]],
        session_id: str, agent_ids: list, agents: list,
        enable_rerank: Optional[bool] = None,
        long_term_context: str = "",
    ) -> Dict[str, Any]:
        """Agent 路径：MCP 工具调用 + 可选 RAG 增强。"""
        agent = agents[0]
        augmented_query = query_text
        rerank = settings.ENABLE_RERANK if enable_rerank is None else enable_rerank

        if long_term_context:
            augmented_query = f"{query_text}\n\n【长期记忆】\n{long_term_context}"

        if kb_ids:
            try:
                # 检索 + 重排都是同步阻塞调用（Milvus / DashScope HTTP），
                # _agent_path 本身是 async，必须显式离开事件循环。
                rag_results = await asyncio.to_thread(
                    self.retriever.retrieve, query_text, top_k=top_k, kb_ids=kb_ids
                )
                if rag_results:
                    if rerank:
                        rag_results = await asyncio.to_thread(
                            self.reranker.rerank, query_text, rag_results
                        )
                    # 父子块：重排后用父块原文替换命中子块
                    rag_results = expand_parent_context(rag_results)
                    context_snippets = [r.text for r in rag_results[:top_k]]
                    augmented_query = (
                        f"{augmented_query}\n\n"
                        f"【知识库参考资料】\n" +
                        "\n---\n".join(context_snippets)
                    )
                    logger.info(f"Agent augmented with {len(context_snippets)} RAG snippets")
            except Exception as e:
                logger.warning(f"RAG augmentation for agent failed: {e}")

        result = await execute_agent_query(agent, augmented_query, self.llm_client)
        self.memory.add_short_term_memory(session_id, "user", query_text)
        self.memory.add_short_term_memory(session_id, "assistant", result["answer"])
        return {
            "query": query_text,
            "answer": result["answer"],
            "source_documents": [],
            "tool_calls": result.get("tool_calls", []),
        }

    def _single_hop_context(
        self,
        query_text: str,
        top_k: int,
        history_str: str = "",
        kb_ids: Optional[List[int]] = None,
        system_prompt: str = None,
        enable_rerank: Optional[bool] = None,
    ) -> tuple:
        """单跳检索 + 门槛过滤 + 上下文拼装，返回 (达标片段, context)。"""
        rerank = settings.ENABLE_RERANK if enable_rerank is None else enable_rerank
        # 1. Retrieve
        initial_k = top_k * 2 if rerank else top_k
        search_results = []
        if kb_ids:
            search_results = self.retriever.retrieve(query_text, top_k=initial_k, kb_ids=kb_ids)

        # 1b. Quality gate: log score stats for monitoring
        _assess_retrieval_quality(search_results, top_k)

        # 2. Rerank
        if rerank and search_results:
            search_results = self.reranker.rerank(query_text, search_results)
        else:
            search_results = search_results[:top_k]

        # 2a. 父子块：重排已用子块文本打分，这里把命中子块替换为父块原文
        search_results = expand_parent_context(search_results)

        # 2b. Relevance gate: 重排分数才是对外的相关度口径，低于门槛的片段
        # 既不能进上下文，也不能作为来源返回。
        search_results = _filter_relevant(search_results, "single_hop")

        # 3. Format Context
        context = self._format_context(search_results)
        if history_str:
            context = f"历史背景:\n{history_str}\n\n检索到的资料:\n{context}"
        else:
            context = f"检索到的资料:\n{context}"

        if system_prompt:
             context = f"系统指令: {system_prompt}\n\n{context}"

        return search_results, context

    def _single_hop_query(
        self,
        query_text: str,
        top_k: int,
        history_str: str = "",
        kb_ids: Optional[List[int]] = None,
        system_prompt: str = None,
        llm_model: Optional[str] = None,
        temperature: Optional[float] = None,
        enable_rerank: Optional[bool] = None,
    ) -> Dict[str, Any]:
        search_results, context = self._single_hop_context(
            query_text, top_k, history_str, kb_ids, system_prompt, enable_rerank
        )

        # 4. Generate Answer
        if hasattr(self.llm_client, 'generate_response_with_metrics'):
             prompt = f"""基于以下上下文信息，回答问题。

        上下文：
        {context}

        问题：{query_text}

        要求：
        1. 基于上下文回答，不添加外部知识
        2. 如上下文无相关信息，明确说明“根据提供的信息无法回答”
        3. 引用相关段落编号
        4. 保持回答准确、简洁
        5. 使用 Markdown 格式输出，合理使用标题、列表、加粗等排版

        回答："""
             answer, first_token, total_time = self.llm_client.generate_response_with_metrics(prompt, model=llm_model, temperature=temperature)

             result = self._format_response(query_text, answer, search_results)
             result["metrics"] = {
                 "first_token_latency": first_token,
                 "total_latency": total_time
             }
             return result
        else:
            answer = self.llm_client.generate_response(query_text, context, model=llm_model, temperature=temperature)
            return self._format_response(query_text, answer, search_results)

    def _multi_hop_context(
        self,
        query_text: str,
        sub_queries: List[str],
        top_k: int,
        history_str: str = "",
        kb_ids: Optional[List[int]] = None,
        system_prompt: str = None,
        enable_rerank: Optional[bool] = None,
    ) -> tuple:
        """多跳检索 + 门槛过滤 + 上下文拼装，返回 (达标片段, final_context)。"""
        rerank = settings.ENABLE_RERANK if enable_rerank is None else enable_rerank

        all_results = []
        # 逐跳保存各自的检索结果，等重排与门槛判定之后再拼上下文。
        # 改动前这里是「边检索边拼」，被门槛挡掉的片段已经写进 accumulated_context，
        # 模型仍会在提示词里看到它们——门槛只挡住了 source_documents。
        step_results: List[tuple] = []

        steps = sub_queries[:settings.MAX_HOP]

        for i, sub_query in enumerate(steps):
            logger.info(f"Multi-hop Step {i+1}: {sub_query}")

            if kb_ids:
                results = self.retriever.retrieve(sub_query, top_k=top_k, kb_ids=kb_ids)

                new_results = [r for r in results if r.id not in [existing.id for existing in all_results]]
                all_results.extend(new_results)
                step_results.append((i + 1, new_results))

        if rerank and all_results:
            all_results = self.reranker.rerank(query_text, all_results)
        else:
            all_results = all_results[:top_k]

        # 父子块：同上，重排后统一替换为父块原文
        all_results = expand_parent_context(all_results)

        # 与单跳同一门槛。多跳的每一跳上下文也必须只喂达标片段：
        # 门槛如果只挡 source_documents，模型仍会读到被判定为不相关的原文。
        all_results = _filter_relevant(all_results, "multi_hop")

        accumulated_context = history_str + "\n" if history_str else ""
        kept_ids = {r.id for r in all_results}
        for step, results in step_results:
            kept = [r for r in results if r.id in kept_ids]
            if not kept:
                continue
            accumulated_context += f"\n--- Step {step} Context ---\n"
            accumulated_context += self._format_context(kept)

        final_context = accumulated_context + "\n\n最终检索结果:\n" + self._format_context(all_results)

        if system_prompt:
             final_context = f"系统指令: {system_prompt}\n\n{final_context}"

        return all_results, final_context

    def _rag_context(
        self,
        query_text: str,
        top_k: int,
        history_str: str = "",
        kb_ids: Optional[List[int]] = None,
        system_prompt: str = None,
        analysis: Optional[Dict] = None,
        enable_rerank: Optional[bool] = None,
        long_term_context: str = "",
    ) -> tuple:
        """RAG 路径的检索半段（不含生成），流式与非流式共用。"""
        if long_term_context:
            history_str = f"长期记忆:\n{long_term_context}\n\n历史对话:\n{history_str}" if history_str \
                else f"长期记忆:\n{long_term_context}"
        if analysis and settings.ENABLE_MULTI_HOP and analysis.get("is_multi_hop"):
            return self._multi_hop_context(
                query_text, analysis.get("sub_queries", []),
                top_k, history_str, kb_ids, system_prompt, enable_rerank
            )
        return self._single_hop_context(
            query_text, top_k, history_str, kb_ids, system_prompt, enable_rerank
        )

    def _general_chat_context(
        self, history: list, history_str: str, long_term_context: str, system_prompt: str
    ) -> str:
        context = f"历史对话:\n{history_str}" if history else ""
        if long_term_context:
            context = f"长期记忆:\n{long_term_context}\n\n{context}"
        if system_prompt:
            context = f"系统指令: {system_prompt}\n\n{context}"
        return context

    def _multi_hop_query(
        self,
        query_text: str,
        sub_queries: List[str],
        top_k: int,
        history_str: str = "",
        kb_ids: Optional[List[int]] = None,
        system_prompt: str = None,
        llm_model: Optional[str] = None,
        temperature: Optional[float] = None,
        enable_rerank: Optional[bool] = None,
    ) -> Dict[str, Any]:
        all_results, final_context = self._multi_hop_context(
            query_text, sub_queries, top_k, history_str, kb_ids, system_prompt, enable_rerank
        )

        answer = self.llm_client.generate_response(query_text, final_context, model=llm_model, temperature=temperature)

        return self._format_response(query_text, answer, all_results)

    def _format_sources(self, results: List[Any]) -> List[Dict[str, Any]]:
        return [
            {
                "id": res.id,
                "text": res.text,
                "score": res.score,
                "metadata": res.metadata
            }
            for res in results
        ]

    def _format_response(self, query: str, answer: str, results: List[Any]) -> Dict[str, Any]:
        return {
            "query": query,
            "answer": answer,
            "source_documents": self._format_sources(results),
        }

    def _format_context(self, search_results: List[Any]) -> str:
        context_parts = []
        for i, res in enumerate(search_results):
            context_parts.append(f"段落 {i+1} (ID: {res.id}):\n{res.text}")
        return "\n\n".join(context_parts)
