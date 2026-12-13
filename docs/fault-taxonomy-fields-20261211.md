# 故障类型字段与判定表达式规格

> 配套文档：[fault-taxonomy-20261211.md](./fault-taxonomy-20261211.md)（故障类型全集与收录台账）。
> 本规格逐条对应台账中的 249 个故障 ID，给出**采集字段**、**判定表达式**、**证据等级**与**字段可得性**。
>
> 记录日期：2026-12-11

---

## 0. 通用约定

### 0.1 字段命名空间

| 前缀 | 来源 | 说明 |
| --- | --- | --- |
| `m.` | Prometheus 指标 | 时序数值，带窗口聚合 |
| `l.` | Elasticsearch 日志 | 正则/结构化查询 |
| `p.` | 站点/端口/接口探测 | 本轮单次探测结果 |
| `h.` | Windows 主机 Probe | 现场快照（进程/端口/配置/依赖） |
| `c.` | 变更/发布事件 | 变更记录与时间线 |
| `k.` | Kubernetes API | 事件、状态、条件（**新增采集面**） |
| `o.` | 带外（BMC/SMART/SNMP/动环） | 硬件层（**新增采集面**） |
| `x.` | 外部系统（云 API/WAF/审计/业务断言） | **新增采集面** |

### 0.2 证据等级

| 等级 | 含义 | 可否直接支撑 `confirmed_cause` |
| --- | --- | --- |
| D | 直接证据：字段本身即故障事实（如 `OOMKilled`、`No space left`） | 可以 |
| I | 间接证据：需要与其他字段联合才构成事实（如 CPU 高） | 不可以，只能抬高假设概率 |
| M | 带外/人工：需 BMC、审计或人工核对 | 单独不可，须与运行态证据对齐 |

### 0.3 判定原语

| 原语 | 语义 |
| --- | --- |
| `consecutive(n, win)` | 窗口内连续 n 个采样点满足条件 |
| `rate(metric, win)` | 窗口内变化速率（斜率） |
| `pct(metric, q, win)` | 窗口内 q 分位数 |
| `count(pattern, win)` | 窗口内命中次数 |
| `delta(a, b)` | 两时刻差值 |
| `baseline(metric)` | 过去 N 天同时间段的基线 |
| `z(metric)` | 相对基线的偏离倍数/z 分 |
| `~` | 正则/子串匹配 |
| `∈` | 枚举命中 |
| `∅` | 空集/缺失 |
| `→` | 因果方向（A 发生后 B 出现） |

### 0.4 时间窗

- 故障窗口：`[T0-W, T0]`，默认 `W=30m`，可配。
- 变更对齐窗：`T0-6h ~ T0`。
- 证据时效：沿用现有 180s 规则，超时证据不得作为直接证据。

### 0.5 阈值配置表（`TH.*` 默认值，均可由配置覆盖）

| 键 | 默认 | 键 | 默认 |
| --- | --- | --- | --- |
| `TH.cpu_sat` | 85% | `TH.pool_used` | 95% |
| `TH.mem_avail` | 5% | `TH.lock_wait` | 5s |
| `TH.fs_full` | 98% | `TH.repl_lag` | 10s |
| `TH.inode_full` | 98% | `TH.mq_lag` | 1000 条 |
| `TH.io_await` | 50ms | `TH.err_rate` | 5% |
| `TH.io_util` | 90% | `TH.retry_amp` | 3× |
| `TH.fd_used` | 95% | `TH.qps_spike` | 3× |
| `TH.load_x` | 1.5×核数 | `TH.timeout_ms` | 由 SLO 给出 |
| `TH.clock_skew` | 1000ms | `TH.gc_pause` | 500ms |
| `TH.loss` | 1% | `TH.restart` | 3 次/10m |
| `TH.retrans` | 1% | `TH.slow_query` | 1s（可按业务配） |
| `TH.bw_util` | 90% | `TH.dup` | 0 |
| `TH.rtt_mult` | 2× 基线 | `TH.auth_fail` | 50 次/5m |

### 0.6 可得性标注

「可得性」列已于 2026-12-11 按当前采集实现回填，取值含义：

| 标注 | 含义 |
| --- | --- |
| 现（…） | 表达式所需字段均可由代码产出，括号内注明数据源前提（如 K8s 只读、需 etcd 端点、需组件日志开关） |
| 部分（…） | 关键字段仍缺（如日志有、指标缺；或需外部扫描器），补齐后可跑通 |
| 缺 | 所需采集面当前不存在（云 API、对象存储、业务断言、安全设备等） |
| 带外 | 只能由 BMC / SMART / RAID / ECC / SNMP / 动环提供 |

> "现"表示代码有采集实现，不等于已在真实故障中逐条验证；验证范围见能力评估文档第 2 节。

---

## 1. 硬件 / 物理层（H01–H09）

| ID | 关键字段 | 判定表达式 | 等级 | 可得性 |
| --- | --- | --- | --- | --- |
| H01 | `o.ipmi.power_state`, `o.bmc.reachable`, `m.node.up` | `o.ipmi.power_state ∉ {on} ∨ o.bmc.reachable=false`，且 `m.node.up=0` | D | 带外 |
| H02 | `o.smart.health`, `o.raid.state`, `l.kernel.io_error`, `m.disk.read_err` | `o.smart.health ∈ {failed, warning} ∨ o.raid.state ∈ {degraded, failed}` ∧ `m.disk.read_err > 0` | D | 带外 |
| H03 | `o.ecc.ce_count`, `o.ecc.ue_count`, `l.kernel.mce` | `delta(o.ecc.ue_count, 24h) > 0 ∨ count(l.kernel.mce, 24h) > 0` | D | 带外 |
| H04 | `o.cpu.temp`, `o.cpu.freq_ratio` | `o.cpu.temp ≥ 90℃ ∧ o.cpu.freq_ratio < 0.8` | I | 带外 |
| H05 | `o.nic.link`, `o.nic.crc_err`, `o.optics.power` | `o.nic.link=down ∨ rate(o.nic.crc_err) > 0 ∨ o.optics.power ∉ 正常区间` | D | 带外 |
| H06 | `o.switch.port_state`, `o.snmp.trap`, `p.tcp.state` | `o.switch.port_state=down ∧ p.tcp.state=timeout` 且影响面覆盖目标 | D | 带外 |
| H07 | `o.psu.state`, `o.fan.rpm` | `o.psu.state ∈ {failed, absent} ∨ o.fan.rpm < 阈值` | D | 带外 |
| H08 | `o.env.temp`, `o.env.humidity`, `o.env.water` | `o.env.water=1 ∨ o.env.temp > 阈值 ∨ o.env.humidity 越界` | D | 带外 |
| H09 | `o.rack.members`, `m.node.up` | `count(m.node.up=0 where rack=R) = 整架设备数` | I | 带外 |

