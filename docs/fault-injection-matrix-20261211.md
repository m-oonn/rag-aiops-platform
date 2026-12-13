# 故障注入矩阵（2026-12-11）

> 目的：把"采集器 → 字段 → 规则命中"的真实链路固化为可复跑用例，产出可核对的逐例结果，而不是一次性手工记录。
> 环境：本机 Docker Desktop 内的**一次性 k3s v1.30.4 单节点**（非生产、非多节点）。
> 脚本：`scripts/fault_injection/run_k8s_matrix.py`

## 1. 复跑方式

```powershell
# 常规故障矩阵（自动拉起/清理 k3s，导入本地镜像）
python scripts/fault_injection/run_k8s_matrix.py

# 节点压力（单独用收紧的 kubelet 驱逐阈值启动）
python scripts/fault_injection/run_k8s_matrix.py --pressure

# 保留集群排查
python scripts/fault_injection/run_k8s_matrix.py --keep-cluster
```

结果 JSON 写入 `runtime/fault_injection/k8s-<时间戳>.json`；脚本只在 Docker 内创建/删除自己的容器与命名空间。

## 2. 常规矩阵结果（11/11 通过，耗时约 65 秒）

命中判定：`fault_localization` 同一套采集快照 + 249 条规则求值；下表的"实际"来自脚本输出，不是人工判断。

| ID | 注入方式 | 期望 | 实际 | 结果 |
| --- | --- | --- | --- | --- |
| K01 | 拉取不存在的镜像仓库 | 镜像拉取失败 | 命中（`Failed to pull image ... no such host`） | PASS |
| K03 | 请求 64 核 / 512Gi | 调度失败 | 命中（`Insufficient cpu/memory`） | PASS |
| K04 | Python 分配 200MB，limit 32Mi | OOMKilled | 命中（容器终止原因 OOMKilled） | PASS |
| K06 | 容器 `exit 1` | CrashLoopBackOff | 命中（等待原因 CrashLoopBackOff） | PASS |
| K07 | liveness 探针固定失败 | 探针失败 | 命中（`Liveness probe failed` 事件） | PASS |
| K10 | hostPath `Directory` 指向不存在目录 | 挂载失败 | 命中（`MountVolume.SetUp failed ... hostPath type check failed`） | PASS |
| K11 | 引用不存在的 ConfigMap | 配置对象缺失 | 命中（`configmap ... not found`） | PASS |
| K12 | Service 选择器匹配不到任何 Pod | 空 Endpoints + 选择器不匹配 | 命中（`k.endpoints.count=0`、`selector_mismatch=true`） | PASS |
| K13 | Ingress 路径 `/api` + 探测 URL 走 `/other` | 路由未命中 | 命中（`route_matched=false`） | PASS |
| K20 | 期望镜像摘要人为设为全 0 | 摘要不一致 | 命中（`digest_mismatch=true`） | PASS |
| K22 | 注入未就绪的 `istio-proxy` 容器 | Sidecar 异常 | 命中（`sidecar_ready=false`） | PASS |

附带观测：该环境 CoreDNS 镜像无法从公网拉取，`k.coredns.ready=false` 导致 K16 也命中——属真实观测，但不作为本矩阵的注入用例。

## 3. 节点压力结果（K09 通过，耗时约 15 秒）

| 用例 | 注入方式 | 期望 | 实际 | 结果 |
| --- | --- | --- | --- | --- |
| K09 | kubelet `eviction-hard=memory.available<97%,nodefs.available<97%` | 节点压力 | `k.node.memory_pressure=true`、`k.node.disk_pressure=true`、`k.node.ready=true` | PASS |

## 4. 中间件字段核对（非故障注入）

这些是"真实读取字段"的核对，不是注入故障；用于证明字段不是空壳。

| 组件 | 环境 | 读到的字段 |
| --- | --- | --- |
| MySQL 8.0 | 本地容器 | `x.db.mdl_wait=0`、`x.db.fs_used_ratio=0.03`、连接比 0.0066 |
| Redis 7 | 本地容器 | 连接比、淘汰增量、命中率（单节点无集群，未产 `migrating`） |
| RabbitMQ 3 | 项目自带实例 | `broker_up=true`、内存比 0.02、磁盘余量与 `disk_alarm=false` |
| Elasticsearch | 本机实例 | `x.search.master_count=1`、未分配分片 3（单节点 yellow） |

**OB03 日志采集中断（本机 ES 实测）**：创建临时索引并写入 3 条 7 分钟前的日志，当前 5 分钟窗口无新日志 → `x.log.ingest_rate=0`、`ingest_prev_count=3`，OB03 命中；前后窗口都为 0 时保持 unknown，避免把空闲误报为中断。临时索引已删除。

