# rag-qa · 检索与问答（需求正文）

- 模块：`rag-qa`（检索与问答），需求前缀 `RAG`
- 基线提交：`bf789d9e4fff51b7a2c0b661046f9e5c72b6e483`（`main`，2026-11-11）
- 上游：`requirements/project-card.md`（对象模型、场景 A、§7.2 降级表）、`requirements/_conventions.md`
- 本模块**只**负责：用户提问 → 意图路由 → 检索/融合/重排 → 生成 → 返回答案与来源 → 会话与记忆。文档摄取见 `requirements/modules/kb-ingest.md`。
- 三态（已实现 / 已启用 / 已验证）逐条标注。本模块最易混淆的一处先说清：**混合检索是"已实现且默认启用"，但"新文档能否被检索到"取决于进程内 BM25 索引是否重建——默认不重建**（REQ-RAG-003）。

---

## 0. 一句话

用户在 `/chat` 页输入问题，系统先判断"这是闲聊还是查知识库"，再从知识库里找最相关的几段原文，重排后交给模型作答，并把用到的段落列在答案下面。**整条链路走 SSE 流式：先回 `sources`，再逐 token 吐答案**；同步端点 `POST /chat/` 保留给脚本与旧客户端。

---

## 1. 流程 FLOW-RAG-QUERY

```mermaid
flowchart TD
  A["用户在 /chat 输入问题并回车"] --> B["POST /api/v1/chat/stream（SSE，聊天与知识库共用）"]
  B --> B0{"按意图分派"}
  B0 -- "chat" --> B1["_general_chat：不检索，直接逐 token 生成"]
  B0 -- "knowledge/diagnosis" --> C["_resolve_request_context：助手 → kb_ids → valid_kb_ids → 会话"]
  C --> C1{"llm_model 在 AVAILABLE_MODELS?"}
  C1 -- "否" --> C1a["422 不支持的模型: {v}，可用模型: ..."]
  C1 -- "是/未传" --> D{"传了 assistant_id?"}
  D -- "是" --> D1{"助手存在且属于当前用户?"}
  D1 -- "不存在" --> D1a["404 Assistant not found"]
  D1 -- "不属于" --> D1b["403"]
  D1 -- "是" --> D2["kb_ids = assistant.kb_ids"]
  D -- "否" --> D3["kb_ids = [kb_id]（若传了）"]
  D2 --> E["过滤 valid_kb_ids：只留 owner 或 is_public（无效库静默丢弃）"]
  D3 --> E
  E --> F["解析/创建 ChatSession（他人会话 → 403）"]
  F --> G["RAGService.query()"]
  G --> H{"_quick_intent_check 规则命中?"}
  H -- "len<15 且含问候词 → chat" --> H1["_general_chat：不检索，直接生成"]
  H -- "含诊断词表 → diagnosis" --> H2{"有 agent?"}
  H2 -- "有" --> H2a["_agent_path：检索拼进 query 交给 Agent"]
  H2 -- "无" --> H3{"有 kb?"}
  H -- "未命中" --> H4["LLM QuestionAnalyzer 判 intent / is_multi_hop"]
  H4 --> H5{"intent"}
  H5 -- "chat" --> H1
  H5 -- "knowledge" --> H3
  H5 -- "diagnosis" --> H2
  H5 -- "解析失败" --> H1b["默认 chat"]
  H3 -- "有" --> I["_rag_path"]
  H3 -- "无" --> H1
  I --> J{"is_multi_hop 且 ENABLE_MULTI_HOP?"}
  J -- "是" --> J1["_multi_hop_query：sub_queries[:MAX_HOP] 逐步检索后合并"]
  J -- "否" --> K["_single_hop_query"]
  K --> K1["initial_k = top_k*2（ENABLE_RERANK 时）"]
  K1 --> K2["HybridRetriever.retrieve()"]
  K2 --> K3{"两路都有结果?"}
  K3 -- "是" --> K4["RRF 融合，常数 60"]
  K3 -- "仅向量/仅 BM25" --> K5["单路 top_k"]
  K4 --> L{"ENABLE_RERANK?"}
  K5 --> L
  L -- "是" --> L1["DashScope TextReRank 在线调用"]
  L1 -- "非 200/异常" --> L2["降级：documents[:RERANK_TOP_N]"]
  L -- "否" --> L3["documents[:top_k]"]
  L1 -- "200" --> M["用 relevance_score 覆盖 score"]
  L2 --> M
  L3 --> M
  M --> N["拼 context：段落 i (ID: xxx) + 正文"]
  M -. "检索完成即先发" .-> S["SSE sources：{documents:[{id,text,score,metadata}]}"]
  N --> O["LLM generate_response_stream（request_timeout=60，逐 token）"]
  O --> P["SSE token*  →  写短期记忆 Redis + 落 ChatInteraction"]
  P --> Q["SSE done：{answer, source_documents[], session_id}"]
  Q --> R["前端：sources 渲染『参考资料 · N』折叠卡片，答案逐字追加"]
```

