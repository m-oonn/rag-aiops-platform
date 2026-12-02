# 那 10 条链路经验，逐条回代码核对（2026-12-02）

上一轮我给出了 10 条「从链路里能汲取的经验」。这一轮把它们逐条拿回代码里核对：
**哪些真的改了、哪些只是我写进文档里、哪些改了一半。**

核对方式只有一种：在仓库里找到对应的判断语句或调用点，找不到就算没做。
不看文档怎么说，只看代码怎么做。

## 结论速览

| 判定 | 条数 | 编号 |
|---|---|---|
| 真落地（代码里有对应实现，且有测试） | 8 | 4、10、7、9、5、8、2、1 |
| 部分落地（改了其中一处，同类问题还在） | 1 | 3 |
| 没落地（只在文档里说过） | 0 | — |
| 核对中新发现 | 1 | 降级后永不恢复（**已修**） |

> 核对当天修了 8 条：1 在 `1237e86`（存量文档超时回收），7 与 6 在 `5c647dd`（矛盾判定
> 收敛为引擎唯一函数、免费预检真正校验付费入口），9 与「降级后永不恢复」在 `a6096e0`
> （日志按进程分片、降级后重连并补齐本地增量），8 在 `6543de9`（多跳上下文只喂达标片段），
> 5 在 `d6ff4f7`（部署物用源码指纹自证），2 在 `ab10123`（健康检查区分「服务在但报错」
> 与「连上就行」）。每条的具体改法与实测见各自小节末尾的「已修」段。

第 3 条只做到部分：`a6096e0` 让分叉不再永久（重连后把本地新增补进 Milvus），
但 `insert` 仍然无条件双写本地，没有改成对称同步——理由写在第 3 节末尾。

核对时的达成率是 2/10（4 号与 10 号）；当天补修后是 8/10（4、10、7、9、5、8、2、1），
另有 1 条部分落地（3 号），没有仍然完全没做的。

需要说明的是，这 10 条里有的本来就不该在「修 bug」时一起做（比如 9 的日志分片是独立改动），
所以更准确的说法不是「10 条里只做了 2 条」，而是：
**核对那一刻，凡是我把它当成「同类问题」写下来的，只有 4 号真的按同类问题处理了。**

---

## 一、逐条裁定

### 1. 投递成功 ≠ 有人消费 —— **已修（`1237e86`）**

- 有的部分：`src/api/routers/knowledge_base.py:170`
  ```python
  if not _worker_online():
      doc.celery_task_id = None
      db.commit()
      background_tasks.add_task(process_document, doc.id)
      return None
  ```
  `_worker_online()`（`:49`）用 `celery_app.control.ping(timeout=1.0)` 探活，10 秒 TTL 缓存。
  测试在 `tests/test_capability_health.py`，三条：无 Worker 走兜底、有 Worker 走 Celery、TTL 内只探一次。
- 缺的部分：**这只对新上传生效**。已经躺在 broker 里的存量消息，没有任何超时回收机制——
  全仓只有手动接口 `POST /documents/{doc_id}/retry`（`:497`）和 `batch-retry`（`:451`）。
  `celery_app.py:20` 的 `task_time_limit=600` 是「执行超时」，不是「无人消费超时」。
- 判定：新问题挡住了，老问题（已经卡住的那批）仍然只能人工点重试。

#### 已修（2026-12-02）

存量那半也补上了，不再只靠人工点重试：

- `KnowledgeDocument` 增加 `updated_at`（`src/database/models.py`，`onupdate=func.now()`）。
  判龄必须看「状态最后一次变化」而不是 `created_at`——一个正常跑了 20 分钟的大文档，
  按创建时间算会被误判成卡住，然后被重新派发一遍，等于自己制造重复处理。
- 新增 `src/services/document_watchdog.py`：取 `status in (0, 1)` 且
  `updated_at`（缺失回落 `created_at`）超过阈值的文档，重新派发一次。三个刻意的取舍：
  - **不改 status**。把「处理中」退回「待处理」会让页面进度回跳，而重新派发本身
    已经足够触发处理，状态由 Worker 自己推进。
  - **单条失败不影响整批**。派发异常只 `logger.warning`，继续下一条。
  - **每轮有条数上限**（默认 20），避免一次把队列灌爆。
