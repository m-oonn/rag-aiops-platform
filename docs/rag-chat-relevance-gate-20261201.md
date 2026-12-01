# 问答接口的知识来源门槛：把「无关片段」挡在 source_documents 之外

日期：2026-12-01
范围：`src/settings.py`、`src/services/rag_service.py`、`.env.example`、`tests/test_rag_chat_relevance_gate.py`。
全程零模型调用、零付费请求，不写账本。

## 一、要解决的问题

`docs/ops-rag-aiops-acceptance-20261124.md:10` 记录了一个已复现缺陷：

> 问手册里没有的月球基地建成年份，模型正确说没有信息，但接口仍返回 5 条无关手册来源（最高向量分 0.253）。

这里要区分两件事。模型**说对了**（它没有编造），但接口**返回了来源**。对一个运维知识库问答产品
来说，"我没有依据"和"我引用这五段"是互相矛盾的两个信号；用户看到五条引用会直接推断这些引用
支撑了回答。所以缺陷在接口契约，不在模型生成。

## 二、现场数据（定门槛的依据）

读 `runtime/ops-rag-aiops-20261124/rag-live.json` 与同场 `rag-live.stdout.log`。同一套手册、
同一个 embedding、同一次运行里有两组查询：

| 查询性质 | 5 条来源的向量分 | 日志 |
| --- | --- | --- |
| 可答问题 | 0.7423 / 0.6990 / 0.5960 / 0.4893 / 0.5870 | `[retrieval_quality] count=5 max=0.742 avg=0.623 below_0.5=1/5` |
| 手册中不存在 | 0.2431 / 0.2079 / 0.2313 / 0.2530 / 0.1875 | `[retrieval_quality] count=5 max=0.253 avg=0.225 below_0.5=5/5` |

两批之间存在 **0.253 → 0.489** 的空档。门槛取 0.30 就落在这个空档里：高于无关批的最高分，
低于可答批的最低分。这不是拍出来的数字，是这两批实测分布之间唯一的分界带。

同场另一条更极端的无关查询 `zxquantumentanglementxqz`（`rag-retrieval.json`）返回
`results: []`、`model_calls: 0` —— 说明检索层本身在完全无匹配时能返回空。所以缺陷不在检索，
而在 `_format_response` 把 `results` 全量映射成 `source_documents`（`src/services/rag_service.py:337`
附近）：只要有返回，就全部当成来源。

## 三、为什么不能直接用 `RAG_MIN_SCORE`

`src/settings.py:120` 已有 `RAG_MIN_SCORE: float = 0.10`，但它在做主链路之前就被用在别处：
`mcp_servers/rag_server.py:124` 是唯一做阈值过滤的路径，口径是 MCP 工具（供 Agent 调用）。
那条路径的分数量纲和 `/api/v1/chat/` 不完全一样，而且 0.10 明显低于这里的分界带：

- 用 0.10，无关批的 0.253 全部通过 —— 修的正是这条缺陷，等于没修。
- 把 0.10 改成 0.30，会连带改动 MCP 工具的返回口径，那不是本次要改的东西。

因此新增独立设置 `RAG_CHAT_MIN_SCORE: float = 0.30`（`src/settings.py:124`），并在注释里写明
它与 MCP 口径分开的原因，避免后来者看到两个相似数字就去合并。

## 四、改动

1. `src/settings.py:120-124`：保留 `RAG_MIN_SCORE`，新增 `RAG_CHAT_MIN_SCORE = 0.30`。
2. `src/services/rag_service.py:49` 新增模块级 `_filter_relevant(results, stage)`：
   - 保留 `r.score is not None and r.score >= settings.RAG_CHAT_MIN_SCORE`；
   - 丢弃任何一条时打一行 `[retrieval_gate] {stage}: 丢弃 N 条低于 X 的片段，保留 M 条`，
     让线上能直接看出门槛是否在生效、挡掉了多少；
   - 无评分结果（`score is None`）一律丢弃 —— 和 MCP 侧 `r.score is not None and ...` 同口径，
     判不了相关性就不该出现在"来源"里。