---

## 2. 需求正文

### REQ-RAG-001 统一流式提问：聊天与知识库问答都逐字返回

**用户预期**：随便聊两句应该像 ChatGPT 一样一个字一个字冒出来；查知识库时也要先看到"查到了哪些资料"，再看着答案长出来，别让页面像死了。

**系统实际处理**

| 场景 | 前端判定 | 调用 | 输出形态 |
|---|---|---|---|
| `/chat` 页的所有提问（不论是否选助手/知识库） | 无分支，一律发送 | `POST /api/v1/chat/stream`（`src/api/routers/chat.py:205`） | SSE：`meta` / `sources` / `token` / `done` / `error` |
| 脚本、测试、旧客户端 | 非 UI 路径 | `POST /api/v1/chat/`（`src/api/routers/chat.py:148`） | 一次性 JSON（兼容保留） |

- 流式端点复用了 `RAGService.query_stream`（`src/services/rag_service.py:287-358`）：与同步路径同一套 `_prepare` 前置（配置解析、记忆召回、意图路由）和同一套检索链路，只是把生成换成逐 token。
- 事件顺序由服务端保证：`meta` 先到（带 `intent`），检索命中时 `sources` 早于首个 `token`，纯聊天不出现 `sources`（`tests/test_rag_stream.py`）。
- 检索、重排、记忆读写与 LLM 同步迭代都在 `asyncio.to_thread` / `iterate_in_threadpool` 里，事件循环不被阻塞（`src/services/rag_service.py:329-350`）。
- LLM 单次 `request_timeout=60`（`src/llm/llm_client.py:75,92`），并配了 `with_fallbacks`（`src/llm/llm_client.py:97`）。

**用户实际看到**：提问后立刻出现占位气泡，`sources` 到达时先渲染"参考资料 · N"折叠块，随后答案逐字追加（`frontend/src/views/Chat.vue:93-156`）。知识库问答不再有"整段等 192 秒"的空窗。

**三态**：统一流式已实现、已启用。真实模型下的首字延迟本轮未验证（`model_calls: 0`）。

**basis**：`observed`　**锚点**：`frontend/src/views/Chat.vue:93-156`、`src/api/routers/chat.py:148-267`、`src/services/rag_service.py:287-358`、`tests/test_rag_stream.py`

---

### REQ-RAG-002 意图路由：先规则、后模型、再分派

**用户预期**：问"你好"不该去检索知识库浪费时间；问"服务 CPU 打满怎么排查"应该走诊断；问"手册里连接拒绝怎么处理"应该查知识库。

**规则层（不调模型）**：`_quick_intent_check`（`src/services/rag_service.py:33-51`）
- `len(query) < 15` **且**含问候/客套词（`_CHAT_PATTERNS`：你好/hello/hi/谢谢/感谢/再见/拜拜/你是谁/你叫什么/早上好/晚上好/下午好，`src/services/rag_service.py:20-23`）→ `chat`。
- 含诊断词（`_DIAGNOSIS_PATTERNS`：cpu/内存/memory/磁盘/disk/网络/network/告警/alarm/alert/故障/宕机/down/延迟高/latency/超时/timeout/oom/泄漏/leak/慢/slow/报错/异常/error，`src/services/rag_service.py:25-30`）→ `diagnosis`。**注意：这一条不受长度限制**，因此"手册里超时怎么配"会先被判成 diagnosis 而不是 knowledge。
- 都没命中 → `None`，交由 LLM `QuestionAnalyzer.analyze()` 判定（`src/services/question_analyzer.py:12-57`），要求返回 JSON `{intent, is_multi_hop, sub_queries, reason}`；正则 `\{.*\}` 提取，解析失败或异常**一律默认 `intent=chat`**（`src/services/question_analyzer.py:50-57`）。

**分派矩阵**（`src/services/rag_service.py:54-73`）

| intent | 有 agent | 有可用知识库 | 走哪条 | 是否检索 |
|---|---|---|---|---|
| chat（或解析失败） | — | — | `_general_chat`（`:369-380`） | 否 |
| knowledge | — | 是 | `_rag_path`（`:382-411`） | 是 |
| knowledge | — | 否 | `_general_chat`（`:65-73`） | 否 |
| diagnosis | 是 | — | `_agent_path`（`:413-457`） | 有库则检索 |
| diagnosis | 否 | 是 | `_rag_path`（`:65-73`） | 是 |
| diagnosis | 否 | 否 | `_general_chat`（`:65-73`） | 否 |
| 兜底 | — | — | `_general_chat`（`:65-73`） | 否 |