## 2. 主机 / 操作系统层（O01–O15）

| ID | 关键字段 | 判定表达式 | 等级 | 可得性 |
| --- | --- | --- | --- | --- |
| O01 | `m.cpu.util`, `m.load.1m`, `h.resources.cpu_percent` | `consecutive(m.cpu.util ≥ TH.cpu_sat, 5, 5m) ∧ m.load.1m > 核数×TH.load_x` | I | 现 |
| O02 | `m.mem.avail_ratio`, `l.kernel.oom_kill`, `h.resources.memory.percent` | `m.mem.avail_ratio ≤ TH.mem_avail ∨ count(l.kernel.oom_kill, 30m) > 0` | D | 现（日志需内核源） |
| O03 | `m.disk.fs_used_ratio{mount}`, `l.app.err` | `m.disk.fs_used_ratio ≥ TH.fs_full ∨ l.app.err ~ "No space left on device"` | D | 现 |
| O04 | `m.disk.inode_used_ratio{mount}`, `l.app.err` | `m.disk.inode_used_ratio ≥ TH.inode_full ∧ l.app.err ~ "No space left on device"` | D | 缺（inode 指标） |
| O05 | `m.disk.io_await`, `m.disk.util`, `m.disk.iops` | `m.disk.io_await > TH.io_await ∧ m.disk.util ≥ TH.io_util` | I | 缺（主机磁盘延迟） |
| O06 | `m.fd.used_ratio`, `h.resources.fd`, `l.app.err` | `m.fd.used_ratio ≥ TH.fd_used ∨ l.app.err ~ "too many open files"` | D | 部分（需 fd 指标） |
| O07 | `h.processes.present(svc)`, `l.app.exit`, `c.stop_request` | `h.processes.present(svc)=false ∧ (l.app.exit ~ "exited" ∨ c.stop_request 存在)` | D | 现 |
| O08 | `m.load.1m`, `m.load.5m` | `m.load.1m > 核数×TH.load_x ∧ consecutive(,3,3m)` | I | 现 |
| O09 | `l.kernel.panic`, `h.event_logs(kernel)`, `o.bmc.restart_reason` | `count(l.kernel.panic, 30m) > 0 ∨ h.event_logs ~ "panic"` | D | 缺（需内核日志） |
| O10 | `h.clock.offset_ms`, `m.ntp.offset` | `abs(h.clock.offset_ms) > TH.clock_skew ∨ abs(m.ntp.offset) > TH.clock_skew` | D | 部分（需 NTP 采集） |
| O11 | `h.config.sysctl`, `m.tcp.listen_overflow` | `h.config.sysctl.somaxconn < 期望 ∧ m.tcp.listen_overflow > 0` | D | 缺（需 sysctl 采集） |
| O12 | `c.deploy(kernel/patch)`, `l.kernel.err`, `m.node.uptime` | `c.deploy(kernel) ∈ [T0-6h,T0] ∧ (l.kernel.err 激增 ∨ 重启)` | M | 部分 |
| O13 | `h.config.hosts`, `p.dns.resolve_ok` | `p.dns.resolve_ok=false ∧ h.config.hosts 与期望不符` | D | 现（配置快照） |
| O14 | `m.disk.fs_used_ratio{mount="/var"}`, `rate(h.text_logs.size)` | `m.disk.fs_used_ratio ≥ TH.fs_full ∧ rate(h.text_logs.size) 异常高` | D | 现 |
| O15 | `h.event_logs(security)`, `h.processes.present` | `h.event_logs ~ "quarantined|blocked" ∧ h.processes.present=false` | M | 缺（需安全软件日志） |

## 3. 网络层（N01–N24）

| ID | 关键字段 | 判定表达式 | 等级 | 可得性 |
| --- | --- | --- | --- | --- |
| N01 | `p.tcp.latency_ms`, `m.net.rtt_ms` | `pct(m.net.rtt_ms,95,5m) > TH.rtt_mult × baseline(m.net.rtt_ms)` | I | 部分 |
| N02 | `m.net.pkt_drop_ratio`, `m.tcp.retrans_ratio` | `m.net.pkt_drop_ratio > TH.loss ∧ m.tcp.retrans_ratio > TH.retrans` | I | 部分 |
| N03 | `m.net.reorder_ratio` | `m.net.reorder_ratio > 阈值` | I | 缺 |
| N04 | `m.net.dup_ratio` | `m.net.dup_ratio > 阈值` | I | 缺 |
| N05 | `m.net.crc_err` | `rate(m.net.crc_err) > 0` | I | 缺 |
| N06 | `m.net.bw_util` | `m.net.bw_util ≥ TH.bw_util` | I | 部分 |
| N07 | `p.tcp.connect`, `h.ports.listening` | `p.tcp.connect="refused" ∧ h.ports.listening(port)=false` | D | 现 |
| N08 | `p.tcp.connect`, `p.icmp.ok` | `p.tcp.connect="timeout" ∧ p.icmp.ok=false` | I | 现 |
| N09 | `l.app.err`, `p.tcp.reset` | `l.app.err ~ "connection reset by peer"` | D | 现 |
| N10 | `p.dns.resolve_ok`, `p.dns.err` | `p.dns.resolve_ok=false ∧ p.dns.err ∈ {NXDOMAIN, SERVFAIL}` | D | 现 |
| N11 | `p.dns.public_ip`, `p.dns.authoritative_ip` | `p.dns.public_ip ≠ p.dns.authoritative_ip`（多次解析一致） | D | 缺 |
| N12 | `o.bgp.prefix_state`, `x.route.snapshot` | `delta(o.bgp.withdrawn, 30m) > 0 ∧ x.route.snapshot 变化` | D | 带外 |
| N13 | `p.http.small_body_ok`, `p.http.large_body_ok` | `small_body_ok=true ∧ large_body_ok=false`（换 MTU 复测一致） | D | 缺（需 MTU 探测） |
| N14 | `m.nat.conntrack_used_ratio`, `m.nat.alloc_fail` | `conntrack_used_ratio ≥ 95% ∨ rate(m.nat.alloc_fail) > 0` | D | 缺 |
| N15 | `m.tcp.syn_recv_q`, `m.tcp.listen_overflow` | `m.tcp.listen_overflow > 0 ∨ m.tcp.syn_recv_q > backlog` | D | 缺 |
| N16 | `m.tcp.timewait_count`, `m.port.ephemeral_used_ratio` | `m.tcp.timewait_count > 阈值 ∧ ephemeral_used_ratio ≥ 90%` | D | 缺 |
| N17 | `p.tcp.connect`, `p.icmp.ok`, `h.network.snapshot` | `p.tcp.connect="timeout" ∧ p.icmp.ok=true`（主机可达但端口被丢） | I | 现 |
| N18 | `h.network.rules`, `p.tcp(from_src).state` | `h.network.rules 变化 ∧ 定向 p.tcp.state=timeout` | D | 部分 |
| N19 | `x.lb.backend.healthy`, `p.service.health` | `x.lb.backend.healthy=false ∧ p.service.health=ok`（LB 误判） | D | 缺 |
| N20 | `p.http.elapsed_ms(跨区)`, `m.net.rtt_ms(跨区)` | `pct(跨区 elapsed_ms,95) > TH.rtt_mult × 同区基线` | I | 部分 |
| N21 | `x.tunnel.status`, `p.tcp(cross).state` | `x.tunnel.status=down ∧ p.tcp(cross).state=timeout` | D | 缺 |
| N22 | `m.tcp.retrans_ratio` | `m.tcp.retrans_ratio > TH.retrans`（持续 5m） | I | 部分 |
| N23 | `p.tls.verify_ok`, `p.tls.err`, `p.tls.not_after` | `p.tls.verify_ok=false ∧ (p.tls.err ~ "expired" ∨ p.tls.not_after < now)` | D | 部分（有 tls 分层，无有效期） |
| N24 | `p.tls.chain_ok`, `p.tls.verify_ok(多客户端)` | `chain_ok=false ∧ 部分客户端 verify_ok=false` | D | 缺 |