- `src/main.py` 起后台循环（默认每 5 分钟一轮），**首轮先等一个间隔再扫**：启动瞬间扫
  会和新上传抢同一个 Worker，也会让短生命周期进程（测试里的 `TestClient`）在退出前
  就开始派发真实文档。这个延迟不是可选的——不加时全量测试有 31 条失败，原因是后台
  线程真去处理真实库里的历史文档，抢 CPU/DB/日志，把别的用例拖崩。
- 四个配置项进 `src/settings.py` 与 `.env.example`（`DOCUMENT_WATCHDOG_ENABLED` /
  `DOCUMENT_STALE_AFTER_SECONDS=900` / `DOCUMENT_WATCHDOG_INTERVAL_SECONDS=300` /
  `DOCUMENT_WATCHDOG_BATCH=20`），可整体关闭或调阈值。
- 验证：`tests/test_document_watchdog.py` 6 项（只回收超时未完成的、不改状态、单条失败
  不影响整批、批量上限、缺 `updated_at` 回落 `created_at`、阈值来自 settings）；
  真实库上实测命中 5 条历史卡住文档（id 6/7/8/9/16，2026-07 创建，文件都还在）；
  全量 `pytest` **3058 passed, 106 deselected**（watchdog 保持默认启用）。

### 2. 健康检查要测能力，不测连接 —— **已修（`ab10123`）**

- 有的部分：`src/api/routers/health.py` 的 `_check_milvus()` 改成按能力判——
  `utility.has_collection` → `utility.load_state` → 加载失败就返回 `degraded` 并说明「检索已降级到本地向量库」。
  现场验证过：重启后 Milvus 卡在 `loading`，接口如实返回 `degraded`，假绿消除。
- 缺的部分：**同类问题只改了这一个**。逐项核对其余 7 项后，分成两类：

  | 检查项 | 实际做法 | 是否「只测连接」 |
  |---|---|---|
  | `_check_milvus`（`:168`） | 建集合/加载集合/尝试 load | 已改成测能力 |
  | `_check_redis`（`:156`） | `await r.ping()` | 否，测了读写往返 |
  | `_check_minio`（`:214`） | `client.bucket_exists(bucket)` | 否，测了桶可访问 |
  | `_check_rabbitmq`（`:135`） | `pika.BlockingConnection(...)` + `conn.close()` | **是**，只建连不开 channel |
  | `_check_http`（`:117`） | `session.get(url)` 有响应即 `ok` | **是**，任何状态码都算健康 |
  | `_check_probe`（`:262`） | `if resp.status < 500: return ok` | **是**，500 以下全算健康 |

  其中 `_check_http` 的注释直接写着「任何 HTTP 响应都算可达，不要求 200」——这是**有意为之**，
  因为 MCP 服务对 `/health` 可能返回 404。但同一个函数也被用来检查 `monitor`/`cls`/`rag`/`change`
  这些本该返回 200 的服务，于是「服务返回 503」和「服务正常」在健康检查里无法区分。
- 判定（核对时）：经验本身是对的，但只应用在 Milvus 一处；另外三项仍是「连上就行」，
  其中 `_check_http` 的宽松判定是设计取舍带来的副作用，不是疏忽。

#### 已修（2026-12-02）

先量了一遍真实返回，确认「404 是正常的」这个前提对谁成立：

| 服务 | `/health` 实际返回 | 说明 |
|---|---|---|
| `mcp_monitor`（8104） | 404 | 只在 `/mcp` 上接 JSON-RPC，`initialize` 200 |
| `mcp_cls`（8103） | 404 | 同上 |
| `knowledge`（8105） | 404 | 同上 |
| `mcp_change`（8106） | 404 | 同上 |
| probe 网关（18767） | 200 | 有自己的 `/health` |

所以问题不在「404 该不该算可达」（该算），而在**同一个函数既判 MCP 服务又判业务服务**，
无法表达「服务在、但它在报错」。改法是把两种语义拆开：

```python
async def _check_http(name: str, url: str, timeout: float = 3,
                      healthy_below: int = 500) -> dict:
    ...
    if resp.status < healthy_below:
        return {"status": "ok", "error": None, "detail": f"HTTP {resp.status}"}
    return {
        "status": "degraded",
        "error": f"服务可达但返回 HTTP {resp.status}",
        "detail": f"HTTP {resp.status}",
    }
```