**返回差异（用户可感知）**：只有 `_rag_path` 与 `_agent_path` 会带回 `source_documents` 内容；`_general_chat` 固定返回 `source_documents: []`（`src/services/rag_service.py:380`），`_agent_path` 也固定返回 `[]`（`src/services/rag_service.py:449-457`，尽管它其实检索过、把资料拼进了 query）。→ **诊断路径明明查了知识库，界面却不显示来源**。

**三态**：规则 + 分派已实现、已启用。诊断路径的来源丢失是已核实实现缺口，不是设计决定（`observed`）。LLM 判定的准确率**未验证**（需真实模型）。

**basis**：`observed`　**锚点**：`src/services/rag_service.py:20-51,54-73,202-213,380,452-457`、`src/services/question_analyzer.py:12-57`

---

### REQ-RAG-003 检索：混合（向量 + BM25 + RRF 融合）与它的陈旧陷阱

**用户预期**：问一个只在某份 PDF 第 7 页出现过的术语，应该能命中；命中后告诉我出自哪份文件哪一页。

**检索组织**（`src/retrieval/hybrid_retriever.py:151-193`）
1. 向量路：`VectorRetriever.retrieve(query, top_k*2, kb_ids)`（`src/retrieval/vector_retriever.py:12-27`）→ `embed_query` 再 `milvus_client.search(expr="kb_id in [...]")`。
2. 关键词路：`bm25.retrieve(query, top_k*2, kb_ids)`（`src/retrieval/bm25_retriever.py:70-122`）。
3. 两路都有 → **RRF 融合，常数 `_RRF_K = 60`**：`score += 1.0/(60+rank)` 累加后按融合分排序（`src/retrieval/hybrid_retriever.py:22,25-61`）。**不是加权求和**。
4. 只有一路有结果 → 直接用单路 top_k。
5. 两路都空 → 返回空列表，后续 prompt 里没有资料，模型按 prompt 要求回答"根据提供的信息无法回答"（`src/services/rag_service.py:518-532`）。

**融合结果的 score 语义有坑**：`_rrf_fusion` 排序用的是 RRF 分，但**返回给上层的 `score` 仍是原始分（向量优先，没有则用 BM25 分），不是 RRF 分**（`src/retrieval/hybrid_retriever.py:53-60`）。因此界面上的"相关度"数值不能当 RRF 融合分理解，两路来源的分值也不在同一量纲上。

**中文分词是 2-gram 滑窗，不是 jieba**：`_tokenize` 用 `re.findall(r"[一-鿿]+", text)` 取中文串后做相邻 2-gram 滑窗（单字保留），非中文按 `[^a-z0-9]` 切并丢弃长度 1（`src/retrieval/bm25_retriever.py:22-37`）。效果："连接拒绝"会被拆成 连接/接拒/拒绝 等二元组，词表里没有"连接拒绝"这个整体词——**召回靠字面碎片重叠，不是语义分词**。

**最大的行为陷阱：BM25 索引只在首次查询时建一次，此后不随新文档刷新**
- `_ensure_bm25_indexed` 首行短路 `if self._bm25_populated or bm25_retriever.is_indexed: return`（`src/retrieval/hybrid_retriever.py:85-86`）。
- 建索引用一条 SQL 从 SQLite 全量读 `WHERE kd.status = 2` 的 chunk（`src/retrieval/hybrid_retriever.py:97-101`）。
- 存在 `index_bm25_chunks()` 方法（`src/retrieval/hybrid_retriever.py:141-149`），但 `src/worker/tasks.py:34-232` 全文**没有任何调用**；`src/retrieval/bm25_retriever.py:43` 的 docstring 也自认"增删文档后需重新建索引"。
- 后果：**API 进程启动后第一次问答那一刻的知识库快照，就是此后 BM25 路的全部可见范围**。之后新上传并 `status=2` 的文档，向量路能查到、BM25 路查不到；纯字面命中（专有名词、型号、错误码）尤其吃亏。
- 已有索引失败时还会置 `_bm25_populated=True` 阻止重试（`src/retrieval/hybrid_retriever.py:137-139`）→ **一次建索引失败，本轮进程内 BM25 永久为空**。

**对照**：bm25 知识库的专用检索入口**每次现场重建**索引（`src/retrieval/knowledge_bm25.py:7-19`），所以它能查到新文档。**同一个"关键词检索"能力，两个入口的新鲜度不同**（见 `requirements/modules/kb-ingest.md` REQ-KB-007）。

**阈值未生效**：`RAG_MIN_SCORE = 0.10`（`src/settings.py:123`）在 `src/` 内**无任何业务引用**；`retrieve(min_score=...)` 的默认值是 `0.0`（`src/retrieval/hybrid_retriever.py:156`），调用方也没传 → **低分结果不会被过滤**。`_assess_retrieval_quality` 只把 `count/max/avg/below_0.5` 写进日志（`src/services/rag_service.py:125-140`），不参与任何判定。