## 4. 存储层（S01–S08）

| ID | 关键字段 | 判定表达式 | 等级 | 可得性 |
| --- | --- | --- | --- | --- |
| S01 | `p.http.status`, `p.http.target_kind`, `m.objstore.err_ratio` | `p.http.status ∈ {500,502,503,504} ∧ target_kind=object_store` | D | 现（探测 + `PROBE_TARGET_KINDS` 登记；5xx 需目标类型登记） |
| S02 | `m.disk.io_await{/}`, `l.evidence.text` | `io_await > TH.io_await ∧ 日志含 IO 超时关键字` | I | 现（Prometheus io_await + 应用日志） |
| S03 | `h.mount.state`, `l.kernel.stale_handle` | `h.mount.state ≠ mounted ∨ l.kernel ~ "Stale file handle"` | D | 现（需 Probe 期望挂载配置） |
| S04 | `x.storage.cluster_health`, `x.storage.replica_ok`, `x.storage.service_up` | `cluster_health ∉ {healthy,ok} ∧ replica_ok=false` | D | 现（MinIO 健康端点；503 故障态仅单测） |
| S05 | `x.storage.quota_used_ratio`, `l.evidence.text` | `quota_used_ratio ≥ 1.0 ∧ 日志含配额超限` | D | 现（MinIO 管理接口读配额 + ListObjects 累加；未设配额时未知） |
| S06 | `x.backup.job.status` | `x.backup.job.status=failed` | D | 缺 |
| S07 | `x.checksum.mismatch`, `x.checksum.checked` | `x.checksum.mismatch > 0` | D | 现（MinIO 抽样对象 ETag/MD5 比对；分片上传跳过） |
| S08 | `x.tier.migrate.status`, `l.app.read_err` | `x.tier.migrate.status=failed ∧ l.app.read_err > 0` | D | 缺 |

## 5. 虚拟化 / 云资源层（C01–C10）

| ID | 关键字段 | 判定表达式 | 等级 | 可得性 |
| --- | --- | --- | --- | --- |
| C01 | `x.hypervisor.state`, `m.node.up` | `x.hypervisor.state=unhealthy ∧ 同宿主全部 VM m.node.up=0` | D | 缺 |
| C02 | `x.vm.migrate.status` | `x.vm.migrate.status ∈ {failed, stuck > 超时}` | D | 缺 |
| C03 | `x.volume.attach.status`, `h.mount.state` | `x.volume.attach.status=failed ∧ h.mount.state ≠ mounted` | D | 缺 |
| C04 | `x.quota.limit`, `x.quota.used`, `x.api.err` | `x.quota.limit - x.quota.used < requested ∧ x.api.err ~ "QuotaExceeded"` | D | 缺 |
| C05 | `x.az.status`, `m.node.up(AZ)` | `x.az.status=outage ∧ 同 AZ 节点批量 down` | D | 缺 |
| C06 | `x.instance.spot.reclaimed`, `m.node.up` | `x.instance.spot.reclaimed=true ∧ m.node.up=0` | D | 缺 |
| C07 | `x.cloud_api.status`, `x.cloud_api.err` | `x.cloud_api.status=429 ∨ x.cloud_api.err ~ "Throttling"` | D | 缺 |
| C08 | `x.iam.policy.changed`, `x.cloud_api.status` | `x.iam.policy.changed ∈ [T0-6h,T0] ∧ x.cloud_api.status=403` | D | 缺 |
| C09 | `x.kms.call.ok`, `l.app.crypto_err` | `x.kms.call.ok=false ∧ l.app.crypto_err > 0` | D | 缺 |
| C10 | `x.region.status` | `x.region.status=outage` | D | 缺 |

## 6. 容器 / 编排层（K01–K23）

