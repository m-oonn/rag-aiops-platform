"""Conditional manual advice from verified fault observations, never causal claims."""
import json


def _describe_scope(scope):
    """把 finding 的作用域说成人能读懂的对象名。

    现场问题（2026-12-01）：诊断报告里两条建议正文一模一样，只有折叠后的
    scope 不同（端口 8370 与 8369），看起来像重复条目。根因是五个原因码共用
    同一句不带对象的 `action` 文案。建议文本必须点名对象，否则用户没法照着做。
    """
    if not scope:
        return '该对象'
    if set(scope) == {'dependency'}:
        return f'依赖 {scope["dependency"]}'
    if set(scope) == {'service'}:
        return f'服务 {scope["service"]}'
    if set(scope) == {'local_port'}:
        return f'本机端口 {scope["local_port"]}'
    return '该对象'


def _configured_object(scope, resolution, records, target_id):
    if (resolution or {}).get('status') != 'resolved':
        return json.dumps(scope, sort_keys=True)
    allowed = set(resolution.get('allowed_services', []))
    mapping = resolution.get('dependency_services', {})
    local_dependencies = {}
    for record in records.values():
        raw = json.loads(record['payload'])
        body = raw.get('payload') or {}
        name = body.get('dependency')
        if (raw.get('operation') == 'dependency_probe'
                and (target_id is None or raw.get('target_id') == target_id)
                and body.get('host') in {'localhost', '127.0.0.1', '::1'}
                and name in resolution.get('allowed_dependencies', [])
                and mapping.get(name) in allowed and type(body.get('port')) is int):
            local_dependencies[name] = (mapping[name], body['port'])
    if set(scope) == {'service'} and scope['service'] in allowed:
        return ('service', scope['service'])
    if set(scope) == {'dependency'} and scope['dependency'] in local_dependencies:
        return ('service', local_dependencies[scope['dependency']][0])
    if set(scope) == {'local_port'}:
        services = {name for name, port in local_dependencies.values() if port == scope['local_port']}
        if len(services) == 1:
            return ('service', services.pop())
    return json.dumps(scope, sort_keys=True)


