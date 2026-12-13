# 故障类型能力评估（论文 / 答辩口径）

> 评估对象：[fault-taxonomy-20261211.md](./fault-taxonomy-20261211.md)（249 条故障类型）与 [fault-taxonomy-fields-20261211.md](./fault-taxonomy-fields-20261211.md)（逐条字段与判定表达式）。
> 评估日期：2026-12-11
> 评估问题：**在现有证据源下，这套诊断体系能对多少故障类型形成判定？不能的部分卡在哪一层？**
> 评估不回答：实现进度、检出率、准确率。全篇只做"能力边界"陈述。

---

## 1. 评估口径

### 1.1 三档划分

判据取规格中每条故障的「字段可得性」列，按**字段缺口的大小**分档，而不是按实现状态分档（2026-12-11 已按当前采集实现回填）：

| 档位 | 定义 | 判据 | 条目数 | 占比 |
| --- | --- | --- | --- | --- |
| 一档 | 现有字段可支撑 | 表达式所需字段全部可由当前采集实现产出（Prometheus / ES 日志 / 站点探测 / 主机 Probe / 变更平台 / K8s 只读 / 中间件内部接口 / 对象存储健康端点 / 监控自监控），括号内注明数据源前提 | 84 | 33.7% |
| 二档 | 需补单点字段 | 字段部分可得（如日志有、关键指标缺，或需外部扫描器），补少量字段即可跑通 | 35 | 14.1% |
| 三档-A | 需新增整块采集面 | 所需字段所属采集面当前完全不存在（云 API、对象存储、业务断言、安全设备等） | 120 | 48.2% |
| 三档-B | 需带外采集 | 所需字段只能由 BMC / SMART / RAID / ECC / SNMP / 动环提供 | 10 | 4.0% |
| 合计 | — | — | 249 | 100% |

> 三档合计 130 条（52.2%）。回填前为 24/37/178/10；本次把 K8s（22 条）、中间件（19 条）、挂载状态（S03）、日志摄取（OB03）与告警计数（OB05）等已实现的字段计入一档，2026-12-12 又补入对象存储健康（S04）与 5xx（S01）、对象校验和（S07）、存储配额（S05）、Redis 大 key 值体积（M19）、MySQL undo 历史链（M04）、语句级 digest（M02/M09）、DB 压力基线（M16/M18）、配置中心健康（M36）、注册中心（M37）、搜索窗口平均耗时（M35）、监控自身存储（OB07），并按规则实际字段回填了块存储 IO 延迟（S02）。标注"现"表示**代码已有采集实现**，其真实验证程度见第 2 节的分项说明，不代表每条都在真实故障中验证过。

### 1.2 证据等级分布

规格为每条故障标注了判定所需的证据等级：`D` 直接事实、`I` 间接线索、`M` 带外或人工。

| 等级 | 总数 | 一档 | 二档 | 三档-A | 三档-B |
| --- | --- | --- | --- | --- | --- |
| D（直接事实） | 178 | 68 | 16 | 86 | 8 |
| I（间接线索） | 60 | 16 | 18 | 24 | 2 |
| M（带外/人工） | 11 | 0 | 1 | 10 | 0 |

关键读数：**178 条 D 级条目中，68 条（38.2%）的字段当前可得**；94 条（52.8%）仍落在新增采集面或带外。

### 1.3 三条前提（防止误读）

1. **字段可得 ≠ 表达式已实现**：本评估只判断字段是否在采集范围内，不判断代码里是否已写该判定。现有实现覆盖 9 个既有原因码 + 31 个规则原因码（对应 21 个故障类型）。
2. **表达式命中 ≠ 可确认**：单条表达式命中只是候选，仍需按规格第 18 节做冲突消解、层级归因与 180s 证据时效校验。
3. **阈值未标定**：规格第 0.5 节的 `TH.*` 是工程默认值，未在真实故障上校准，一档条目的"可支撑"指字段与结构可支撑，不含阈值准确性。
4. **可得性 ≠ 逐条验证**：K8s 与中间件做过真实实例核对（见第 2 节），其余一档条目中的字段多为单测或历史验证；不得把"标注为现"表述为"已在真实故障中验证"。

---

## 2. 总体结果

- 249 条行业故障类型，**能由现有采集实现支撑判定表达式的是 84 条（33.7%）**。
- 再补 35 条单点字段后可到 **119 条（47.8%）**。
- 余下 **130 条（52.2%）需要新建采集面**，其中 120 条缺整块、10 条只能带外。
- 判定所需证据为直接事实（D 级）的 178 条里，**94 条（52.8%）的事实当前拿不到**——采集面仍是主要约束。

一档 84 条的分布：容器 / 编排 21 条、中间件 29 条、主机 / OS 7 条、应用 6 条、网络 5 条、变更 4 条、接口 3 条、存储 6 条、可观测性自身 3 条。相比回填前（24 条，集中在主机/应用/接口），增量主要来自 K8s 只读采集、中间件内部接口、挂载状态、对象存储健康与配额/校验和、数据库/搜索/监控自监控；云、安全、数据正确性、业务四层仍为一档 0 条。