**数据来源**：向量权威库是 Milvus collection `rag_documents_v2`（`src/settings.py:96`），但写入时**同时写本地** `data/vectors/vectors.npy`（`src/database/vector_db.py:128`），Milvus 不可用时读本地（`src/database/vector_db.py:172-174`）。

**三态**：混合检索、RRF、单路降级、本地向量降级全部已实现且默认启用。**索引增量刷新未实现**。本轮未验证（未启动服务，无法观测索引陈旧现象）。

**basis**：`observed`　**锚点**：`src/retrieval/hybrid_retriever.py:22-61,79-193`、`src/retrieval/bm25_retriever.py:22-122`、`src/retrieval/vector_retriever.py:12-27`、`src/retrieval/knowledge_bm25.py:7-19`、`src/settings.py:86,110`

---

### REQ-RAG-004 重排：真实在线调用，失败静默降级

**用户预期**：检索回来的段落要按"跟这个问题有多相关"重新排一遍，最相关的放最前面。

**实现**：`DashScopeReranker.rerank(query, documents)`（`src/retrieval/reranker.py:14-55`）
- `ENABLE_RERANK` 为真时调 `dashscope.TextReRank.call(model=settings.RERANK_MODEL, query, documents=texts, top_n=settings.RERANK_TOP_N, api_key=...)`（`src/retrieval/reranker.py:28-36`）。默认 `ENABLE_RERANK=True`（`src/settings.py:113`）、模型 `qwen3.7-text-rerank`（`src/settings.py:114`）、`top_n=5`（`src/settings.py:115`）。
- HTTP 200 → 用 `item.relevance_score` 覆盖 score，顺序按服务端返回（`src/retrieval/reranker.py:38-47`）。
- 非 200 → 记 `DashScope Rerank Error: {code} - {message}` 后 `documents[:top_n]`（`src/retrieval/reranker.py:49-51`）；异常同样截断（`src/retrieval/reranker.py:53-55`）。
- 检索侧因为要重排，会先多取：`initial_k = top_k*2 if ENABLE_RERANK else top_k`（`src/services/rag_service.py:471`）。

**降级后的可观察差异**：重排成功时 score 是 rerank 相关性分（0–1 语义）；降级时 score 是原始检索分（向量 L2 距离或 BM25 归一化分）。**界面只显示两位小数，用户无法区分这两种数值来源**。

**重排序开关的口径**：全局 `settings.ENABLE_RERANK` 仍是默认值，助手 `rag_config.enable_rerank` 可以覆盖它（见 REQ-RAG-007）；两者都没有时才用全局值。

**三态**：已实现、已启用（默认开）。在线调用是否成功取决于 DashScope 网络与 key，本轮不联网 → `unresolved`。

**basis**：`observed`　**锚点**：`src/retrieval/reranker.py:14-55`、`src/settings.py:130-132`、`src/services/rag_service.py:459-499`

---

### REQ-RAG-005 生成、来源回传与界面渲染

**用户预期**：答案要基于检索到的原文，不要自己编；答案下面要能看到用了哪几段。

**prompt 约束**（`src/services/rag_service.py:518-532`）：五条硬要求——不添加外部知识、上下文无相关信息时明确说"根据提供的信息无法回答"、**引用相关段落编号**、准确简洁、Markdown 输出。同一套要求也写在 `LLMClient.generate_response` 的默认 prompt 里（`src/llm/llm_client.py:176-207`）。

**context 拼法**：`历史背景:` + `检索到的资料:` + 可选 `系统指令:`（助手 `system_prompt`）（`src/services/rag_service.py:489-497`），每段格式 `段落 {i+1} (ID: {res.id}):\n{text}`（`src/services/rag_service.py:673-677`）。

**返回结构**：`{"query","answer","source_documents":[{id,text,score,metadata}]}`（`src/services/rag_service.py:655-671`），再由 `ChatResponse` 包一层 `session_id`（`src/api/routers/chat.py:164-169`）。`metadata` 里有 `filename / page / doc_id / kb_id`（写入侧见 `src/worker/tasks.py:182-193`）。

**界面渲染**：答案下方渲染「参考资料 · N」折叠块，每张卡片取 `metadata.filename`（缺失时回落「资料 i」），有 `metadata.page` 时显示「第 N 页」，右侧显示 `score.toFixed(2)` 与可展开正文片段（`frontend/src/views/Chat.vue:314-333`）。2026-12-09 之前这里只显示 `text.substring(0,50)`且不含文件名/页码，已修复。

**性能指标**：`_single_hop_query` 把 `first_token_latency` / `total_latency` 写进 `result["metrics"]`（`src/services/rag_service.py:536-539`），但 `chat.py` 落库时把 `metrics` 写成 `{}`（`src/api/routers/chat.py:153-162`），响应里也不含 metrics → **指标采集了但没有任何出口**。