- 默认阈值仍是 500，所以 MCP 的 404 依然算 `ok`（行为不变），但 5xx 从 `ok` 变成 `degraded`，
  面板上能显示「服务在，但它在报错」。
- `_check_rabbitmq` 补上真正开一次 channel：

```python
        conn = pika.BlockingConnection(params)
        try:
            channel = conn.channel()
            channel.close()
        finally:
            conn.close()
```

- 新增用例（`tests/test_health_dependencies.py`）：
  - `test_missing_health_route_is_still_reachable`（200/204/404 → `ok`，且 `detail` 带状态码）
  - `test_server_error_is_reported_as_degraded_not_ok`（500/502/503 → `degraded`，`error` 含状态码）
  - `test_rabbitmq_check_opens_a_channel`（断言调用序列 `connect → channel → channel.close → conn.close`）
- 实测（本机 8 项全在线）：`mcp_monitor/mcp_cls/knowledge` 均 `ok | HTTP 404`，
  `rabbitmq/redis/milvus/minio/llm` 全 `ok`，`overall: ok` —— 升级后没有把正常状态误报成故障。
- `_check_probe` 的 `< 500` 语义与新的 `_check_http` 一致（probe 有独立 `/health` 且返回 200），
  保持原样，不再单独改。

### 3. 降级是分叉，不是开关 —— **部分落地（分叉已收敛，双写仍在，`a6096e0`）**

`src/database/vector_db.py` 的实际行为：

| 行 | 代码 | 后果 |
|---|---|---|
| `:128` | `self._local_store.insert(records)` | 插入**无条件双写**（Milvus 可用时也写本地） |
| `:174` / `:203` | `return self._local_store.search(...)` | 只有 `not self._available` 时才读本地 |
| `:209` | `self._local_store.delete_by_kb_id(kb_id)` | 删除也是双写 |

- 没有 merge、没有 replay、没有「Milvus 恢复后把本地补齐」的代码（全仓搜 `merge`/`replay`/`sync` 在 `vector_db.py` 里为 0 命中）。
- 后果一：Milvus 不可用期间写入的数据，Milvus 恢复后**不在 Milvus 里**，只在本地文件里，而检索走 Milvus → 那批数据静默消失。
- 后果二：Milvus 可用期间也在双写本地，两份副本随时可能分叉，没人知道哪份是对的。
- 判定（核对时）：这条我在文档里写了三次，代码一行没动。
- **已修（`a6096e0`）**：`MilvusClient` 增加降级后重连与恢复时补齐。
  - `_schedule_reconnect()` 按 `settings.MILVUS_RECONNECT_SECONDS`（默认 30 秒，0 = 关闭）
    排下一次尝试时刻；`_ensure_available()` 在 `insert` / `search` / `flush_now` /
    `delete_by_kb_id` 四处入口先调用它，到点才重连，失败就重新排期，不抛异常。
  - 重连成功后 `_backfill_from_local()` 把本地库里 Milvus 没有的记录补写进去：
    新增 `LocalVectorStore.snapshot()` 返回带 **embedding** 的副本（`get_all_chunks()`
    只有 text/metadata，补不进向量），再用 `_existing_ids()` 按 id 去重，避免重复写入。
  - `_write_milvus()` 抽出来给 `insert` 与补齐共用，写入逻辑只有一处。
  - 测试 `tests/test_vector_store_recovery.py` 7 条，其中三条直接锁住这次的行为：
    `test_reconnect_switches_back_and_backfills_only_new_records`（只补新增，`kept` 不重写）、
    `test_backfill_keeps_vectors_not_just_text`（补齐的是向量而不是空壳）、
    `test_failed_reconnect_keeps_serving_from_the_local_store`（重连失败继续降级、重新排期）。
  - 仍然保留的：`insert` 依旧无条件双写本地。分叉不再是「永久」，但本地库会随 Milvus
    可用时长一起增长；这条只做到「恢复后能收敛」，没做到「不需要双写」。
  - 为什么没改成「只在降级时写本地」：Milvus 写入失败时同样需要本地兜底，而失败是
    逐次发生的，不是进程级开关；要判断「这一次写成功了吗」就得把双写拆成两段事务，
    代价大于收益。所以这一条保持部分落地，写进文档而不是硬改成对称同步。