**规则包落地进度（2026-12-11）**：249 条故障已全部有可执行判定规则（16 个分区，D 级 178 / I 级 60 / M 级 11），证据等级与字段规格逐条一致（由 `tests/test_fault_rules_coverage.py` 自动校验，ID 与台账、等级与规格双对齐）。已实测的采集面：Prometheus 白名单指标（14 个字段，含 TCP TIME_WAIT/监听溢出/重传率/时钟偏移）、抓取目标状态、Docker 容器状态与异常容器日志、Elasticsearch 日志与集群分片状态、站点/接口 HTTP 探测、TLS 证书校验与到期天数、JVM 线程转储（死锁实测命中 A05）、变更事件字段（含阶段 1 透传的灰度 `canary.plan_ratio/actual_ratio/stage`、发布批次/步骤 `release_batch_id/release_step`、依赖 `depends_on`、策略 `rollout_strategy`，分别映射为 `c.change.canary`、`x.canary.plan_ratio/actual_ratio/ratio_match`、`c.change.batch_id/release_step`、`c.deploy.depends_on`、`c.change.strategy`；比例统一归一化到 0–1）、Redis INFO、RabbitMQ 管理 API、MySQL 只读状态查询；采集快照落盘为 `runtime_collector` 证据供规则引用。灰度判定（阶段 2）增加放量沉淀窗口与容差，两项均在 `thresholds.yaml`（`canary_settle_minutes`、`canary_ratio_tolerance`）：未到沉淀窗口只给 `x.canary.settled=false` 与 `ratio_delta`，不出 `ratio_match`，避免"刚发布就判放量错误"；发布顺序（阶段 3）按 `release_batch_id` 汇总同批次变更，依赖优先取变更记录 `depends_on`、缺失时回退目标目录 `DIAGNOSTIC_TARGET_CATALOG`，比较优先用 `release_step`、缺失退到时间戳，派生 `c.deploy.order_checked/order_violated/order_detail`；两者都缺时字段保持 unknown。变更平台未提供批次/比例字段时对应规则仍按 unknown 处理，不臆造。Kubernetes 只读采集（`kubectl get pods/events/nodes/endpoints/services/pvc/ingress/hpa`、`kubectl logs` 与 `get --raw /readyz`）已接代码：覆盖 K01–K22 共 22 条（K23 仍缺"期望网格配置"），包括镜像拉取失败、调度失败、OOMKilled、Evicted、CrashLoopBackOff、探针失败、节点 NotReady/压力、挂载失败、配置对象缺失、空 Endpoints + 选择器不匹配、Ingress 路由/后端、HPA、CoreDNS、控制面、配额拒绝、网络就绪、Sidecar、运行时、镜像摘要与可选 etcd 指标。**真实集群验证（2026-12-11）**：本机 Docker 内 k3s v1.30.4 单节点，注入镜像拉取失败、调度失败（Insufficient cpu/memory）、OOMKilled（32Mi limit）、CrashLoopBackOff、Liveness 探针失败、ConfigMap 缺失、空 Endpoints + 选择器不匹配七类场景；以 `fault_localization` 端到端断言：K01/K03/K04/K06/K07/K11/K12 全部命中且带 `ev-` 证据编号，K04 升级为 `confirmed_cause`（`container_oom_killed`）；K16 因该环境 CoreDNS 镜像无法拉取而命中（真实观测，但属于环境噪声）。实测暴露并修复两处聚合问题：事件消息按类别各自保留最新，避免调度/探针消息被镜像拉取噪声挤出截断窗口；Pod 等待原因改为固定优先级（CrashLoopBackOff > CreateContainerConfigError > ImagePullBackOff），避免聚合值只反映第一个 Pod。**补充验证（同日）**：节点压力在可丢弃的 k3s 上收紧 kubelet 驱逐阈值（`eviction-hard=memory.available<97%,nodefs.available<97%`）触发真实 MemoryPressure/DiskPressure，K09 命中；PVC/挂载场景用 hostPath `type: Directory` 指向不存在目录触发真实 FailedMount（`MountVolume.SetUp failed ... hostPath type check failed`），K10 命中，并从 API 读到 `k.pvc.status=Pending` 与逐 PVC 明细。PVC 的 `Lost` 状态未人为制造（需要破坏已绑定 PV，风险高），该分支仅有单测覆盖。**K13/K14 字段补充（同日）**：Ingress 采集已补 host/路径/逐路径后端服务，后端健康检查用真实 Service 与 Endpoints 是否存在就绪地址；`k.ingress.route_matched` 与命中路径的 `k.ingress.backend_ok` 在快照层按"请求 URL × 规则"派生，请求主机不在任何 Ingress 规则内时保持 unknown，避免误报。HPA 采集已补 current/desired/min/max 副本数、`not_scaling`、失败原因（如 `FailedGetResourceMetric`），`status_ok` 同时看 ScalingActive 与 AbleToScale。在本机 k3s 上真实创建 Ingress（健康后端 + 缺失后端各一）与 HPA 验证：真实 API 读到规则与 `backend_broken`，4 组探测 URL 分别得到 route=True/False/None 与 backend_ok=True/False/None，K13 只在"路径未命中"或"命中路径后端异常"时命中；HPA 真实读到 `status_ok=false`、`failed_reason=FailedGetResourceMetric`、min/max 1/5（K14 还依赖 Prometheus 的 `m.cpu.util`，本机未装指标服务，规则命中由单测覆盖）。**K15/K19/K20/K22 字段补充（同日）**：Pod 网络就绪取 kubelet `PodReadyToStartContainers` 条件（无该条件时保持 unknown）；Sidecar 就绪按容器名（istio-proxy/envoy/linkerd-proxy 等）判定；CNI 与注入器日志在 `K8S_COMPONENT_LOGS_ENABLED` 打开后只读 `kubectl logs`；运行时状态取 Node 的 `containerRuntimeVersion`，仅在 NotReady 且消息指向运行时错误时判 `k.runtime.healthy=false`；镜像摘要比对按 `K8S_EXPECTED_IMAGE_DIGESTS` 配置进行（兼容裸 sha256 与 repo@sha256 两种 imageID 形态）。真实 k3s 实测：`k.pod.network_ready=true`、注入未就绪 `istio-proxy` 后 `k.pod.sidecar_ready=false` 且 K22 命中、运行时读为 `containerd://1.7.20-k3s1` 且未误判异常、期望摘要一致时 `digest_mismatch=false`、篡改期望摘要后为 true 且 K20 命中；k3s 内置 flannel 无 CNI Pod，故 `k.cni.log` 未取到（该字段需独立 CNI 部署）。K17 已实现可选 etcd 指标采集（两次抓取算 leader 变化、fsync 取 p99），本机无 etcd，规则命中由单测覆盖。边界：K23 仍缺"期望网格配置"来源，保持 unknown；`x.image_scan.critical` 仍需外部镜像扫描器；单节点。**中间件深度字段（2026-12-11）**：MySQL 增补元数据锁等待 `x.db.mdl_wait`、阻塞会话 `x.db.blocking_pid`、数据目录磁盘使用率 `x.db.fs_used_ratio`、复制中断 `x.db.repl_broken`（M10/M06/M08）；Redis 增补集群槽位迁移 `x.cache.migrating` 与 `x.cache.cluster_state`（M22）；RabbitMQ 增补死信积压 `x.mq.dlq_depth`（M25，新增"死信有积压"直接事实分支，等级不变）、生产/消费缺口 `x.mq.produce_minus_consume`/`x.mq.consume_minus_produce`（M27/M26）、Broker 健康 `x.mq.broker_up`（M29）、节点内存比与磁盘告警（供 M31 参考）；ES 增补主节点数 `x.search.master_count`（M34）。真实实例核对：MySQL 读出 `mdl_wait=0`、`fs_used_ratio=0.03`；Redis 读出连接比与淘汰增量；RabbitMQ 管理 API 读出 `broker_up=true`、内存比 0.02、磁盘余量；本机 ES 读出 `master_count=1`、未分配分片 3。中间件分区现有可读字段覆盖 29/39 条（按回填口径），仍缺：行数骤减（审计日志）、热键（单键 QPS）、消息乱序与 rebalance、网关、分布式锁。**云 API 只读采集（2026-12-11）**：已实现阿里云 RPC 签名（标准库 HMAC-SHA1，不引入 SDK）与四类只读接口——`DescribeDisks`（云盘状态）、`ListProductQuotas`（配额余量）、`LookupEvents`（6 小时内 RAM 策略变更）、`DescribeKey`（KMS 只读探测），并把调用限流/无权限汇总为 `x.cloud_api.status/err/forbidden_count`。字段覆盖 C03 云侧、C04、C07、C08、C09；C08 规则改为"策略变更 + 至少 2 个接口 403"，避免单一接口权限不足误报。C01 仅专有宿主机有状态、C02 无公开迁移状态、C05/C10 无官方区域/AZ 状态接口，继续保持 unknown。**尚未取得只读 AK 做真实云上核对，因此字段规格的云分区不提前计入一档**；无凭据/无权限时字段缺席，规则判 unknown。**Probe 挂载状态（2026-12-11）**：用 inventory 的期望挂载点与 resources 的实际磁盘挂载点比对，派生 `h.mount.state`（单一期望挂载点才写聚合字段，多挂载点只给逐点字段），S03 因此可判；期望挂载点来自 Probe 配置，未配置时保持 unknown。**日志采集中断（OB03，2026-12-11）**：按配置索引统计前后两个 5 分钟窗口，只有上一窗口有日志、当前为 0 时才产出 `x.log.ingest_rate=0`，空闲集群保持 unknown；本地 ES 实测（上一窗口 3 条、当前 0 条）命中 OB03。**告警风暴（OB05，2026-12-11）**：优先读 Alertmanager v2 活动告警，未配置时回退 Prometheus `/api/v1/alerts`；只统计窗口内新出现的告警（`startsAt`/`activeAt`），长期挂着的告警不计入。本机 Prometheus 实测返回 0 条、未误报；另用一次性 Alertmanager v0.27 容器实机核对：写入 60 条窗口内告警 + 3 条 30 分钟前旧告警，采集到 `count_5m=60`、`active_count=63`，旧告警未计入，OB05 命中。端到端实测：注入 OOM 容器后跑一次真实诊断，用户可见报告末节出现「K04 OOMKilled（D 级，主定位）」，并引用真实证据编号。尚未接入采集面的条目（硬件带外、云 API、业务断言等）按规格返回 `unknown`，不当作"不存在"。阈值集中定义在 `fault_rules/thresholds.yaml`，规则用 `${TH.*}` 占位；当前数值为工程初值加注入实测参考点（行锁 7s、队列积压 5200、连接比 0.95 等），**不是**基于标注故障集的统计标定。规则命中只在校验到**可核对证据编号**时才把 `unlocated` 升级为 `localized_fault`；直采字段若未落盘则不足以升级，也不新增 `confirmed_cause`。全量 249 条规则在真实快照（192 个字段）上求值加采集约 0.6 秒。