**OB05 告警风暴（本机 Prometheus + 一次性 Alertmanager 实测）**：本机 Prometheus `/api/v1/alerts` 返回 0 条，采集到 `x.alert.count_5m=0`、未误报；Alertmanager v0.27 容器实机核对写入 60 条窗口内 + 3 条 30 分钟前旧告警，采集到 `count_5m=60`、`active_count=63`，旧告警不计入，OB05 命中。

## 4.1 Alertmanager 实机核对步骤

已在本次执行（脚本 `scripts/fault_injection/run_alertmanager_check.py`，结果 PASS）。

1. 起一个一次性 Alertmanager（本机 19093 端口）：

```powershell
# 镜像可从国内镜像源拉取
docker pull docker.m.daocloud.io/prom/alertmanager:v0.27.0
# 最小配置（route + 一个空 receiver），保存为 alertmanager.yml 后挂载到 /etc/alertmanager
docker run -d --name aiops-fi-am -p 19093:9093 `
  -v ${PWD}\alertmanager.yml:/etc/alertmanager/alertmanager.yml `
  docker.m.daocloud.io/prom/alertmanager:v0.27.0 `
  --config.file=/etc/alertmanager/alertmanager.yml
```

2. 配置采集端（`.env`）：

```dotenv
ALERT_EVIDENCE_ENABLED=true
ALERTMANAGER_URL=http://127.0.0.1:19093
# 有鉴权时再填 ALERTMANAGER_TOKEN
ALERT_WINDOW_MINUTES=5
```

3. 造告警（官方 v2 API，写入 60 条不同 `alertname`，另加 3 条 30 分钟前的旧告警）：

```powershell
python scripts/fault_injection/run_alertmanager_check.py
# 脚本会自动：起容器 → 写 60+3 条告警 → 调采集器 → 判定 → 删除容器
```

4. 验收标准：

- `x.alert.count_5m == 60`（窗口内新告警）；
- `x.alert.active_count == 63`（活动告警总数，含旧告警）；
- 规则引擎命中 `OB05`；
- 旧告警不计入 `count_5m`。

5. 生产环境核对：把 `ALERTMANAGER_URL` 指向现网 Alertmanager（只读 GET `/api/v2/alerts`），
   如开启鉴权则填 `ALERTMANAGER_TOKEN`；采集器不会发送通知、不会静默或修改告警。

## 4.2 存储与中间件剩余单点（2026-12-12 实测）

这三项补齐 S04、M19、M04 的采集字段；一次性容器与探针键在核验后均已清理。

| 用例 | 环境与做法 | 期望 | 实际 | 结果 |
| --- | --- | --- | --- | --- |
| S04 对象存储健康 | 本机 MinIO 兼容实例（9000），`OBJECT_STORAGE_HEALTH_ENABLED=true`、`OBJECT_STORAGE_HEALTH_URL=http://127.0.0.1:9000` | 200 → healthy、S04 不命中 | `/minio/health/cluster` 与 `/minio/health/live` 均 200，读到 `cluster_health=healthy`、`replica_ok=true`、`service_up=true`，S04 未命中 | PASS |
| M19 大 key | 本机 Redis 写入 11MB 值（`aiops_bigkey_probe:1`），`REDIS_BIGKEY_SAMPLE=50` | `value_bytes > 10485760`，M19 命中 | 读到 `x.cache.value_bytes=12582976`，M19 命中；键已删除（DBSIZE 回 0） | PASS |
| M04 undo 历史链 | 一次性 MySQL 8.0.46 容器；会话 A 开事务持旧 read view 并 `SLEEP`，会话 B 提交 1.2 万条独立 `UPDATE` | `long_txn_sec > 60` 且 `history_list_len > 10000`，M04 命中 | `long_txn_sec=296`、`history_list_len=12304`，M04 命中；空载时读到 `history_list_len=0/5` | PASS |
| M09 索引失效 | 一次性 MySQL 8.0.46；30 万行表建 `idx_v` 跑 200 次索引查询压基线，`DROP INDEX` 后同一条 digest 持续查询 | `plan_changed=true` 且 `same_digest_slowup_ratio > 3`，M09 命中 | `plan_changed=true`、`slowup_ratio=21.85`、`query_avg_ms=18.16`，慢语句读出 `SELECT id FROM t2 WHERE v = ?`，M09 命中 | PASS |
| S01 对象存储 5xx | 本地 503 服务（18999）登记 `PROBE_TARGET_KINDS={"127.0.0.1:18999":"object_store"}`，用真实 HTTP 探测 | 503 + 目标登记 → S01；403 → 不命中 | `target_kind=object_store`、`status=503`，S01 命中；同登记下探测 MinIO 根路径 403 未命中 | PASS |
| M16/M18 DB 压力基线 | 一次性 MySQL；启动 67 秒后持续打点（`SELECT 1`） | `x.db.qps_spike_ratio` 可读且随负载上升 | 读到 `qps_spike_ratio=30.86`；单独快照不产生命中（还需缓存侧条件） | PASS（字段） |
| S07 对象校验和 | 本机 MinIO 临时桶写入 1 个小对象后采集 | `checked=1` 且 `mismatch=0`，S07 不命中 | 读到 `x.checksum.mismatch=0`、`checked=1`；临时桶已删除 | PASS（健康路径） |
| M36 配置中心不可用 | 临时 etcd（12379）`/health`；先运行、再 `docker stop` | 运行中 `healthy=true`；停止后 `healthy=false` | 运行中 `healthy=true`；停止后 `healthy=false` 并带不可达说明，配合应用侧 `config fetch failed` 日志命中 M36 | PASS |
| M37 注册中心不可用 | 临时 Consul（dev 模式，18500）；注册带 TTL 检查的服务 → 把检查置 critical → 停容器 | 正常时 `instance_count=1`；检查失败 `instance_count=0`；停机 `healthy=false` | 三态依次读到 `healthy=true/instance_count=1`、`instance_count=0`、`healthy=false`，后两种命中 M37 | PASS |
| S05 存储配额耗尽 | 本机 MinIO 临时桶：写 600 字节后把配额降到 256 字节，再写 4KB | `quota_used_ratio ≥ 1` 且写入被服务端拒绝 | `quota_used_ratio=4.69`；4KB 写入被拒（`XMinioAdminBucketQuotaExceeded: Bucket quota exceeded`），带真实拒绝日志命中 S05 | PASS |