3. `src/services/rag_service.py:275`：`_single_hop_query` 在**重排之后、拼上下文之前**过滤。
   位置很关键：`src/retrieval/reranker.py:40` 的 `original_doc.score = item.relevance_score`
   会把 score 覆盖成重排相关度，放在重排之前过滤等于用错误的分数判断。
4. `src/services/rag_service.py:352`：`_multi_hop_query` 在合并、重排、截断之后过滤
   `all_results`。多跳的中间步骤上下文仍保留各子查询结果（那是给模型串联推理用的），
   但最终检索结果和 `source_documents` 只认重排后达标的部分 —— 否则低分子查询会借合并
   混进对外来源。
5. `.env.example`：跟随 `RAG_MIN_SCORE=0.1` 补注释与 `RAG_CHAT_MIN_SCORE=0.3`
   （`tests/test_configuration_audit.py` 会校验新增设置必须出现在示例文件里，漏了就直接失败）。

## 五、门禁测试

`tests/test_rag_chat_relevance_gate.py`，7 项，全部取自上面那张表的真实分数：

| 用例 | 断言 |
| --- | --- |
| `test_threshold_sits_in_the_gap_between_the_two_recorded_batches` | `max(无关批) < 门槛 < min(可答批)`，把「门槛落点」本身固化成测试 |
| `test_unrelated_question_returns_no_sources_and_no_context` | 无关提问 `source_documents == []`，且提示词里不含任何片段文本 |
| `test_answerable_question_keeps_all_sources` | 可答提问 5 条来源原样保留，分数列表相等（防误伤） |
| `test_boundary_score_is_kept_and_just_below_is_dropped` | 恰好等于门槛保留，低 0.001 丢弃（边界口径） |
| `test_multi_hop_also_gates_merged_results` | 子查询 0.61 保留、0.21 丢弃，且最终上下文里没有低分片段 |
| `test_filter_relevant_drops_unscored_results` | `score=None` 的结果不进来源 |
| `test_gate_uses_its_own_threshold_not_the_mcp_one` | 把 `RAG_MIN_SCORE` 改成 0.9，0.74 的片段仍保留 —— 两口径独立 |

写测试踩到的两个坑，记下来避免重犯：

- `SearchResult.score` 是必填 `float`（`src/models/vector.py:9`），传 `None` 会抛
  `pydantic_core.ValidationError`。要构造"无评分结果"必须用 `SimpleNamespace`，不能用 `SearchResult`。
- `_multi_hop_query` 走的是 `generate_response`，`_single_hop_query` 走
  `generate_response_with_metrics`。取提示词的辅助函数必须两个都兜，否则会
  `cannot unpack non-iterable NoneType object`。

## 六、验证

- `pytest tests/test_rag_chat_relevance_gate.py` → `7 passed`。
- RAG 相关回归（`test_rag_chat_relevance_gate` / `test_rag_server` / `test_intent_router` /
  `test_chat_functional` / `test_chat_agent_integration` / `test_hybrid_retriever` /
  `test_configuration_audit` / `test_knowledge_conditions`）→ `28 passed, 52 deselected, 19 errors`。
- 19 个 error 全部是同一条 `OSError: could not create numbered dir with prefix pytest- in
  C:\Users\Administrator\AppData\Local\Temp\...\pytest-of-Administrator after 10 tries`，
  即本机既有的「低完整性 + pytest 以 0o700 建目录」环境问题（见
  `docs/aiops-protection-opportunity-20261201.md` 第七节），与本次改动无关。

## 七、能力边界

- 这一版只处理「有分数但分数低」的情况。如果 embedding 或向量库整体漂移，让无关片段也拿到
  0.4 以上，门槛不会救 —— 那需要检索侧的召回质量工作，不是阈值能解决的。
- 门槛 0.30 是从**一套手册 + 一次运行**的分数分布得出的。换语料、换 embedding 模型、换
  reranker 都要重新看分布；所以测试里固化了「门槛必须落在两批之间」这条性质，而不是只固化
  数字本身。
- 没有做「部分相关」的降级（比如只保留 1 条并标注置信度低）。过滤后为空时，接口返回空来源，
  由模型按既有提示词说明无信息 —— 这条路径在 11-24 的实跑里模型已经做对了，本轮只是让它
  不再自相矛盾。