### 4. 字段被下游覆盖，过滤就得往后放 —— **真落地**

- `src/retrieval/reranker.py:45` `original_doc.score = score` —— 重排确实把原始检索分覆盖成重排分。
- `src/services/rag_service.py:275` `search_results = _filter_relevant(search_results, "single_hop")`（在重排之后）
- `src/services/rag_service.py:352` `all_results = _filter_relevant(all_results, "multi_hop")`（在重排之后）
- 测试：`tests/test_rag_chat_relevance_gate.py` 7 条。
- 判定：唯一一条完整落地的。

### 5. 部署物必须能证明和源码一致 —— **已修（`d6ff4f7`）**

- 核对时：`scripts/windows_probe.py` 全文搜 `sha256` / `hashlib` / `signature` / `fingerprint` **0 命中**；
  `_deploy_runtime()`（`:69`）只是 `shutil.copytree` 拷过去；`scripts/verify_installed_windows_probe.py:89`
  唯一的版本校验是 `assert value['payload']['probe_version'] == '1.0.1'`，而 `'1.0.1'` 是
  `src/probe/protocol.py:70` 里的硬编码常量，改代码不会改它。后果：这次是手工 `Copy-Item` 同步 6 个文件、
  手工删 pyc、手工重启服务，升级完没有任何机制能证明部署目录和仓库一致。
- **已修**：新增 `src/probe/fingerprint.py`，对 `src/probe` 下全部 `.py`（跳过 `__pycache__`）
  按「相对路径 + 内容 sha256」排序后整体哈希，只依赖文件内容、不依赖 mtime 与路径分隔符，
  因此仓库与部署目录可以直接比较。
  - `src/probe/windows/collector.py:93` 起 `inventory()` 增加 `source_fingerprint` 与 `source_file_count`。
  - `scripts/windows_probe.py:108` 起 `_deploy_runtime()` 复制完 `src/probe` 当场比对两边指纹，
    不一致直接 `RuntimeError` 拒绝部署。
  - `scripts/verify_installed_windows_probe.py` 对 `probe_inventory` 断言指纹与文件数等于仓库。
- 实测：把 `fingerprint.py` 与改后的 `collector.py` 部署到 `runtime-ee3ba8ec1956`、删 `__pycache__`、
  重启 `RagAIOpsProbe` 后，仓库与部署目录指纹同为
  `d279b9ce1c7e065c48441afca976edfb64f1c91c5c5a7d91a566cb863b4bc9ff`（12 个文件）；
  MCP 侧 `probe_inventory` 返回同一指纹，`probe_version` 仍是 `1.0.1`（说明常量确实没变，是指纹在起作用）。
- 新增 `tests/test_probe_fingerprint.py` 7 条：同内容异目录同指纹、改一字节即变、缺文件即变、
  `__pycache__` 不计入、忠实复制后相等、模块自报与目录计算一致、删 `docker_readonly.py` /
  `spring_readonly.py` 即变（正是 11-13 那次部署落后的形状）。

### 6. 校验闸门串行暴露，就该提供一次性预检 —— **部分落地，漏洞已补**

- 有的部分：确实有两个免费预检，`model_calls: 0`：
  - `--scenario-preflight`（8 轮场景重置 + 真实探针窗口）
  - `--evaluation-preflight`（32 个 case）