**存储与中间件剩余单点（2026-12-12）**：对象存储健康端点（`OBJECT_STORAGE_HEALTH_ENABLED`）只读 `/minio/health/cluster` 与 `/minio/health/live`，200 → `x.storage.cluster_health=healthy`、503 → `degraded` 且 `replica_ok=false`（S04 命中条件），端点不可达时不产出字段、只留说明；本机 MinIO 兼容实例实测两个端点均 200，S04 未命中。真实集群的 503 故障态无法安全注入，该分支仅单测覆盖。Redis 大 key 用单次容器内 `SCAN` 抽样 + 逐键 `MEMORY USAGE` 取最大体积 `x.cache.value_bytes`，本机 Redis 写入 11MB 值后实测读到 12582976 字节并命中 M19（`> 10485760`），验证后已删除探针键；单键 QPS（热 key）仍未覆盖。MySQL undo 历史链长度 `x.db.history_list_len` 优先读 `INNODB_METRICS(trx_rseg_history_len, STATUS='enabled')`（计数器被关闭时不会误读成 0），回退 `SHOW ENGINE INNODB STATUS` 文本——`mysql -e` 把整段状态压成一行、换行是字面 `\n`，需先还原再逐行解析；临时 MySQL 8.0.46 实例实测读到 0 与 5，并在"长事务持有旧 read view + 1.2 万条独立提交的 UPDATE"下读到 `long_txn_sec=296`、`history_list_len=12304`，M04 命中。`x.db.undo_bytes` 仍未采集，M04 靠历史链分支成立。上述采集全部只读，不写业务数据。