**三态**：生成、来源回传与「文件/页码」渲染均已实现、已启用（渲染为界面层，未做 DOM 级验收）。metrics 无出口属已核实缺口。

**basis**：`observed`　**锚点**：`src/services/rag_service.py:501-543,655-677`、`frontend/src/views/Chat.vue:314-333`、`src/api/routers/chat.py:187-202`

---

### REQ-RAG-006 多跳问答

**用户预期**：难一点的问题要拆成几步查，而不是一次查完就编。

**实现**：`_rag_path` 判 `analysis and settings.ENABLE_MULTI_HOP and analysis.get("is_multi_hop")` 才走 `_multi_hop_query`（`src/services/rag_service.py:399-403`）。`ENABLE_MULTI_HOP=True`（`src/settings.py:144`），子查询上限 `MAX_HOP=3`（`src/settings.py:145`），`steps = sub_queries[:MAX_HOP]`（`src/services/rag_service.py:564`）。各步结果**按 id 去重**（`src/services/rag_service.py:572`），拼接 context 后再 rerank 或截断（`src/services/rag_service.py:576-583`），最后用 `generate_response` 生成（`src/services/rag_service.py:651`）。

**前提**：`sub_queries` 来自 LLM 分析器的 JSON（`src/services/question_analyzer.py:12-57`）。如果规则层先命中了 `chat`/`diagnosis`，**根本不会调分析器**（`src/services/rag_service.py:202-213`）→ 多跳只在"规则未命中 + 模型判为 knowledge + 判为 multi_hop"这条窄路上生效。

**可观察结果**：多跳与单跳的响应结构相同，`source_documents` 是去重后的合并集；**界面上无法区分**。

**三态**：已实现、已启用。实际触发率**未验证**（需真实模型）。

**basis**：`observed`　**锚点**：`src/services/rag_service.py:382-411,545-599`、`src/settings.py:144-145`

---

### REQ-RAG-007 助手检索参数：`top_k` 与重排开关生效，`hybrid_weight` 仍未接线

1. 前端助手表单（`frontend/src/views/Applications.vue:475-487`）只有「检索数量」一个输入（1–50），保存时写入 `rag_config.top_k`（`frontend/src/lib/applications.js:36-41`）；后端默认 `{"top_k": 5, "enable_rerank": True}`（`src/api/routers/assistant.py:24`），字段是 JSON（`src/database/models.py:188`）。
2. `chat.py` 把 `"rag_config": assistant.rag_config` 塞进 `assistant_config` 传给 `RAGService.query`（`src/api/routers/chat.py:133-142`）。
3. **`RAGService.query` 现在会读 `rag_config`**（`src/services/rag_service.py:167-174`）：`top_k = _resolve_top_k(请求值, rag_config)`，顺序是「请求显式传值 > 助手 `rag_config.top_k` > 默认 5」，非法值打 warning 后跳过、超过 50 夹到 50（`src/services/rag_service.py:85-104`）；`enable_rerank` 缺失时回落 `settings.ENABLE_RERANK`。
4. `ChatRequest.top_k` 的默认值已从 5 改为 `None`（`src/api/routers/chat.py:27`），聊天页「检索数量」留空即不发送该字段（`frontend/src/views/Chat.vue:120-121`，placeholder「跟随助手」，输入框在 `:371-380`）——这是让助手配置真正生效的前提：改动前前端固定发 `top_k: 5`，助手的值永远被覆盖。
5. 单跳（`src/services/rag_service.py:501-543`）、多跳（`:545-599`）、Agent 增强（`:422`）三条路径都改用解析后的 `rerank`，不再各自读 `settings.ENABLE_RERANK`；未传 `enable_rerank` 的旧调用点行为不变。
6. **仍未生效**：`hybrid_weight` 与 `rerank_top_n`——`HybridRetriever.retrieve`（`src/retrieval/hybrid_retriever.py:151-158`）没有该参数，`DashScopeReranker.rerank`（`src/retrieval/reranker.py:14-18`）的 top_n 取自 `settings.RERANK_TOP_N`。要接线必须改检索层，本次未做，已在 Q-07 留档。
7. 回归：`tests/test_assistant_rag_config.py`（18 条，覆盖回退顺序、非法值、三条路径的重排开关、无助手时的旧行为）。

**用户预期**：给助手设了 Top-K=10、开了重排序，问答就应该按这个来。

**结论**：`top_k` 与 `enable_rerank` 现在真的按助手配置走（回退顺序：请求 > 助手 > 全局）；`hybrid_weight` 与 `rerank_top_n` 仍是"存了但不生效"，需要改检索层才能接线，已在 Q-07 留档。