| ID | 关键字段 | 判定表达式 | 等级 | 可得性 |
| --- | --- | --- | --- | --- |
| K01 | `k.pod.event.reason`, `k.pod.event.message` | `reason ∈ {Failed, BackOff} ∧ message ~ "Failed to pull image"` | D | 现（K8s 事件） |
| K02 | `k.pod.event.message`, `k.image.pull_status` | `pull_status ~ "401|403|unauthorized"` | D | 现（K8s 事件） |
| K03 | `k.pod.event.reason`, `k.pod.event.message` | `reason="FailedScheduling" ∧ message ~ "Insufficient|taint|didn't match|node(s) had"` | D | 现（K8s 事件） |
| K04 | `k.container.terminated.reason`, `k.pod.last_state` | `terminated.reason="OOMKilled"` | D | 现（K8s 容器状态） |
| K05 | `k.pod.status.reason`, `k.pod.event.message` | `status.reason="Evicted" ∧ message ~ "low on resource|pressure"` | D | 现（K8s 事件） |
| K06 | `k.container.restart_count`, `k.container.last_state.reason` | `delta(restart_count, 10m) ≥ TH.restart ∧ last_state.reason ∈ {Error, OOMKilled}` | D | 现（K8s 等待原因） |
| K07 | `k.pod.event.message`, `k.probe.type` | `message ~ "Liveness probe failed|Readiness probe failed|Startup probe failed"` | D | 现（K8s 事件） |
| K08 | `k.node.conditions[Ready].status` | `status="False"` | D | 现（K8s 节点） |
| K09 | `k.node.conditions[MemoryPressure/DiskPressure/PIDPressure]` | `任一 condition=true` | D | 现（K8s 节点） |
| K10 | `k.pod.event.reason`, `k.pvc.status` | `reason ∈ {FailedMount, FailedAttachVolume} ∨ pvc.status=Lost` | D | 现（K8s 事件/PVC） |
| K11 | `k.pod.event.reason`, `k.configmap.exists` | `reason="CreateContainerConfigError" ∧ referenced object 不存在` | D | 现（K8s 事件） |
| K12 | `k.service.selector`, `k.endpoints.count` | `endpoints.count=0 ∧ selector 与 pod labels 不匹配` | D | 现（K8s Endpoints） |
| K13 | `p.http.status`, `k.ingress.rules` | `p.http.status ∈ {404,502} ∧ ingress 规则未命中或后端 Service 异常` | D | 现（需探测 URL） |
| K14 | `k.hpa.replicas`, `m.cpu.util`, `k.hpa.status` | `cpu 超阈值 ∧ replicas 不变 ∧ hpa.status 有 FailedGetScale` | I | 现（需 Prometheus） |
| K15 | `k.cni.log`, `k.pod.network_ready` | `network_ready=false ∨ cni.log ~ "failed to allocate|CNI"` | D | 现（需组件日志开关） |
| K16 | `k.coredns.pod_ready`, `p.dns.resolve_ok(cluster)` | `coredns.pod_ready=false ∨ 集群内 p.dns.resolve_ok=false` | D | 现（K8s 只读） |
| K17 | `k.etcd.leader_changes`, `k.etcd.fsync_ms` | `leader_changes > 0 ∨ fsync_ms > 阈值` | I | 现（需 etcd 端点） |
| K18 | `k.controlplane.health`, `k.apiserver.err` | `apiserver/scheduler/controller-manager health=false` | D | 现（K8s 只读） |
| K19 | `k.runtime.status`, `k.pod.event.message` | `runtime.status=unhealthy ∨ message ~ "runc|containerd"` | D | 现（K8s 只读） |
| K20 | `x.image_scan.critical`, `k.image.digest` | `critical CVE > 0 ∧ 运行实例 digest 命中` | D | 部分（摘要可比对，漏洞扫描需外部） |
| K21 | `k.pod.event.reason`, `k.quota.used` | `reason="FailedCreate" ∧ message ~ "exceeded quota|LimitRange"` | D | 现（K8s 事件） |
| K22 | `k.pod.sidecar.status`, `k.injector.log` | `sidecar.status=error ∨ injector.log ~ "injection failed"` | D | 现（需组件日志开关） |
| K23 | `x.mesh.config`, `p.http.status` | `mesh 路由/熔断配置与期望不符 ∧ p.http 异常` | I | 缺 |

## 7. 中间件层（M01–M39）

### 数据库

| ID | 关键字段 | 判定表达式 | 等级 | 可得性 |
| --- | --- | --- | --- | --- |
| M01 | `x.db.pool.active/max`, `l.app.err` | `pool.active/max ≥ TH.pool_used ∨ l.app.err ~ "Could not get a resource from the pool"` | D | 部分（日志有，池指标缺） |
| M02 | `x.db.query_avg_ms`, `pct(m.db.query_ms,95)` | `query_avg_ms > TH.slow_query ∨ query_p95_ms > TH.slow_query` | I | 现（performance_schema digest 窗口均值；P95 需外部 APM） |
| M03 | `x.db.lock_wait_sec`, `l.app.err` | `lock_wait_sec > TH.lock_wait ∨ l.app.err ~ "Deadlock|Lock wait timeout"` | D | 现（MySQL 只读） |
| M04 | `x.db.long_txn_sec`, `x.db.undo_bytes`, `x.db.history_list_len` | `long_txn_sec > TH ∧ (rate(undo_bytes) > 0 ∨ history_list_len > 1e4)` | I | 现（MySQL 只读；undo 字节增长未覆盖，走历史链分支） |
| M05 | `x.db.repl.lag_sec` | `repl.lag_sec > TH.repl_lag`（持续 3 点） | D | 现（MySQL 只读） |
| M06 | `x.db.role`, `x.db.repl.broken` | `count(role="master") > 1 ∨ repl.broken=true` | D | 现（MySQL 只读） |
| M07 | `x.db.connections/max` | `connections/max ≥ TH.pool_used` | D | 现（MySQL 只读） |
| M08 | `x.db.fs_used_ratio`, `l.db.err` | `fs_used_ratio ≥ TH.fs_full ∧ l.db.err ~ "read-only"` | D | 现（MySQL 只读） |
| M09 | `x.db.same_digest_slowup_ratio`, `x.db.plan_changed` | `slowup_ratio > 3 ∧ plan_changed=true`（无索引扫描） | D | 现（performance_schema digest 增量；无 plan hash，用无索引扫描作劣化事实） |
| M10 | `x.db.mdl_wait`, `x.db.blocking_pid` | `mdl_wait > 0 ∧ blocking_pid ≠ ∅` | D | 现（MySQL 只读） |
| M11 | `x.db.repl.io_thread`, `x.db.repl.sql_thread` | `任一 = stopped` | D | 现（MySQL 只读） |
| M12 | `x.db.backup.status` | `status=failed` | D | 缺 |
| M13 | `x.db.rows_delta`, `x.audit.ops` | `delta(rows) < -TH ∧ audit 含 DELETE/DROP/TRUNCATE` | D | 缺 |
| M14 | `c.deploy(db_version)`, `l.db.err` | `deploy ∈ [T0-6h,T0] ∧ l.db.err ~ "incompatible|SQLException"` | I | 部分 |
| M15 | `h.configuration.values`, `l.app.err` | `configuration.field ≠ expected ∧ l.app.err 指向该字段` | D | 现（配置快照） |