**搜索与监控自身单点（2026-12-12）**：搜索慢查询（M35）用 `_nodes/stats/indices/search` 的累计 `query_time_in_millis/query_total`，取两次采样（间隔 1 秒）的增量算窗口平均耗时 `x.search.query_avg_ms`；窗口内没有新查询时保持 unknown，不用累计均值顶上，也不把"这段没人查"写成 0。ES 本身不暴露查询分位，原来的 `x.search.query_p95_ms` 保留为外部分位分支，规则改为两个分支任一成立。本机 ES 实测：边跑查询边采集，读到 `query_avg_ms=0.05`，未误报 M35；慢查询命中由单测覆盖。监控自身存储（OB07）读 Prometheus 自监控指标：`prometheus_tsdb_storage_blocks_bytes / prometheus_tsdb_retention_limit_bytes` 得 `x.monitor.storage_used_ratio`，`increase(prometheus_tsdb_wal_writes_failed_total[5m])` 得 `x.monitor.write_error`（取 5 分钟增量，代表"现在在写失败"，不是历史上曾经失败）。本机 Prometheus 实测 `write_error=0`；未配置 size retention 时 `retention_limit_bytes=0`，水位保持 unknown 而不是拿磁盘总量硬除，该分支只能由单测验证。

**对象校验和与配置中心健康（2026-12-12）**：数据损坏（S07）抽样下载桶内小对象（默认 3 个、单个 ≤ 8MB），比对内容 MD5 与对象 ETag——单段上传的 ETag 就是 MD5，对不上即判定损坏；分片上传的 ETag 形如 `xxx-3` 无法当 MD5 用，直接跳过，一个可校验对象都没有时保持 unknown，不写成 0。本机 MinIO 实测：临时桶写入 1 个对象后读到 `mismatch=0`、`checked=1`，S07 未命中，临时桶已删除；真实损坏无法安全注入，`mismatch>0` 分支由单测覆盖。配置中心不可用（M36）按通用健康端点实现（etcd `/health`、Nacos readiness 等，200 且响应未声明 DOWN 视为健康，连不上按不可用记录），产出 `x.config_center.healthy`；本机临时 etcd 实测：运行中 `healthy=true`，`docker stop` 后 `healthy=false` 并带不可达说明，配合应用侧"config fetch failed"日志即命中 M36。规则字段从 `m.config_center.healthy` 改为 `x.config_center.healthy`（它来自 HTTP 端点，不是 Prometheus 指标）。