**三态**：`top_k`/`enable_rerank` 已实现、已启用、未验证（真实模型下未实测）；`hybrid_weight`/`rerank_top_n` 存取已实现、生效未实现。

**basis**：`observed`（`tests/test_assistant_rag_config.py` 18 条锁定回退顺序与三条路径的重排开关）　**锚点**：`src/services/rag_service.py:85-104,151-232,459-499,501-543,545-599,601-623`、`src/api/routers/chat.py:27,133-150`、`src/api/routers/assistant.py:24`、`src/database/models.py:188`、`src/retrieval/hybrid_retriever.py:151-158`、`src/retrieval/reranker.py:14-18`、`frontend/src/views/Chat.vue:21,120-121,371-380`、`frontend/src/views/Applications.vue:475-487`、`frontend/src/lib/applications.js:36-41`

---

### REQ-RAG-008 会话与短期记忆

**用户预期**：同一个会话里接着问，模型要记得上一轮；刷新页面能看到历史；删了会话就真没了。

**会话**：`POST /api/v1/chat/` 与 `/chat/stream` 未传 `session_id` 时创建，传了就复用；**他人会话 → 403**（`src/api/routers/chat.py:98-125`，同步与流式共用 `_resolve_request_context`，403 在 `:124`）。会话 CRUD：`POST /sessions`（`:272`）、`GET /sessions`（`:301`）、`GET /sessions/{session_id}/messages`（`:308`）、`DELETE /sessions/{session_id}`（`:322`）、`DELETE /sessions`（`:347`，body 为 `List[str]`）。

**短期记忆**：Redis，key 按 session；`get_short_term_memory(session_id, limit=10)` 取 `lrange(0, limit-1)` 后 `reverse()` 成时间正序（`src/services/memory_service.py:30-53`）；写入 `lpush` + `ltrim(0, history_limit-1)` + `expire(ttl)`（`src/services/memory_service.py:55-64`）。默认 `window_size=10`（`src/services/rag_service.py:176-178`）、`SHORT_TERM_MEMORY_TTL=3600`（`src/settings.py:194`）、`MEMORY_HISTORY_LIMIT=10`（`src/settings.py:196`）。Redis 异常时**返回空列表、只记日志**（`src/services/memory_service.py:56,62`）→ 记忆失效不影响问答可用性。

**会话隔离在界面上的表现**：切换助手/知识库**不会**再清空当前对话——`watch(selectedAssistant)` / `watch(selectedKB)` 那套 `newChat()` 已在提交 `98d1d4e` 中删除，现在文件中只剩 `watch(() => messages.value.length, scrollBottom)`（`frontend/src/views/Chat.vue:180`）。会话上下文由 `session_id` 决定：只有点「新建会话」（`newChat()`，`:73-92`）或选中另一个会话（`select(id)`，`:55-72`）才换上下文。`select()` 会把 `form.assistant_id` 同步为该会话记录的助手（`:59-60`），所以切助手不再影响正在看的会话。

**删会话的真实影响**：先删 `ChatInteraction` 行 → 再删 `ChatSession` → 再 `clear_short_term_memory`（清缓存失败只 `print`）（`src/api/routers/chat.py:334-345`）。**不清 Milvus / 本地向量库**（那里本来就只存文档 chunk，不含对话）。

**三态**：已实现、已启用。Redis 是否在线本轮未核实 → `unresolved`（离线时行为已明确：静默降级）。

**basis**：`observed`　**锚点**：`src/api/routers/chat.py:65-145,187-202,301-363`、`src/services/memory_service.py:30-69`、`src/settings.py:217-219`、`frontend/src/views/Chat.vue:55-92,161-180`

---

### REQ-RAG-009 权限与知识库可见性边界

**用户预期**：只能用自己有权访问的知识库问问题；不该因为传了个别人的 kb_id 就被拒绝整次问答。

**实现细节**
- 传 `assistant_id` 时：助手不存在 → 404 `Assistant not found`；`assistant.user_id != current_user.id` → 403（`src/api/routers/chat.py:76-82`）。通过后 `kb_ids = assistant.kb_ids`（`src/api/routers/chat.py:85`）。
- 否则若传 `kb_id` → `kb_ids = [kb_id]`（`src/api/routers/chat.py:86-88`）。
- 随后过滤：**只保留 owner 是当前用户、或 `is_public=True` 的库**（`src/api/routers/chat.py:90-96`）。
- **无效库被静默丢弃，不报错**（`src/api/routers/chat.py:90-96` 无 raise）。后果：
  - 传一个别人的私有库 id → 不报 403，`valid_kb_ids` 变空 → 意图若判为 knowledge，`has_kb` 为假 → **降级成纯聊天回答**，用户拿到一个没查过任何资料、却看起来正常的答案。
  - 助手绑了 3 个库，其中 1 个被删 → 静默只用剩下 2 个。