### 缓存

| ID | 关键字段 | 判定表达式 | 等级 | 可得性 |
| --- | --- | --- | --- | --- |
| M16 | `x.cache.hit_ratio`, `x.db.qps_spike_ratio`, `x.cache.miss_type` | `hit_ratio < 0.5 ∧ qps_spike_ratio > 2` | I | 现（Redis INFO + performance_schema Questions；miss 类型未覆盖） |
| M17 | `x.cache.hotkey_ttl_expire`, `x.db.qps` | `同一 hotkey 过期瞬间 db.qps 突增` | I | 缺 |
| M18 | `x.cache.evicted_delta`, `x.db.qps_spike_ratio` | `evicted_delta > 1000 ∧ qps_spike_ratio > 2` | I | 现（Redis 淘汰增量 + performance_schema QPS 基线） |
| M19 | `x.cache.single_key_qps`, `x.cache.value_bytes` | `single_key_qps > 阈值 ∨ value_bytes > 10MB` | I | 现（值体积取 SCAN 抽样 + MEMORY USAGE；单键 QPS 未覆盖） |
| M20 | `x.cache.evicted_total`, `hit_ratio` | `delta(evicted_total) > 0 ∧ hit_ratio 下降` | D | 现（Redis INFO） |
| M21 | `x.cache.repl.lag_sec` | `repl.lag_sec > TH.repl_lag` | D | 现（Redis INFO） |
| M22 | `x.cache.cluster.migrating`, `l.app.err` | `migrating=true ∧ l.app.err ~ "MOVED|ASK"` | D | 现（需 Redis Cluster） |
| M23 | `x.cache.connections/max` | `connections/max ≥ TH.pool_used` | D | 现（Redis INFO） |

### 消息队列

| ID | 关键字段 | 判定表达式 | 等级 | 可得性 |
| --- | --- | --- | --- | --- |
| M24 | `x.mq.consumer_lag`, `rate(lag)` | `lag > TH.mq_lag ∧ rate(lag) > 0` | D | 现（RabbitMQ 管理 API） |
| M25 | `x.mq.dlq_count` | `delta(dlq_count) > 0` | D | 现（RabbitMQ 管理 API） |
| M26 | `x.mq.consume_count`, `x.mq.produce_count` | `consume_count > produce_count`（重复消费） | D | 现（RabbitMQ 管理 API） |
| M27 | `x.mq.produce_count`, `x.mq.consume_count` | `produce_count - consume_count > TH`（持续） | I | 现（RabbitMQ 管理 API） |
| M28 | `x.mq.offset`, `x.biz.seq` | `offset 顺序与业务序号反转` | D | 缺 |
| M29 | `x.mq.broker.up` | `broker.up=0` | D | 现（管理 API 健康） |
| M30 | `x.mq.leader_change` | `delta(leader_change) > 0` | I | 缺 |
| M31 | `x.mq.disk_used_ratio`, `l.producer.err` | `disk_used_ratio ≥ TH.fs_full ∧ producer.err ~ "disk full"` | D | 现（磁盘告警） |
| M32 | `x.mq.rebalance_count` | `delta(rebalance_count, 5m) > 阈值` | I | 缺 |

### 其他中间件

| ID | 关键字段 | 判定表达式 | 等级 | 可得性 |
| --- | --- | --- | --- | --- |
| M33 | `x.search.cluster.status`, `x.search.unassigned_shards` | `status=red ∨ unassigned_shards > 0` | D | 现（ES 集群接口） |
| M34 | `x.search.master_count` | `master_count > 1` | D | 现（ES 节点接口） |
| M35 | `x.search.query_avg_ms`, `pct(x.search.query_ms,95)` | `query_avg_ms > TH.slow_query ∨ query_p95_ms > TH.slow_query` | I | 现（ES `_nodes/stats` 窗口平均；P95 需外部 APM 分位） |
| M36 | `x.config_center.healthy`, `l.evidence.text` | `healthy=false ∧ 日志含配置拉取失败` | D | 现（通用健康端点：etcd/Nacos readiness；需应用日志佐证） |
| M37 | `x.registry.healthy`, `x.registry.instance_count` | `healthy=false ∨ instance_count=0` | D | 现（Consul/Nacos 只读；需配置服务名才数实例） |
| M38 | `x.gw.rate_limited{legit}`, `x.gw.circuit_state` | `rate_limited(legit 流量) > 0 ∨ circuit 误开` | D | 缺 |
| M39 | `x.lock.acquire_fail`, `x.biz.dup_key` | `acquire_fail > 0 ∧ 业务唯一键重复` | D | 缺 |

## 8. 应用 / 服务层（A01–A27）