**存储配额（S05，2026-12-12）**：通过 MinIO 管理接口 `/minio/admin/v3/get-bucket-quota`（标准库实现 SigV4 签名）读桶的字节配额，已用字节用 ListObjects 累加对象大小（不下载内容，对象数超上限则保持 unknown），多桶取最高使用率写 `x.storage.quota_used_ratio`。配额为 0 表示没有上限，不产出比例而不是写成 0%。本机 MinIO 实测：临时桶写入 600 字节后把配额降到 256 字节，采集到 `quota_used_ratio=4.69`，再写 4KB 被服务端拒绝（`XMinioAdminBucketQuotaExceeded: Bucket quota exceeded`），带着这条真实拒绝日志命中 S05；临时桶与配额已清理。这次实测还暴露一处跨域误报：C04（云资源配额不足）原来只要日志出现 "quota exceeded" 就命中，会把对象存储的配额错误算成云配额问题；已收紧为"必须有云 API 4xx/5xx 状态 + 配额超限文本"（或直接读到 `x.quota.exceeded=true`），并补了回归用例。另外，M13 的 binlog 删除审计（`DB_AUDIT_ENABLED`）代码已接、单测通过，但本轮实机核对时 Docker 引擎中断，未完成真实实例复核，因此暂不计入一档。

**注册中心（M37，2026-12-12）**：Consul 走 `/v1/status/leader`（无 leader 即不可用）与 `/v1/health/service/{name}?passing=true`（只数健康实例），Nacos 走 readiness 与 `instance/list`；没配服务名时只判健康、不数实例，避免把空集群当成故障。本机临时 Consul（dev 模式）实测：注册一个带 TTL 检查的服务后读到 `healthy=true`、`instance_count=1`，把该检查置为 critical 后 `instance_count=0` 命中 M37，停掉 Consul 后 `healthy=false` 同样命中 M37；容器已删除。

**探测目标登记与 DB 压力基线（2026-12-12）**：对象存储 5xx（S01）先要确认"这个入口是不是对象存储"——新增 `PROBE_TARGET_KINDS`（JSON：`{"host:port": "object_store"}`），探测结果按 URL 匹配登记值写 `p.http.target_kind`；未登记时字段缺席、S01 保持 unknown，不从 403/503 反推目标性质。本机实测：本地 503 服务登记为 object_store → `target_kind=object_store`、`status=503`，S01 命中；同一登记下探测 MinIO 根路径得 403，S01 不命中。DB 压力基线（M16/M18）在既有标量查询里加 `Questions`/`Uptime`，用"当前窗口 QPS ÷ 生命周期平均 QPS"写 `x.db.qps_spike_ratio`；窗口内语句少于 10 条、或实例启动不足 60 秒时不出字段，避免采样噪声与冷启动基线。临时 MySQL 实测：启动 67 秒后持续打点，读到 `qps_spike_ratio=30.86`，单独快照不产生命中（还需 Redis 命中率 < 0.5 或淘汰增量 > 1000 才成立）；缓存穿透/雪崩的完整组合没有做端到端注入。

**数据库语句级 digest（M02/M09，2026-12-12）**：从 `performance_schema.events_statements_summary_by_digest` 取耗时前 20 条语句的累计 `COUNT_STAR/SUM_TIMER_WAIT/SUM_NO_INDEX_USED`，两次采样（0.5 秒）求增量：全库窗口平均耗时写 `x.db.query_avg_ms`（M02 与 P95 分支并列），单条语句窗口均值相对其自身历史均值的倍数写 `x.db.same_digest_slowup_ratio`，窗口内出现无索引/无合适索引扫描写 `x.db.plan_changed=true`（MySQL 不暴露执行计划哈希，用"确实发生了全表扫描"作为计划劣化的直接事实）。临时 MySQL 8.0.46 实测：30 万行表先建 `idx_v` 跑 200 次索引查询压出基线，`DROP INDEX` 后同一条 digest 继续查询，采集到 `plan_changed=true`、`same_digest_slowup_ratio=21.85`、`query_avg_ms=18.16`，M09 命中；临时库已删除。MariaDB 或计数器关闭时该表不可用，字段保持 unknown。块存储 IO 延迟（S02）此前按旧字段名记为"缺"，规则实际用的是 `m.disk.io_await{/}` + 日志关键字，本机 Prometheus 实测读到 1.92ms，按口径回填为"现"；触发需要日志里出现 IO 超时关键字，未做注入。M09 的 `plan_changed` 用"无索引扫描"替代执行计划哈希，无法识别"换了索引但都走索引"的计划变化。

---

## 3. 分区能力对照