- 登录态：前端 `api` 拦截器统一加 `Authorization: Bearer ...`（`frontend/src/lib/api.js:15-16`）；路由守卫**只检查 token 是否存在，不校验是否过期**（`frontend/src/router.js:119-129`）→ token 过期时页面能进，点发送才 401。

**三态**：已实现、已启用。"静默丢弃"是可观察的行为偏差，是否算缺陷需产品定义（`unresolved`）。

**basis**：`observed`　**锚点**：`src/api/routers/chat.py:76-96`、`frontend/src/lib/api.js:10-55`、`frontend/src/router.js:119-129`

---

### REQ-RAG-010 模型白名单与失败时的用户可见性

**用户预期**：下拉里能选的模型就一定能用；出错了要告诉我错在哪，而不是给我一段"Error generating response: …"。

**模型白名单**：`ChatRequest.llm_model` 校验对照 `settings.AVAILABLE_MODELS`（`src/settings.py:87-89`），不在白名单时抛 `不支持的模型: {v}，可用模型: ...`（`src/api/routers/chat.py:22-41`）。前端下拉数据来自 `GET /api/v1/health/models`（`src/api/routers/health.py:350-371`，无鉴权）；前端用 `Promise.allSettled` 并发拉取，该请求失败时下拉为空、`form.llm_model` 保持空串（请求里发 `null`，由后端回落默认模型），不再硬编码兜底模型名（`frontend/src/views/Chat.vue:29-45,356-369`）。`LLMClient` 内部还有一层兜底：模型不在白名单就回落到默认模型（`src/llm/llm_client.py:100-140`）。

**可重试的失败**：`APIConnectionError / APITimeoutError / InternalServerError / RateLimitError / httpx.TimeoutException / ConnectError / RemoteProtocolError` 会触发 fallback 模型（`src/llm/llm_client.py:17-25,97`）。

**失败时的界面**：
- 界面路径：SSE `error` 事件 → `streamError` → 抛出后删掉占位气泡、恢复输入框内容，并在消息区底部渲染 `role="alert"` 红色提示（`frontend/src/views/Chat.vue:136-138,145-148,335-337`）。
- 生成函数自身异常**不抛**，而是返回字符串 `Error generating response: {e}`（`src/llm/llm_client.py:174`、`:289`）；流式版本改为 `yield "[生成出错: {e}]"`（`:306-308`）→ **HTTP 200，answer/最后一个 token 就是这句英文错误**，前端把它当正常答案渲染成 Markdown。
- 检索/生成中途断开：`chat_stream` 捕获异常后发 `{"type":"error","message":...}` 并记 `[chat/stream] SSE 流异常`（`src/api/routers/chat.py:262-267`）。
- 全局异常 handler 兜底返回 500 `{"detail":"服务处理异常，请稍后重试"}`（`src/main.py:246-252`）。

**三态**：已实现、已启用。"错误字符串当答案返回"是已核实的行为，属体验缺口（`observed`）。真实模型可用性本轮未验证。

**basis**：`observed`　**锚点**：`src/api/routers/chat.py:22-41,263-266`、`src/llm/llm_client.py:17-25,100-174,274-308`、`src/api/routers/health.py:350-371`、`frontend/src/views/Chat.vue:41-44,136-148,335-337,356-369`

---

## 3. 三态汇总（本模块）

| 能力 | 已实现 | 已启用 | 已验证 |
|---|---|---|---|
| 统一流式问答（SSE，含 `sources` 先行） | 是 | 是 | 是（`tests/test_rag_stream.py` 4 例） |
| RAG 问答流式 | 是（`query_stream` 与同步共用检索链路） | 是 | 是（契约级；真实模型未实测） |
| 规则意图快过滤（长度/问候/诊断词） | 是 | 是 | 否 |
| LLM 意图 + 多跳判定 | 是 | 是 | 否（需模型） |
| 六格分派矩阵 | 是 | 是 | 否 |
| 混合检索（向量 + BM25 + RRF，k=60） | 是 | 是 | 否 |
| 单路降级 | 是 | 是 | 否 |
| BM25 索引随新文档增量刷新 | **否**（仅进程首次建一次） | — | — |
| Milvus 不可用降级本地 npy | 是 | 是 | 否 |
| DashScope rerank 在线调用 | 是 | 是 | 否（不联网） |
| rerank 失败降级截断 | 是 | 是 | 否 |
| 多跳（MAX_HOP=3） | 是 | 是 | 否 |
| 来源回传 `source_documents` + metadata | 是 | 是 | 否 |
| 界面显示文件名/页码 | 是（折叠来源卡片 + 页码 + 分数，`Chat.vue:314-333`） | 是 | 否（未做 DOM 级验收） |
| 诊断路径回传来源 | **否**（固定 `[]`） | — | — |
| `RAG_MIN_SCORE` 过滤 | **否**（死配置，调用方传 0.0） | — | — |
| 助手 `rag_config.top_k` / `enable_rerank` 生效 | 是（请求 > 助手 > 全局回退） | — | 否（真实模型未实测） |
| 短期记忆（Redis，window 10，TTL 3600） | 是 | 是 | 否 |
| 长期记忆 | 是（`enable_long_term` 为真且带 `user_id` 时召回并写回） | 是 | 否（真实模型未实测） |
| 会话 CRUD + 他人会话 403 | 是 | 是 | 否 |
| 无效 kb 静默丢弃 | 是（行为如此） | 是 | 否 |
| metrics（首字/总时延）对外暴露 | **否**（落库写 `{}`，响应不含） | — | — |