- **漏洞（本轮实测）**：预检完全不校验付费闸门。我把两个参数都指向不存在的文件：
  ```powershell
  ... --scenario-preflight --previous-cost runtime/does-not-exist-xyz.json `
      --smoke-review runtime/also-missing.json
  ```
  结果仍然是 `ok: true`、`model_calls: 0`、`errors: []`。
  原因在 `scripts/verify_windows_local_faults.py:1266`：`if scenario_preflight:` 分支直接
  `return report`，走不到 `:1801` 的 `smoke_passed` 校验和 `read_cost_ledger` 的账本校验。
- 后果：预检说「全绿」，真正付费跑的时候才在账本、授权、smoke review 上逐道失败——
  **这正是这条经验要消灭的「把人变成试错机器」，而预检本身没消灭它。**
- 判定：预检存在，但没覆盖最容易出错的那几道门。
- **已修（`5c647dd`）**：`preflight_four_group_scenarios` 增加 `previous_cost` /
  `budget_limit_cny` / `run_budget_cny` / `resume_timeout_authorization` / `selected_order`
  五个参数。给了 `--previous-cost` 就按付费口径 `read_cost_ledger(for_resume=True, ...)` 读它
  （含授权与「剩余额度 ≥ 槽位数 × 每场上限」），给了 `--smoke-review` 就在 argparse 阶段校验
  文件存在且 `smoke_passed is True`。实测：
  - 坏账本 `runtime/does-not-exist-xyz.json` → `ok: false` + `FileNotFoundError` 堆栈（exit 1）
  - 正常输入 → `ok: true`、`rounds: 8`、`evidence_count: 32`、`model_calls: 0`
  - 新增三条用例：缺失 smoke review 在 argparse 阶段被拒、缺失账本在 preflight 内被拒、
    额度不足抛 `insufficient cumulative allowance`

### 7. 同一个判定写两处必然漂移 —— **已修（当天收敛）**

矛盾判定的三份实现：

| 位置 | 代码 |
|---|---|
| `src/agent/aiops/strategies/investigation.py:2236` | `if fresh and observations and (type(observations[0][1]) is not type(expected) or observations[0][1] != expected):` |
| `scripts/mechanism_behavior.py:368` | `contradiction = bool(fresh and observations and (type(observations[0][1]) is not type(expected) or observations[0][1] != expected))` |
| `scripts/mechanism_behavior.py:470` | `def _contradicted(candidate, records):` —— **已经抽出来了，但 `:368` 没用它** |

- 同一个表达式抄了三遍，其中一个还抄在自己文件里现成的函数旁边。
- 这已经不是假设：**上一轮我就因为同类问题（保护资格少了 `condition_binding == 'bound'`）误报过一次机制失败**，
  修法是给审计侧补上那一行——也就是把第三份又改了一遍，而不是让两份共用一份。
- 判定：经验写对了，改法是错的（打补丁而非收敛）。
- **已修（`5c647dd`）**：在 `src/agent/aiops/strategies/investigation.py` 收敛出三个函数——
  `observations_support(observations, expected)`、`candidate_contradicted(candidate, records)`、
  `fresh_contradiction(candidate, records)`（返回「本步是否有新反证」+ 观测列表）。
  引擎里原先手写比对的五处（候选关系两处、改向判定、保存检查延续、恢复路径、保存候选回退）
  全部改为调用它们；`scripts/mechanism_behavior.py` 里 protected 谓词的 `contradicted`、
  矛盾机会的 `contradiction` 也改为调用引擎函数，并删掉了该文件自带的 `_contradicted`。
  验收用的是「换掉引擎函数，审计结论必须跟着变」：
  - `test_protection_opportunity_is_judged_by_the_engine_function`：把
    `candidate_contradicted` 打桩成恒真，保护机会从 1 变成 0
  - `test_contradiction_opportunity_is_judged_by_the_engine_function`：把
    `fresh_contradiction` 打桩成恒假，矛盾机会从 1 变成 0
  这两条用例的作用不是「测一次」，而是**再有人手抄一份，它会红**。

### 8. 「展示给用户」和「喂给模型」是两条路 —— **已修（`6543de9`）**

`src/services/rag_service.py` 多跳分支改动前：
```python
accumulated_context += self._format_context(new_results)   # :343 每个子查询结果都进上下文
...
all_results = _filter_relevant(all_results, "multi_hop")   # :352 只过滤最终来源
final_context = accumulated_context + "\n\n最终检索结果:\n" + self._format_context(all_results)  # :354
```
- 被门槛挡掉的低分片段**仍然留在 `accumulated_context` 里**，而 `final_context` 用的就是它。
- 我当时在代码注释和文档里都如实写了这一点，但那只是「说清楚了」，不是「改好了」。
- **已修**：改为逐跳先存 `step_results`，等重排与 `_filter_relevant` 判定之后再按 `kept_ids`
  拼 `accumulated_context` —— 达标的片段保留在各自 `--- Step N Context ---` 里供串联推理，
  被挡掉的片段根本不进提示词。
- 新增 `test_multi_hop_keeps_only_gated_fragments_in_every_step_context`（两跳各带一条弱片段，
  断言整段上下文都不含），并把既有用例的断言从「最终段不含」收紧为「整段上下文不含」。

### 9. 多进程共享可写资源必须分片 —— **已修（`a6096e0`）**

`src/utils/logger.py:67-72` 一个字没改：
```python
logger.add(
    "logs/processing.log",
    rotation="10 MB",
    retention="1 week",
    level="INFO"
)
```
- 现状：`logs/processing.log` 停在 **9999963 B**（早已超过 10 MB），轮转一直失败。
- 每跑一次付费验收就刷一屏 `PermissionError: [WinError 32] 另一个程序正在使用此文件`。
- 判定：我自己在文档里把它列为「真实缺陷，修法方向是按进程分文件」，然后没修。
- **已修（`a6096e0`）**：`src/utils/logger.py` 的文件 sink 改为按进程分片
  `logs/processing-{pid}.log`，格式、`rotation="10 MB"`、`retention="1 week"` 全部不变；
  显式设 `RAG_LOG_SHARED_FILE=1` 时回到旧的共享文件行为。
  - 实测：`_log_file_name()` 返回 `logs/processing-28932.log`，日志正常落盘，
    不再出现 `PermissionError: [WinError 32] … processing.log -> processing.2026-11-30_…log`。
  - 没有改的原因不是不知道，而是这条一直在「下一轮修」的位置上——这次把它挪上来了。

### 10. 链路末端要能表达「知道到哪一步」 —— **真落地**

- `kind ∈ {unlocated, localized_fault, confirmed_cause}`（`src/agent/aiops/planner.py:436`、`reporting.py:162/247/328/418`）
- 现场证据：12-02 那场同题重跑，结论是 `localized_fault`（「端口 8370 出现异常，原因还未确认」），
  而不是笼统的「已诊断」或「诊断失败」。
- 判定：这是唯一一条**正面**经验，也确实在代码里。

---

## 二、核对中新发现的一条

**降级之后永不恢复。**

`src/database/vector_db.py` 里 `_available` 只在 `__init__` 里被赋值（AST 核对：全文件只有 `__init__` 一处赋值点，两个分支 `False` / `True`）。
全类没有任何 `reconnect` / `recover` / `retry` / `refresh` 方法（AST 搜索返回空）。

也就是说：进程启动那一刻 Milvus 不可用 → `_available = False` → **这个进程活多久，检索就走多久的本地库**，
哪怕 Milvus 三十秒后就恢复了。只有重启后端才能切回去。

现场对应：12-01 那次 Milvus 卡在 `loading`，健康检查如实报了 `degraded`，
但即使把 Milvus 修好，后端不重启也不会用它。

**已修（`a6096e0`）**：`_available` 不再只在 `__init__` 赋值。`_ensure_available()` 会在
每次读写入口按间隔尝试重连，成功后切回 Milvus 并把降级期写入补齐（见第 3 条「已修」段）。
`_next_attempt` 用 `None` 表示「不重连」，与「到点可重连」区分开——早前用 `0.0` 表示
关闭时，`time.monotonic() < 0.0` 恒假，等于「每调用一次就重连一次」，这是写测试时才发现的。

---

## 三、为什么会出现「说了没做」

三条原因，按我自己的判断排序：

1. **把「写进文档」当成了「做完了」。** 文档里的教训读起来像结论，写完之后心理上就结案了。
2. **改一处就以为改了同类。** Milvus 那条是典型：修好 Milvus 之后没有回头问「另外 7 个检查是不是同一个毛病」。
3. **修法选了「再抄一遍」而不是「收敛到一处」。** 保护资格那次，我给审计侧补了一行而不是让两侧共用一个函数，
   于是同类问题在下一次（矛盾判定）必然重演——事实上已经重演了。

## 四、可验证的判据（下次怎么防止）

- 一条经验要算「落地」，必须能指出**代码位置 + 一条会红的测试**；指不出来就标「未落地」，不写进结论。
- 修「同一判定写两处」时，验收标准是**两处都调用同一个函数**，而不是两处文本一致。
- 修「某类检查测错了维度」时，验收标准是**同类检查全部改完**，列一张表逐项打勾。
- 预检的验收标准是**它必须能对最贵的失败模式说不**；对不存在的输入返回 ok，就等于没有预检。