| 区 | ID 段 | 条目 | 一档 | 二档 | 三档-A | 三档-B | 主要缺口 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 硬件 / 物理 | H01–H09 | 9 | 0 | 0 | 0 | 9 | BMC 电源、SMART、RAID、ECC、SNMP、动环 |
| 主机 / OS | O01–O15 | 15 | 7 | 3 | 5 | 0 | inode、磁盘延迟、内核日志、NTP、sysctl |
| 网络 | N01–N24 | 24 | 5 | 7 | 11 | 1 | 丢包/重排、MTU、NAT、队列、TIME_WAIT、LB、BGP |
| 存储 | S01–S08 | 8 | 6 | 1 | 1 | 0 | 备份任务、分层迁移 |
| 虚拟化 / 云资源 | C01–C10 | 10 | 0 | 0 | 10 | 0 | 云 API 只读接口已接（C03/C04/C07/C08/C09），待实机核对；C01/C02/C05/C10 缺官方状态源 |
| 容器 / 编排 | K01–K23 | 23 | 21 | 1 | 1 | 0 | 期望网格配置（K23）、外部镜像扫描器（`x.image_scan`） |
| 中间件 | M01–M39 | 39 | 29 | 2 | 8 | 0 | 行数骤减/审计、热键、乱序/rebalance、网关、分布式锁 |
| 应用 / 服务 | A01–A27 | 27 | 6 | 8 | 13 | 0 | JVM 与线程、队列、业务断言、期望配置值 |
| 接口 / 流量 | P01–P16 | 16 | 3 | 4 | 9 | 0 | 网关限流/降级/灰度/路由、契约比对 |
| 数据正确性 | D01–D12 | 12 | 0 | 0 | 12 | 0 | 行数/哈希/序号/对账等数据断言 |
| 安全 | SEC01–SEC14 | 14 | 0 | 0 | 14 | 0 | WAF、审计、威胁情报、镜像扫描、访问行为 |
| 变更 / 发布 | CH01–CH13 | 13 | 4 | 5 | 4 | 0 | 迁移/证书/开关状态、灰度实测流量（需网关按版本打标） |
| 可观测性自身 | OB01–OB07 | 7 | 3 | 1 | 3 | 0 | 采集链路心跳、指标真值、追踪采样完整性、看板延迟 |
| 架构级失效 | AR01–AR14 | 14 | 0 | 2 | 12 | 0 | 拓扑图、调用链、副本对比、多故障融合 |
| 业务 / 领域 | BIZ01–BIZ11 | 11 | 0 | 0 | 11 | 0 | 业务断言（规则、金额、库存、对账、模型指标） |
| 人因 / 流程 | HUM01–HUM07 | 7 | 0 | 1 | 6 | 0 | 审计记录、审批、演练与容量报告 |

几处结构性事实：

- **一档为 0 的区有 6 个**：硬件、云资源、数据正确性、安全、业务、人因。它们的共同点是"故障事实不在指标/日志/探测的语义范围内"（云资源区所需字段已在代码里接了只读接口，但未做真实云上核对，按口径暂不计入）。
- **K8s 区 23 条已有 21 条计入一档**：官方状态字段明确（`FailedScheduling`、`OOMKilled`、`Evicted`、`FailedMount`…），只读采集面已接入并在本机 k3s 实测；余下 K20 需配置期望镜像摘要（二档）、K23 缺期望网格配置（三档-A）。
- **数据正确性 + 业务两层共 23 条零覆盖**：现有证据源只回答"服务是否可用、是否变慢"，没有一条在回答"结果是否正确"。这是能力上的语义盲区，不是参数调优能解决的。

---

## 4. 与现有 9 个原因码的对应

体系当前可产出 9 个可确认原因码（4 个 direct + 5 个 registered，合同见 `src/agent/aiops/cause_contracts.yaml`）。它们与 249 条故障类型的对应关系如下：

| 原因码 | 类型 | 对应故障形态（台账 ID） | 字段档位 | 合同约束 |
| --- | --- | --- | --- | --- |
| `configuration_value_rejected` | direct | A11 配置错误、M15 参数配置错误 | 一档 | 须同一次运行、同 `source_sha256`、同字段同值、同 `request_id` |
| `configured_downstream_endpoint_mismatch` | direct | A11 配置错误（端点类） | 一档 | 加载配置快照 + 登记端点可达 + 失败请求日志同时成立 |
| `downstream_stopped_after_request` | direct | O07 进程停止、A01 应用退出、M29 Broker 宕机 | 一档 | 须有停止请求与退出日志，仅"无监听"不足 |
| `dependency_latency_exceeds_upstream_timeout` | direct | P03 接口超时、N01 网络延迟、M02 慢查询 | 一档 | 应用自记超时日志与同端点探测耗时须指向同一请求 |
| `registered_service_stopped` | registered | O07 / A01（容器化登记服务） | 一档 | 仅限 `registered_chains` 列出的完整链 |
| `registered_host_rejected` | registered | A11（`allowed_hosts` 类配置） | 一档 | 须实际返回 `DisallowedHost` 的 400 |
| `registered_dependency_endpoint_mismatch` | registered | A11 + M15（依赖端点） | 一档 | 运行时配置与登记端点须一致指向失败操作 |
| `registered_authentication_rejected` | registered | A11（凭据类）、P02 鉴权 4xx | 一档 | 须有另一消费者对同端点查询成功作对照 |
| `registered_static_mount_mismatch` | registered | A11（静态目录）、S03 挂载错配 | 一档 | 须同时具备资源 404 与登记源内同资源存在 |

读数：