复跑要点：

1. S04 只需一个健康端点，采集器只 GET `/minio/health/cluster` 与 `/minio/health/live`，不列举桶、不读写对象。503（quorum 不足）无法在真实实例安全注入，该分支由单测覆盖。
2. M19 的抽样是"单次 `SCAN` + 逐键 `MEMORY USAGE` 取最大"，只反映抽样到的键；单键 QPS（热 key）未实现，规则该分支仍为 unknown。写探针键属于故障注入，务必用独立键名并在核验后删除。
3. M04 的历史链长度优先读 `INNODB_METRICS(trx_rseg_history_len, STATUS='enabled')`，回退 `SHOW ENGINE INNODB STATUS` 文本解析；`x.db.undo_bytes` 仍未采集，规则靠历史链分支成立。注入时需用大量**独立提交**的小事务（单条大事务提交后只有一个 undo 历史节点，不会把链拉长），并用旧 read view 挡住 purge。
4. M09 的 `plan_changed` 不是执行计划哈希（MySQL 不暴露），而是"该窗口内这条 digest 确实出现了无索引/无合适索引扫描"；`same_digest_slowup_ratio` 是"本窗口均值 / 同一 digest 历史均值"。注入时要先把历史均值压到低位（大量走索引的快速查询），再让同一 digest 走全表扫描，否则比值接近 1。
5. 存储块设备延迟（S02）的 `m.disk.io_await{/}` 本机 Prometheus 实测可读（1.92ms），但规则还需日志里出现 IO 超时关键字，未做注入，属"字段可得、触发未实测"。
6. S01 的目标类型来自 `PROBE_TARGET_KINDS` 登记，不从状态码反推；没登记时 `p.http.target_kind` 缺席，规则按 unknown 处理。真实对象存储的 5xx 需要故障注入，这里用本地 503 服务验证判定链路。
7. M16/M18 的 `x.db.qps_spike_ratio` 是"当前窗口 QPS ÷ 生命周期平均 QPS"；窗口内语句太少于 10 条或实例启动不足 60 秒时不出字段。缓存穿透/雪崩需要 Redis 命中率 < 0.5 或淘汰增量 > 1000 同时成立，本机没有做双组件组合注入。
8. S07 只校验单段上传对象（ETag 即 MD5），分片上传的 `xxx-3` 形式直接跳过；真实内容损坏无法安全注入，`mismatch>0` 由单测覆盖。
9. M36 用通用健康端点实现（etcd `/health`、Nacos readiness 均可），但规则还要求应用侧出现配置拉取失败日志，二者缺一不可；本轮用 etcd 验证链路，没有真实 Nacos/Apollo 实例。
10. M37 用真实 Consul 验证：注册服务后把 TTL 检查置 critical，`passing=true` 的实例数变 0 即命中；Nacos 分支只有单测覆盖，没有真实 Nacos 实例。没配 `REGISTRY_SERVICE` 时只判健康、不数实例（空集群不等于故障）。
11. S05 的配额读 MinIO 管理接口（标准库 SigV4，需管理员凭据），已用字节用 ListObjects 累加、对象数超过上限（默认 5000）时保持 unknown；配额为 0 表示不限额，不产出比例。写入拒绝来自服务端真实报错，不是构造文本。
12. 本轮实测顺带修了一处跨域误报：C04（云资源配额不足）原来只要日志出现 "quota exceeded" 就命中，会把对象存储的配额错误算成云配额问题；现在要求同时存在云 API 4xx/5xx 状态，已补回归用例。