---

## 4. 未决与缺口（汇总到 `specs/questions.md`）

1. **助手 `rag_config` 的 `hybrid_weight` / `rerank_top_n` 不生效**（`src/retrieval/hybrid_retriever.py:151-158` 无该参数、`src/retrieval/reranker.py:12-18` 取 `settings.RERANK_TOP_N`）：这两个字段在 `src/` 内无读取点。`top_k` 与 `enable_rerank` 已于 2026-12-02 接线生效（见 REQ-RAG-007）。
2. **BM25 索引不随新文档刷新**（`src/retrieval/hybrid_retriever.py:85-86,141-149`）：`index_bm25_chunks` 无调用方。新文档只能被向量路召回，纯字面命中失准；且首次建索引失败后本轮进程永久无 BM25（`src/retrieval/hybrid_retriever.py:137-139`）。
3. ~~**界面不显示来源文件名/页码**~~（2026-12-09 已修）：答案下方渲染「参考资料 · N」折叠块，每张卡片取 `metadata.filename`，缺失时回退「资料 i」；正文片段取 `content/text/page_content`（`frontend/src/views/Chat.vue:314-333`）。
4. ~~**RAG 路径无流式、无"检索中"反馈**~~（2026-12-09 已修）：统一走 `POST /chat/stream`，`sources` 早于首个 token，生成期间显示"正在生成回答"占位（`frontend/src/views/Chat.vue:310-313`）。剩余缺口：Agent 路径内部是多步工具编排，整段答案作为**单个 token** 下发，过程仍不可见（`src/services/rag_service.py:315-326`）。
5. **诊断路径固定回传 `source_documents: []`**（`src/services/rag_service.py:449-457`），即使检索过。
6. **`RAG_MIN_SCORE` / `TOP_K` 死配置**（`src/settings.py:121-123`），低分片段不过滤。
7. **无效 kb 静默丢弃**（`src/api/routers/chat.py:90-96`）：应报错还是静默降级，需产品决定。
8. **错误字符串当正常答案返回**（`src/llm/llm_client.py:174`，流式版 `:308`）：HTTP 200 + `Error generating response: …`。
9. ~~**长期记忆空实现**~~（2026-12-02 已接通）：`add_long_term_memory` / `retrieve_long_term_memory` 已是真实读写，`RAGService.query` 在 `enable_long_term` 为真且带 `user_id` 时召回并写回（`src/services/rag_service.py:189-198,250-251`）；存储是独立的 `src/database/long_term_memory_store.py`（`data/memory/`），**不再复用文档向量库**。`LONG_TERM_MEMORY_COLLECTION`（`src/settings.py:218`）仍是零引用——存储改用了本地独立文件，这个 settings 字段可以删。剩余限制：召回条数固定 3 条、无时间衰减、无去重与容量上限。
10. **Celery / Milvus / Redis / DashScope 在线状态**：本轮不联网，一律 `unresolved`（对应 `specs/questions.md` Q-21）。

---

## 5. 参考锚点清单

- 问答端点：`src/api/routers/chat.py:22-47,65-145,148-185,187-202,205-267,269-363`
- 编排：`src/services/rag_service.py:14-140,143-358,360-677`
- 意图：`src/services/question_analyzer.py:12-57`
- 检索：`src/retrieval/hybrid_retriever.py:22-61,79-193`、`src/retrieval/vector_retriever.py:12-27`、`src/retrieval/bm25_retriever.py:22-122`、`src/retrieval/knowledge_bm25.py:7-19`、`src/retrieval/reranker.py:14-55`
- 向量：`src/database/vector_db.py:108-218`、`src/database/local_vector_store.py:150-226`
- 模型：`src/llm/llm_client.py:17-25,60-282`、`src/settings.py:55,87-92,130-132,144-145`
- 记忆/会话：`src/services/memory_service.py:12-76`
- 前端：`frontend/src/views/Chat.vue:1-181,314-337,339-400`、`frontend/src/lib/api.js:10-55`、`frontend/src/lib/api.js:57`
- 模型对象：`src/database/models.py:169-203`（Assistant / AssistantVersion）