- 9 个原因码收敛在 **6 类故障形态**上：配置值被拒、端点错配、进程/服务停止、依赖延迟超阈、认证拒绝、静态挂载错配。其中 5 类属于"配置与依赖"层，1 类属于"延迟"层。
- 一档 84 条中，真正承载这 9 个既有原因码的只有 **7 条**（A11、M15、O07、A01、P03、P02、S03）；规则原因合同覆盖 **17 条**（O02、O03、N09、N10、A02、A05、A13、A26、M03、M08、M23、M24、K04、K06、K07、CH04、CH11）；其余 **60 条**（如 N07、N08、N17、A24、P01、CH01、CH03）虽然是 D 级事实、现象确定，但**没有对应原因码可落**，最高只能到 `localized_fault`。
- 这就是"84 条可支撑"与"31 个码可确认"之间的落差：**能判定事实不等于能命名原因**。

**规则原因合同扩展（2026-12-11）**：在上述 9 个既有原因码之外，新增 22 个规则原因码——日志直接事实 10 个（`out_of_memory_killed`、`disk_space_exhausted`、`file_descriptor_exhausted`、`unhandled_exception`、`deadlock_detected`、`serialization_error`、`class_loading_conflict`、`connection_reset_observed`、`dns_resolution_failed`、`db_lock_contention`），采集快照直接事实 10 个（`container_oom_killed`、`container_crash_loop`、`container_unhealthy`、`db_read_only`、`db_lock_wait_exceeded`、`mq_backlog_exceeded`、`cache_connection_exhausted`、`disk_io_saturated`、`clock_skew_exceeded`、`inode_exhausted`），变更/发布 2 个（`canary_ratio_mismatch`、`release_order_violated`）。确认条件三条缺一不可：对应规则命中且为 D 级、命中证据编号能在本轮落盘证据中找到、至少一条证据原文能逐字定位到约定见证词。采集快照以 `runtime_collector` 落盘（每来源一条、180 秒时效）；本轮工具返回原文（日志/变更）现按 `raw_hash` 落盘为 `collect:tool_output` 证据（截断 8000 字符），否则日志/变更类命中拿不到可核对编号，定位升级与原因确认都无法成立。合计可确认原因码 31 个。

---

## 5. 与假设空间的落差

假设空间 15 条（7 条默认 + 1 条变更懒加载 + 7 条孵化）。假设负责"提出方向并分配概率"，原因码负责"给出可确认结论"，两者不是一一对应。

| 假设 | 承载条目（示例） | 实际最高可达层级 |
| --- | --- | --- |
| `h_config` | A11、M15、CH02、CH03 | `confirmed_cause`（有码） |
| `h_app` | O07、A01、A02、A13、A24、A26 | `confirmed_cause`（停止类有码）/ 其余 `localized_fault` |
| `h_dep` | M01、M24、M29、P06、P08 | `confirmed_cause`（停止/延迟类）/ 其余 `localized_fault` |
| `h_api` | P01–P06 | `localized_fault`（无原因码） |
| `h_net` | N07、N08、N09、N10、N17 | `localized_fault`（探测已分层，无码） |
| `h_infra` | O01、O02、O03、O05、O06 | `localized_fault`（无码） |
| `h_change` | CH01、CH03、CH05（懒加载） | `localized_fault` |
| `h_container` | K04、K05、K06、K08、K09（仅日志关键词） | 仅抬高假设概率，不足 D 级 |
| 孵化 7 条（`cache_key`、`cron_overlap`、`version_compat`、`clock_skew`、`monitor_fault`、`data_consistency`、`resource_leak`） | M16–M19、M14、O10、OB01–OB03、D01、A03/A04/A10、A12/CH09 | 仅概率，无确认路径 |

结论层级口径沿用现有定义：`confirmed_cause`（可命名直接原因）/ `localized_fault`（定位到故障位置但无法命名原因）/ `healthy_within_scope`（范围内健康）/ `unlocated`（未定位）。**249 条故障类型中，有原因合同的是 31 条（规则合同 21 条 + 既有 direct/registered 合同 10 条），其余 218 条最高只能到 `localized_fault`。** 一档 84 条中，24 条有合同（既有 7 条 + 规则 17 条）。

---

## 6. 可写入论文的结论表述

以下每条都给出可核对的依据，避免超出实证范围。