| ID | 关键字段 | 判定表达式 | 等级 | 可得性 |
| --- | --- | --- | --- | --- |
| A01 | `h.processes.present`, `l.app.exit` | `present=false ∧ l.app.exit ~ "exited|killed"` | D | 现 |
| A02 | `l.app.exc` | `count(l.app.exc ~ "Exception|NullPointer", 30m) > 0` | D | 现 |
| A03 | `m.mem.rss`, `m.jvm.heap_after_gc` | `rate(m.mem.rss, 1h) > 0 ∧ heap_after_gc 逐轮抬升` | I | 部分 |
| A04 | `m.jvm.thread_count` | `rate(thread_count, 30m) > 0`（单调） | I | 缺 |
| A05 | `h.thread_dump.blocked`, `l.app.err` | `blocked > 0 ∧ 存在等待环` | D | 缺（需 jstack） |
| A06 | `m.jvm.pool.active/max`, `l.app.err` | `active/max ≥ TH.pool_used ∨ l.app.err ~ "RejectedExecution"` | D | 部分 |
| A07 | `m.queue.size`, `rate(queue.size)` | `size 持续上升 ∧ rate > 0` | I | 部分 |
| A08 | `m.jvm.gc.pause_p99`, `m.jvm.full_gc_count` | `pause_p99 > TH.gc_pause ∨ delta(full_gc_count, 30m) > 0` | I | 缺 |
| A09 | `m.cpu.util`, `h.processes.top_thread`, `l.app` | `cpu=100% ∧ 单线程占满 ∧ 日志静默` | I | 部分 |
| A10 | `m.fd.used`, `h.processes.connections` | `rate(fd.used, 1h) > 0`（单调） | I | 部分 |
| A11 | `h.configuration.values`, `l.app.err` | `configuration.field ≠ expected ∧ l.app.err 指向该字段` | D | 现 |
| A12 | `c.deploy(dep_version)`, `l.app.err` | `dep_version 变化 ∧ 时间窗内 l.app.err ~ "NoSuchMethod|incompatible"` | D | 部分 |
| A13 | `l.app.exc` | `l.app.exc ~ "SerializationException|JsonParse|Deserialize"` | D | 现 |
| A14 | `p.http.body`, `l.app.charset` | `响应体乱码比例 > 0` 且 `charset 与期望不符` | D | 缺 |
| A15 | `h.clock.timezone`, `l.app.time` | `时区配置 ≠ 期望 ∧ 业务时间偏移` | D | 部分 |
| A16 | `x.biz.dup_key` | `count(dup_key, 30m) > TH.dup` | D | 缺（需业务断言） |
| A17 | `m.retry.count`, `m.req.count` | `rate(retry)/rate(req) > TH.retry_amp` | I | 缺 |
| A18 | `m.circuit.state`, `m.http.error_rate` | `circuit=OPEN ∧ error_rate < TH.err_rate`（误熔断） | D | 缺 |
| A19 | `m.fallback.active`, `x.biz.result_err` | `fallback.active=true ∧ 降级结果错误` | D | 缺 |
| A20 | `x.cache.value`, `x.db.value` | `cache.value ≠ db.value`（同 key） | D | 缺 |
| A21 | `x.biz.assert` | `业务断言失败` | D | 缺 |
| A22 | `x.biz.state`, `delta(state, win)` | `state 不变 ∧ age > 阈值` | D | 缺 |
| A23 | `x.session.miss` | `delta(miss) > 0` | D | 缺 |
| A24 | `l.app.startup`, `p.tcp.connect(dep)` | `startup=failed ∧ dep.tcp ≠ ok` | D | 现 |
| A25 | `l.app.shutdown`, `p.http.dropped` | `shutdown.dropped > 0` | D | 部分 |
| A26 | `l.app.err` | `l.app.err ~ "NoSuchMethodError|ClassNotFoundException"` | D | 现 |
| A27 | `l.app.license`, `x.license.expiry` | `license.expired=true ∨ 启动日志 ~ "license expired"` | D | 缺 |

## 9. 接口 / 流量层（P01–P16）

| ID | 关键字段 | 判定表达式 | 等级 | 可得性 |
| --- | --- | --- | --- | --- |
| P01 | `p.http.status`, `m.http.5xx_rate` | `p.http.status ≥ 500 ∨ m.http.5xx_rate > TH.err_rate` | D | 现 |
| P02 | `p.http.status` | `p.http.status ∈ [400,499]` | D | 现 |
| P03 | `p.http.elapsed_ms` | `elapsed_ms > TH.timeout_ms` | D | 现 |
| P04 | `m.http.error_rate` | `error_rate > TH.err_rate` | I | 部分 |
| P05 | `pct(p.http.elapsed_ms,99)` | `> SLO` | I | 部分 |
| P06 | `m.circuit.state`, `l.app.circuit` | `circuit=OPEN ∨ l.app.circuit ~ "circuit open"` | D | 部分 |
| P07 | `m.gw.rate_limited` | `delta(rate_limited) > 0` | D | 缺 |
| P08 | `m.fallback.active` | `active=true` | D | 缺 |
| P09 | `x.canary.ratio`, `x.canary.plan` | `ratio ≠ plan` | D | 缺 |
| P10 | `m.qps`, `baseline(m.qps)` | `m.qps > TH.qps_spike × baseline` | I | 部分 |
| P11 | `p.http.redirect_hops` | `hops > 5` | D | 缺 |
| P12 | `p.http.preflight_status` | `preflight ≠ 2xx ∧ origin 不匹配` | D | 缺 |
| P13 | `x.gw.route.match`, `p.http.status` | `match=false ∧ status ∈ {404,502}` | D | 缺 |
| P14 | `p.http.req_schema`, `p.http.resp_schema` | `req/resp schema 版本不兼容` | D | 缺 |
| P15 | `p.http.req_body_bytes` | `> 网关限制` | D | 缺 |
| P16 | `m.conn.active/max` | `active/max ≥ TH.pool_used` | D | 缺 |

## 10. 数据正确性 / 一致性层（D01–D12）

| ID | 关键字段 | 判定表达式 | 等级 | 可得性 |
| --- | --- | --- | --- | --- |
| D01 | `x.replica.hash`, `x.db.repl.lag` | `replica.hash 不一致 ∧ lag > 0` | D | 缺 |
| D02 | `x.db.rows_delta`, `x.audit.ops` | `delta(rows) < -TH ∧ audit 含删除操作` | D | 缺 |
| D03 | `x.biz.dup_key` | `count(dup_key) > TH.dup` | D | 缺 |
| D04 | `x.biz.seq_gap` | `seq 连续性断点 > 0` | D | 缺 |
| D05 | `x.db.partition_rows` | `max/min > 阈值` | I | 缺 |
| D06 | `x.cache.value`, `x.db.value` | `cache ≠ db` | D | 缺 |
| D07 | `x.checksum.mismatch` | `> 0` | D | 缺 |
| D08 | `x.db.txn.state`, `x.db.txn.age` | `state=prepared ∧ age > 阈值` | D | 缺 |
| D09 | `x.dtx.branch_state` | `部分 commit、部分未 commit` | D | 缺 |
| D10 | `x.migrate.rows`, `x.migrate.hash` | `迁移前后行数/哈希不一致` | D | 缺 |
| D11 | `x.schema.version`, `l.app.err` | `version ≠ expected ∧ 读写报错` | D | 缺 |
| D12 | `x.backfill.sample_mismatch` | `抽样不一致率 > 阈值` | D | 缺 |

## 11. 安全层（SEC01–SEC14）