## 4.3 搜索慢查询与监控自身存储（2026-12-12 实测）

| 用例 | 环境与做法 | 期望 | 实际 | 结果 |
| --- | --- | --- | --- | --- |
| M35 搜索慢查询 | 本机 ES 8.15；一边循环 `_search` 一边采集（1.5 秒窗口） | 字段可读、健康时不误报 | 读到 `x.search.query_avg_ms=0.05`，M35 未命中 | PASS |
| OB07 监控存储 | 本机 Prometheus 2.53 自监控（`job=prometheus`） | 读到 WAL 写失败与 TSDB 水位 | `x.monitor.write_error=0`；`prometheus_tsdb_retention_limit_bytes=0`（未配 size retention）→ 水位字段缺席 | 部分（水位需配置） |

复跑要点：

1. ES 不暴露查询分位，M35 用 `query_time_in_millis/query_total` 的两次采样增量算窗口平均耗时；窗口内没有新查询时保持 unknown（空闲不是"0ms"）。原 `x.search.query_p95_ms` 分支保留给外部 APM，命中由单测覆盖。
2. OB07 的水位要 Prometheus 开启按大小保留（`--storage.tsdb.retention.size=...`），否则 `retention_limit_bytes=0`，采集器不拿磁盘总量硬除；`write_error` 取 `increase(prometheus_tsdb_wal_writes_failed_total[5m])`，代表当前窗口在写失败。
3. 两项都只读 GET，不需要额外凭据。

## 5. 中间件故障矩阵（7/7 通过，耗时约 64 秒）

脚本：`scripts/fault_injection/run_middleware_matrix.py`（一次性 MySQL/Redis 容器，结束自动删除）。

| 用例 | 注入方式 | 期望 | 实际 | 结果 |
| --- | --- | --- | --- | --- |
| MySQL 只读 | `SET GLOBAL read_only=ON` | 只读事实 | `x.db.read_only=true`，M08 命中 | PASS |
| MySQL 行锁等待 | 会话 A 持锁 25s，会话 B 等待 | 锁等待 >5s | `lock_wait_sec=8.0`、`blocking_pid=19`，M03 命中 | PASS |
| MySQL 连接打满 | `max-connections=12` + 11 个长连接 | 连接比 ≥0.95 | 连接比 1.0，M07 命中 | PASS |
| MySQL 停机降级 | 停止容器后采集 | 不伪造字段 | 字段为空 + 明确失败说明 | PASS |
| Redis 内存打满 | `maxmemory=2mb` + 写入约 6MB | 内存逼近上限 | `memory_used_ratio=1.0005`、`evicted_keys=5520` | PASS |
| Redis 连接打满 | `maxclients=20` + 18 个 monitor 连接 | 连接比 ≥0.95 | `conn_used_ratio=0.95`，M23 命中 | PASS |
| Redis 停机降级 | 停止容器后采集 | 不伪造字段 | 字段为空 + 明确失败说明 | PASS |

说明：Redis 内存用例验证"字段真实可读"，未把 `evicted_keys` 增长直接当作 M20 命中（M20 还要求同一窗口命中率下降 ≥0.1，单次采样无法稳定造出该组合）。MySQL 行锁/连接与 Redis 连接用例都来自真实服务端状态，不是构造快照。

## 6. 边界与不可宣称项

- 单节点、一次性集群；**不能外推到生产或多节点集群**。
- K09 的节点压力由收紧 kubelet 阈值触发，属"真实 condition + 人为阈值"，不是自然故障。
- K13 的探测 URL 与 K20 的期望摘要由脚本合成/设错，用于验证判定链路；真实环境需用实际入口与登记摘要。
- 本矩阵只回答"注入该现象后规则是否命中、字段是否可读"，**不回答诊断准确率、召回率或 F1**。
- M09 的 `plan_changed` 用"无索引扫描"替代执行计划哈希，无法识别"换了索引但都走索引"的计划变化。
- S05 的已用字节靠列举对象累加，桶内对象数超过上限时保持 unknown；配额 QPS/请求数类配额（rate/requests）未覆盖。
- 未覆盖：云 API（缺只读 AK）、真实多节点编排、网络分区、etcd/CNI/网格类故障、对象存储 503 降级态、对象存储内容损坏（S07 mismatch 分支）、Redis 单键 QPS（热 key）、搜索 P95 分位（需外部 APM）、监控存储水位（需 Prometheus size retention）、块设备 IO 超时日志（S02 触发）、缓存穿透/雪崩的双组件组合（M16/M18）、真实 Nacos/Apollo 配置中心、Nacos 注册中心分支。