1. **覆盖率**：以 249 条行业通行故障类型为全集，现有采集实现可直接支撑判定表达式的 84 条（33.7%）；补 35 条单点字段后 119 条（47.8%）；其余 130 条（52.2%）需要新增采集面。依据：§1.1 分档统计（2026-12-12 已按代码回填）。
2. **瓶颈位置**：判定所需证据为直接事实的 178 条中，94 条（52.8%）的事实当前不可得。据此可表述为"制约诊断广度的主要因素是证据采集面，而非判定规则的设计"。
3. **可确认面**：规则原因合同 22 个码对应 21 个故障类型，另有既有 9 个 direct/registered 码（约 10 个类型）；两类合同并行，均要求现场证据闭环（D 级命中 + 证据编号可核对 + 见证词逐字命中）。依据：`fault_rules/causes.yaml`、`cause_contracts.yaml` 与 §4。
4. **层间差异**：容器 / 编排（21）、中间件（29）、主机 / OS（7）三层合计 57/84，是可支撑度最高的三层；容器与中间件主要来自 K8s 只读采集与中间件内部接口接入。云资源、安全、数据正确性、业务四层的一档仍为 0。
5. **语义盲区**：数据正确性（12 条）与业务领域（11 条）共 23 条，其故障表现是"服务可用但结果不对"，现有证据源在语义上不产生该类事实，属于模型层面的盲区。
6. **增量优先级**：K8s 采集面已完成 22/23（K17 需 etcd 端点、K20 的摘要比对需配置期望值、K23 缺期望网格配置），并在本机 k3s 单节点用 9 类注入场景及 sidecar/镜像摘要核对实测命中；已验证场景已固化为 `scripts/fault_injection/run_k8s_matrix.py`，常规矩阵 11/11、节点压力 K09 通过；中间件矩阵 7/7（MySQL 只读/行锁/连接打满/停机、Redis 打满/连接打满/停机，`scripts/fault_injection/run_middleware_matrix.py`）。详见 `docs/fault-injection-matrix-20261211.md`。云 API 只读接口已接代码但待实机核对；下一步单位成本最低的增量是云 API（10 条）与存储剩余（5 条），带外采集（BMC/SMART/SNMP）覆盖 10 条，成本最高、优先级最低。
7. **能力边界一致性**：一档 84 条中 24 条有原因合同（既有 7 + 规则 17），其余 60 条与全部二/三档条目上限仍是 `localized_fault`（或 unknown），说明"事实可观测"与"原因可命名"之间仍有明确断层；这与项目已实证的故障类别（下游停机、配置错误、下游延迟、OOM、磁盘满、死锁、连接重置等）相互印证。

---

## 7. 能力边界与不可宣称项

**结构性边界**

- 单根因假设：多故障并发时按规格第 18 节归并为单主根因，其余记"未决"（仅 AR14 保留多故障路径，且需两个独立维度的 D 级证据）。
- 无分布式追踪：AR02/AR03/AR07 这类"沿调用链传播"的判定不具备证据基础，只能靠拓扑推断。
- 证据时效 180s：超过时效的探测结果不得支撑 `confirmed_cause`，长周期故障（内存泄漏、磁盘缓慢写满）只能靠趋势指标间接支撑。
- 阈值未标定：`TH.*` 为工程默认值，未在真实故障集上校准。
- 单请求、单消费者约束：9 个原因码要求同一次运行、同一 `request_id`、同一配置哈希的闭环证据，跨实例、跨时段现象无法入链。

**不可宣称项（红线）**

- 不得宣称诊断正确率、召回率或 F1。
- 不得宣称机制有效或无效。
- 不得宣称工具降级无害。
- 不得宣称模型可靠。
- 不得把结论外推到生产环境。
- 不得把"字段可支撑"表述为"已实现"或"已验证"。
- 默认配置路径与 `PROBE_ENABLED` 路径的可信度不同，不得合并陈述。

---

## 8. 关联文档

- 故障类型全集与收录台账：[fault-taxonomy-20261211.md](./fault-taxonomy-20261211.md)
- 逐条字段与判定表达式规格：[fault-taxonomy-fields-20261211.md](./fault-taxonomy-fields-20261211.md)
- 故障注入矩阵与逐例结果：[fault-injection-matrix-20261211.md](./fault-injection-matrix-20261211.md)（脚本 `scripts/fault_injection/run_k8s_matrix.py`）
- 原因码合同：`src/agent/aiops/cause_contracts.yaml`
- 假设空间：`src/agent/aiops/strategies/dynamic_classification.py`、`src/agent/aiops/core/hypothesis_generator.py`

---

## 附录：分档 ID 清单（可追溯）

**一档（84 条，现有字段可支撑）**

O01、O02、O03、O07、O08、O13、O14、N07、N08、N09、N10、N17、K01、K02、K03、K04、K05、K06、K07、K08、K09、K10、K11、K12、K13、K14、K15、K16、K17、K18、K19、K21、K22、M02、M03、M04、M05、M06、M07、M08、M09、M10、M11、M15、M16、M18、M19、M20、M21、M22、M23、M24、M25、M26、M27、M29、M31、M33、M34、M35、M36、M37、A01、A02、A11、A13、A24、A26、P01、P02、P03、S01、S02、S03、S04、S05、S07、OB03、OB05、OB07、CH01、CH03、CH04、CH11

**二档（35 条，需补单点字段）**

O06、O10、O12、N01、N02、N06、N18、N20、N22、N23、S01、K20、M01、M14、A03、A06、A07、A09、A10、A12、A15、A25、P04、P05、P06、P10、CH02、CH05、CH06、CH09、CH10、OB01、AR08、AR10、HUM03

**三档-B（10 条，只能带外采集）**

H01–H09、N12

**三档-A（120 条，需新增采集面）** = 全集 249 − 一档 84 − 二档 35 − 三档-B 10，逐条见字段规格的「可得性 = 缺」，按区计数见 §3。