| ID | 关键字段 | 判定表达式 | 等级 | 可得性 |
| --- | --- | --- | --- | --- |
| SEC01 | `m.qps`, `x.waf.src_ip_dist` | `qps > TH.qps_spike × baseline ∧ src_ip 集中度异常` | I | 缺 |
| SEC02 | `x.auth.fail_count`, `x.auth.distinct_user` | `fail_count(src_ip,5m) ≥ TH.auth_fail ∧ distinct_user ≥ 10` | D | 缺 |
| SEC03 | `x.access.geo`, `x.access.time` | `新地域/异常时段访问 ∧ 凭据正常但行为异常` | M | 缺 |
| SEC04 | `x.authz.denied`, `x.resource.owner` | `denied > 0 ∧ 访问非归属资源` | D | 缺 |
| SEC05 | `x.waf.rule_hit`, `x.request.payload` | `rule_hit > 0 ∧ payload 命中注入特征` | D | 缺 |
| SEC06 | `x.waf.blocked`, `x.request.legit` | `blocked > 0 ∧ 请求为合法业务` | D | 缺 |
| SEC07 | `x.ocsp.status` | `status=revoked` | D | 缺 |
| SEC08 | `x.dep.manifest_changed`, `x.dep.behavior` | `manifest 变化 ∧ 依赖行为异常` | M | 缺 |
| SEC09 | `x.image_scan.critical` | `> 0` | D | 缺 |
| SEC10 | `m.cpu.util`, `h.processes.unknown`, `x.file.entropy` | `cpu 异常 ∧ 未知进程 ∧ 文件熵异常` | M | 缺 |
| SEC11 | `x.bucket.public`, `p.http.status` | `bucket.public=true` 且可匿名访问 | D | 缺 |
| SEC12 | `l.*` 正则 | `count(l ~ "AK|secret|password|身份证", 24h) > 0` | D | 缺 |
| SEC13 | `x.kms.rotate.status` | `failed` | D | 缺 |
| SEC14 | `x.audit.enabled`, `x.audit.coverage` | `enabled=false ∨ coverage < 阈值` | D | 缺 |

## 12. 变更 / 发布 / 配置管理（CH01–CH13）

| ID | 关键字段 | 判定表达式 | 等级 | 可得性 |
| --- | --- | --- | --- | --- |
| CH01 | `c.change.window`, `l.app.err` | `change ∈ [T0-6h,T0] ∧ 错误率在变更后跃升` | I | 现 |
| CH02 | `c.change.config`, `h.configuration.values` | `config 变更 ∈ 窗口 ∧ 运行态与变更值一致且异常` | D | 部分 |
| CH03 | `h.configuration.values`, `x.config.expected` | `运行态 ≠ 期望` | D | 现 |
| CH04 | `x.canary.ratio`, `x.canary.plan` | `ratio ≠ plan` | D | 现（需变更平台灰度字段） |
| CH05 | `c.rollback`, `l.app.err` | `有回滚记录 ∧ 回滚后仍异常（残留）` | I | 部分 |
| CH06 | `c.deploy(version)`, `l.app.err` | `版本回退 ∧ l.app.err ~ "incompatible"` | D | 部分 |
| CH07 | `x.migrate.status`, `x.migrate.err` | `status=failed ∨ err ≠ ∅` | D | 缺 |
| CH08 | `x.cert.update.status`, `p.tls.verify_ok` | `update=failed ∨ 更新后 verify_ok=false` | D | 缺 |
| CH09 | `c.deploy(dep)`, `l.app.err` | `依赖升级 ∧ 时间窗内错误` | D | 部分 |
| CH10 | `c.change.spec`, `m.resource.used` | `变更后 used 仍 ≥ 阈值` | I | 部分 |
| CH11 | `c.deploy.order`, `l.app.startup` | `发布顺序违反依赖 ∧ startup=failed` | D | 现（需批次/依赖字段） |
| CH12 | `x.bg.switch.status`, `p.http.error_rate` | `switch=failed ∨ 切换后错误率升高` | D | 缺 |
| CH13 | `x.flag.state`, `x.flag.expected` | `state ≠ expected` | D | 缺 |

## 13. 可观测性自身（OB01–OB07）

| ID | 关键字段 | 判定表达式 | 等级 | 可得性 |
| --- | --- | --- | --- | --- |
| OB01 | `m.scrape.up`, `x.agent.heartbeat` | `scrape.up=0 持续 ∧ agent 心跳缺失` | D | 部分 |
| OB02 | `m.metric.value`, `x.truth.value` | `指标与真值偏差 > 阈值` | M | 缺 |
| OB03 | `x.log.ingest_rate` | `ingest_rate 骤降为 0` | D | 现（需日志索引，前后窗口对比） |
| OB04 | `x.trace.sample_rate`, `x.trace.completeness` | `sample_rate 突变 ∨ completeness < 阈值` | I | 缺 |
| OB05 | `x.alert.count` | `count(alert, 5m) > 阈值` | I | 现（需 Alertmanager/Prometheus） |
| OB06 | `x.dashboard.lag_sec` | `> 阈值` | I | 缺 |
| OB07 | `x.monitor.storage_used_ratio`, `x.monitor.write_error` | `≥ TH.fs_full ∧ write_error > 0` | D | 现（Prometheus 自监控；需 size retention 才有水位） |

## 14. 架构级失效模式（AR01–AR14）

| ID | 关键字段 | 判定表达式 | 等级 | 可得性 |
| --- | --- | --- | --- | --- |
| AR01 | `x.topology`, `m.node.up`, `p.http.status` | `单组件 down ∧ 所有依赖它的服务同时不可用` | I | 缺（需拓扑） |
| AR02 | `x.callsvc.err`, `x.downstream.err` | `上游错误率上升 ← 下游故障时间早于上游` | D | 缺（需调用链） |
| AR03 | `m.error_rate(全链路)`, `x.topology` | `局部故障后错误率沿拓扑扩散` | I | 缺 |
| AR04 | `m.conn.reconnect_qps`, `x.lock.wait` | `大量实例同时重连/抢锁，峰值 >> 基线` | I | 缺 |
| AR05 | `x.db.role`, `x.search.master_count` | `双主/多主` | D | 缺 |
| AR06 | `m.retry.rate`, `m.req.rate` | `retry/req > TH.retry_amp ∧ 逐级放大` | I | 缺 |
| AR07 | `m.timeout.rate(链路)` | `超时率沿调用链逐级放大` | I | 缺 |
| AR08 | `m.p99(按分片/实例)` | `单实例 p99 >> 其他实例` | I | 部分 |
| AR09 | `x.alloc.amount`, `x.capacity` | `allocated > capacity` | D | 缺 |
| AR10 | `m.capacity_watermark`, `rate(使用量)` | `水位 > 85% ∧ 增长趋势为正` | I | 部分 |
| AR11 | `x.topology.graph` | `拓扑存在环` | D | 缺 |
| AR12 | `x.lock.service_health`, `x.biz.dup_key` | `锁服务异常 ∧ 并发写冲突` | D | 缺 |
| AR13 | `x.replica.value`, `x.replica.lag` | `副本不一致 ∧ lag 在窗口内` | D | 缺 |
| AR14 | `m.anomaly.count(独立维度)` | `≥2 个独立维度同时异常 ∧ 各自有直接证据` | D | 缺（需多故障融合） |