def manual_recommendations(findings, *, resolution=None, records=None):
    from src.agent.aiops.observations import current_probe_records
    records = current_probe_records(records or {})
    recommendations = []
    grouped = {}
    config_services = {(f.get('target_id'), f['scope'].get('service')) for f in findings
                       if f['code'] == 'configuration_error_log_matches_snapshot'}
    for finding in findings:
        code = finding['code']
        if code == 'configuration_error_log_matches_snapshot':
            error = finding['configuration_error']
            expected = ('应用要求的有效整数（按业务配置确定具体值）'
                        if error.get('expected') == 'integer-convertible' else '应用配置规范要求的有效值')
            action = (f'备份 {error["path"]}，由人将 {error["field"]}={error["value"]!r} '
                      f'修正为{expected}；按该应用既有方式使配置生效。')
            prerequisite = (f'本轮已独立核对配置快照与 {error["error_type"]} 日志的来源及字段值；'
                            '操作前复核文件仍为报告所指版本，并确认正确取值及回退值。')
            verification = '修正并重新加载配置后，复测原来失败的业务请求，确认预期 HTTP 状态及业务响应内容，并核对同一新请求日志不再出现该字段的配置解析错误。'
        elif code == 'configured_downstream_endpoint_mismatch':
            mismatch = finding['endpoint_mismatch']
            action = (f'复核 {mismatch["service"]} 配置字段 {mismatch["field"]}；确认应连接登记的 '
                      f'{mismatch["registered_dependency"]}（端口 {mismatch["registered_port"]}）后，'
                      f'由人将配置端口 {mismatch["configured_port"]} 修正为登记端口，并按既有方式重启应用。')
            prerequisite = ('配置快照、该配置端口的失败探测及登记服务的成功探测相互对应；'
                            '操作前仍须确认当前配置版本、业务期望端口及回退方式。')
            verification = ('重新读取应用配置，独立探测配置端点与登记服务端点，再请求下游及入口业务；'
                            '确认状态、响应内容和新日志一致。')
        elif code == 'dependency_latency_exceeds_upstream_timeout':
            latency = finding['latency_timeout']
            action = (f'复核 {latency["dependency"]}（{latency["host"]}:{latency["port"]}）的响应耗时：'
                      f'本轮实测 {latency["observed_ms"]:.0f}ms 已超过应用记录的 '
                      f'{latency["budget_ms"]:.0f}ms 超时阈值。先查明下游变慢的原因（资源、连接数、'
                      '同步调用），不要把调大超时阈值当作修复。')
            prerequisite = ('应用日志的超时失败请求与该端点探测指向同一 host、同一端口；'
                            '操作前确认业务可接受的响应时间，以及超时阈值的原始取值依据。')
            verification = ('修复后重新探测该端点耗时，并请求入口业务；确认耗时回到阈值以内、'
                            '日志不再出现 TimeoutError，且报告中的耗时与阈值同时更新。')
        elif code == 'dependency_http_failed':
            obj = _configured_object(finding['scope'], resolution, records, finding.get('target_id'))
            if isinstance(obj, tuple) and obj[0] == 'service' and (finding.get('target_id'), obj[1]) in config_services:
                continue
            action = '核查该接口对应应用的错误日志及近期变更；确认相关配置或代码异常后，由人修正或回退已确认的变更。'
            prerequisite = '先确认日志与本次失败请求、应用对象和时间窗口对应；不能仅凭HTTP失败认定配置错误或下游故障。'
            verification = '处理后重新请求同一接口，核对HTTP状态、响应内容及应用日志；涉及依赖时同时独立探测依赖。'
        elif code in {'dependency_tcp_failed', 'service_not_running', 'configured_process_not_observed',
                      'port_not_listening', 'expected_port_not_listening'}:
            # 每条建议必须点名对象，否则同一原因的多个对象在报告里长得一模一样。
            # 用「业务对象」而不是原始 scope 命名：既能让端口/依赖/服务三种 scope
            # 指向同一个服务时仍合成一条（保持原有合并口径），又不至于让两条
            # 不同端口的建议正文完全重复。
            obj = _configured_object(finding['scope'], resolution, records, finding.get('target_id'))
            target = f'服务 {obj[1]}' if isinstance(obj, tuple) else _describe_scope(finding['scope'])
            action = (f'针对{target}：结合本轮连接、监听、进程及允许日志的结果，'
                      '确认预期服务应运行后，由人按既有启动方式恢复服务或修正已确认的配置。')
            prerequisite = '使用本轮已取得的对象映射和现场结果；操作前复核状态是否变化并保存日志。缺少的映射仍须核实；连接失败或未发现进程不能说明退出原因。'
            verification = '处理后重新检查同一对象的进程与监听，复测连接及健康接口，再检查入口业务是否恢复。'
        elif code == 'port_owner_mismatch':
            action = '核对监听PID与预期服务进程及端口配置；确认占用冲突后，由人调整端口或处理已确认的占用进程。'
            prerequisite = '先核实PID对应程序及业务影响，排除进程重启或配置映射过期；不能直接终止未知进程。'
            verification = '处理后重新核对端口监听PID与服务PID，再请求对应健康接口及入口业务。'
        else:
            continue
        refs = [{'evidence_id': finding['evidence_id'], 'quote': finding['quote']},
                *finding.get('related_evidence', [])]
        key = (finding.get('target_id'), _configured_object(finding['scope'], resolution, records, finding.get('target_id')), action)
        if key in grouped:
            existing = grouped[key]
            scopes = existing.setdefault('related_scopes', [])
            if finding['scope'] != existing['scope'] and finding['scope'] not in scopes:
                scopes.append(finding['scope'])
            codes = existing.setdefault('finding_codes', [existing['finding_code']])
            if code not in codes:
                codes.append(code)
            existing['evidence'].extend(ref for ref in refs if ref not in existing['evidence'])
            continue
        item = {
            'origin': 'verified_observation_template', 'status': 'manual_review_required',
            'finding_code': code, 'scope': finding['scope'], 'target_id': finding.get('target_id'),
            'evidence': refs,
            'action': action, 'preconditions': [prerequisite,
                '执行前重新采集当前状态，确认故障仍存在且具备对应业务的操作权限。'],
            'risks': ['变更或重启可能中断请求；先备份相关配置，确定业务影响、操作窗口和回退方法。'],
            'verification_steps': [verification],
        }
        grouped[key] = item
        recommendations.append(item)
    return recommendations


def format_manual_recommendations(recommendations):
    if not recommendations:
        return '\n\n人工处理建议：本次没有形成可用的已核验故障层，暂不给出具体修复操作；请补齐现场证据后再判断。\n\n'
    lines = ['', '', '人工处理建议（待人工核对，尚未执行；不作为根因证明）：']
    for item in recommendations:
        if item.get('target_id'):
            lines.append('目标主机：' + str(item['target_id']))
        lines.append('处理对象：' + json.dumps(item['scope'], ensure_ascii=False))
        if item.get('related_scopes'):
            lines.append('同一配置对象的关联检查：' + json.dumps(item['related_scopes'], ensure_ascii=False))
        lines.append('建议：' + item['action'])
        lines.extend('操作前提：' + text for text in item['preconditions'])
        lines.extend('风险：' + text for text in item['risks'])
        lines.extend('处理后验证：' + text for text in item['verification_steps'])
        lines.append('建议依据：' + '、'.join(dict.fromkeys(f"[{ref['evidence_id']}]" for ref in item['evidence'])))
    return '\n'.join(lines)