## 15. 业务 / 领域层（BIZ01–BIZ11）

| ID | 关键字段 | 判定表达式 | 等级 | 可得性 |
| --- | --- | --- | --- | --- |
| BIZ01 | `x.biz.rule_result` | `结果 ≠ 规则期望` | D | 缺 |
| BIZ02 | `x.biz.amount`, `x.biz.expected_amount` | `|amount - expected| > 容差` | D | 缺 |
| BIZ03 | `x.biz.stock`, `x.biz.orders` | `stock < 0 ∨ 超卖数 > 0` | D | 缺 |
| BIZ04 | `x.biz.order_state`, `x.biz.age` | `state 不变 ∧ age > 阈值` | D | 缺 |
| BIZ05 | `x.biz.reconcile_diff` | `diff ≠ 0` | D | 缺 |
| BIZ06 | `x.risk.rule_hit`, `x.biz.user_legit` | `命中风控 ∧ 用户为正常用户` | D | 缺 |
| BIZ07 | `x.biz.ctr`, `baseline(ctr)` | `ctr 下降 > 阈值` | I | 缺 |
| BIZ08 | `x.report.value`, `x.report.recomputed` | `口径差异 > 阈值` | D | 缺 |
| BIZ09 | `x.model.metric`, `baseline(model.metric)` | `指标持续下降` | I | 缺 |
| BIZ10 | `x.feature.null_ratio`, `x.feature.drift` | `null_ratio 上升 ∨ drift > 阈值` | I | 缺 |
| BIZ11 | `m.gpu.mem_used_ratio`, `l.infer.err` | `≥ 95% ∧ l.infer.err ~ "CUDA out of memory"` | D | 缺 |

## 16. 人因 / 流程（HUM01–HUM07）

| ID | 关键字段 | 判定表达式 | 等级 | 可得性 |
| --- | --- | --- | --- | --- |
| HUM01 | `x.audit.operation`, `c.change` | `审计记录 ∈ [T0-6h,T0] ∧ 操作与故障对象一致` | M | 缺 |
| HUM02 | `x.iam.permission`, `x.audit.operation` | `操作超出常规权限范围` | M | 缺 |
| HUM03 | `c.change.time`, `m.qps` | `变更处于高峰时段` | I | 部分 |
| HUM04 | `x.doc.coverage` | `关键服务文档缺失` | M | 缺 |
| HUM05 | `x.alert.to_ack_sec` | `> 阈值` | I | 缺 |
| HUM06 | `x.drill.record` | `无演练记录` | M | 缺 |
| HUM07 | `x.capacity.report`, `m.capacity_watermark` | `评估值与实际水位偏差 > 阈值` | M | 缺 |

---

## 17. 字段可得性矩阵

| 来源 | 现状 | 可提供的字段 | 缺口 |
| --- | --- | --- | --- |
| `m.` Prometheus | 已有 | CPU、内存、磁盘使用率、网络基础、应用自带指标 | 磁盘延迟/inode/fd/NTP/DB/MQ/缓存内部指标 |
| `l.` Elasticsearch | 已有 | 应用错误、异常堆栈、部分系统日志 | 内核日志、审计日志、WAF 日志 |
| `p.` 站点/端口/接口探测 | 已有 | HTTP 状态/耗时、TCP 连接状态、DNS 结果、TLS 分层 | MTU、证书链/有效期、重定向链、CORS 预检 |
| `h.` 主机 Probe | 已有 | 进程、端口、服务、配置快照、依赖探测、资源快照（含磁盘 percent） | 线程转储、NTP 偏移、sysctl、内核事件 |
| `c.` 变更事件 | 已有 | 发布/配置变更记录 | 灰度比例、发布顺序、迁移状态 |
| `k.` K8s API | **缺** | Pod 事件、容器状态、节点条件、HPA、Endpoints | 全部需新增 |
| `o.` 带外 | **缺** | BMC/电源、SMART、RAID、ECC、SNMP、动环 | 全部需新增 |
| `x.` 外部系统 | **缺** | 云 API、WAF、审计、业务断言、配置中心、注册中心、DB/MQ/缓存内部 | 全部需新增 |

## 18. 判定冲突与优先级

同一轮可能同时命中多条表达式，按以下顺序消解：

1. **直接证据优先于间接证据**：`D` 级命中直接抬升为候选根因，`I` 级只抬高假设概率，不得单独确认。
2. **层级归因**：当应用层存在 `D` 级证据（堆栈、OOM、死锁）时，基础设施指标异常降级为症状，不再作为并列根因。
3. **时间先后**：多个 `D` 级候选时，取最早出现且能解释后续现象的作为主根因。
4. **因果方向**：`AR02` 要求下游故障时间早于上游；时间相反则不成立。
5. **证据时效**：超过 180s 的探测结果不得支撑 `confirmed_cause`。
6. **多故障合并**：`AR14` 要求至少两个**独立维度**同时具备 `D` 级证据且时间上不可归因于同一根因；否则按单根因处理，其余记为"未决"。
7. **缺失即降级**：任一关键字段缺失时，相关表达式返回 `unknown`，不得当作 `false`，报告须显式标注该证据源缺席。

## 19. 与现有证据源的落地映射

| 台账区 | 现有可直接落地的表达式 | 需新增采集面 |
| --- | --- | --- |
| 主机 O | O01、O02、O03、O06、O07、O08、O13、O14 | O04、O05、O09、O10、O11、O12、O15 |
| 网络 N | N07、N08、N09、N10、N17 | N01–N06、N11–N16、N18–N24 |
| 容器 K | K04–K06（仅日志文本，不足 D 级） | K01–K23 全部（需 K8s API） |
| 中间件 M | M01、M03、M15、M24（日志文本） | 其余内部指标 |
| 应用 A | A01、A02、A11、A13、A24、A26 | A03–A10、A12、A14–A23、A25、A27 |
| 接口 P | P01–P03 | P04–P16 |
| 变更 CH | CH01、CH03 | CH02、CH04–CH13 |
| 其余区 | — | 全部 |

> 说明：本表只标注**当前字段能否支撑表达式**，不代表表达式本身已实现。现有 9 个原因码对应的表达式集中在 A11、O07、M01、M15 及 registered 系列。
> 按字段缺口分档的能力评估（一档 24 / 二档 37 / 三档 188）见：[fault-capability-assessment-20261211.md](./fault-capability-assessment-20261211.md)。
