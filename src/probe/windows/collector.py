"""Fixed, read-only Windows observation operations."""
from __future__ import annotations

import csv
import fnmatch
import glob
import hashlib
import os
import platform
import socket
import subprocess
import time
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from src.probe.protocol import validate_port_filters
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from urllib.error import HTTPError

import psutil

from src.probe.protocol import (
    MAX_EVENT_ROWS, MAX_PORT_ROWS, MAX_PROCESS_ROWS, MAX_TEXT_BYTES, evidence, redact,
)
from .config import ProbeConfig, ProbeConfigError, allowed_text_path
from ..fingerprint import source_file_count, source_fingerprint


def _safe_dt(value: Any) -> str | None:
    if isinstance(value, datetime):
        # Legacy Event Log returns a naive Windows LOCAL time.
        if value.tzinfo is None:
            value = value.astimezone()
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return None


def _parse_size(text: str) -> int | None:
    """把 tasklist 的 "12,345 K" 变成字节数；解析不了就返回 None，不猜 0。"""
    raw = (text or "").strip().replace(",", "").replace("\u00a0", "")
    if not raw or not raw.split()[0].isdigit():
        return None
    unit = raw.split()[-1].upper()
    scale = {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3}.get(unit, 1)
    return int(raw.split()[0]) * scale


def _tasklist_rows() -> dict[int, tuple[str, int | None]]:
    """一次枚举全部进程的 PID/名称/工作集。

    `psutil.Process(pid).memory_info()` 在低权限服务账户下每个进程约 5 ms，
    330 个进程累计 1.6 s，是 probe_process_snapshot 秒级耗时的来源。tasklist
    由系统一次返回同样信息，实测约 0.5 s 且与进程数关系不大。失败时返回空字典，
    调用方回落到逐进程读取，行为与旧版一致。
    """
    if os.name != "nt":
        return {}
    try:
        completed = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True,
                                   text=True, timeout=20, errors="replace")
    except (OSError, subprocess.SubprocessError):
        return {}
    if completed.returncode != 0:
        return {}
    rows: dict[int, tuple[str, int | None]] = {}
    for record in csv.reader(completed.stdout.splitlines()):
        if len(record) < 5:
            continue
        try:
            pid = int(record[1])
        except (TypeError, ValueError):
            continue
        rows[pid] = (record[0], _parse_size(record[4]))
    return rows


class WindowsCollector:
    def __init__(self, config: ProbeConfig, *, collector_version: str = "1.0.1"):
        self.config = config
        self.collector_version = collector_version

    def _evidence(self, operation: str, payload: Any, *, truncated: bool = False) -> dict[str, Any]:
        result = evidence(target_id=self.config.target_id, operation=operation, payload=redact(payload), truncated=truncated)
        result["collector_version"] = self.collector_version
        return result

    def inventory(self) -> dict[str, Any]:
        return self._evidence("inventory", {
            "hostname": socket.gethostname(),
            "os": platform.platform(aliased=True),
            "system": platform.system(),
            "release": platform.release(),
            "probe_version": self.collector_version,
            # 版本号是常量，改了代码也不会变；指纹才证明「跑的是哪份源码」。
            "source_fingerprint": source_fingerprint(),
            "source_file_count": source_file_count(),
            "target_id": self.config.target_id,
            "configured_services": {name: {"kind": cfg.kind,
                "service_name": cfg.service_name if cfg.kind == 'windows_service' else None,
                "process_names": list(cfg.process_names), "event_logs_available": bool(cfg.log_channels),
                "process_identity_configured": bool(cfg.process_args),
                "spring_configuration_observation_configured": cfg.docker_spring,
                "spring_runtime_observation_configured": bool(cfg.spring_management_port),
                "text_logs_available": bool(cfg.text_logs),
                "text_log_contains_supported": bool(cfg.text_logs),
                "text_logs": list(cfg.text_logs),
                "configuration_available": bool((cfg.config_file and cfg.config_keys) or cfg.docker_django),
                "configuration_file": cfg.config_file,
                "static_resources": list(cfg.static_resources),
                "static_mount_destinations": list(cfg.expected_static_mounts),
                "configuration_keys": list(cfg.config_keys)} for name, cfg in self.config.services.items()},
            "configured_dependencies": sorted(self.config.dependencies),
            "dependency_details": {name: {'host': cfg.host, 'port': cfg.port,
                'source_service': cfg.source_service, 'probe_kind': cfg.probe_kind,
                'http_timeout_seconds': cfg.http_timeout_seconds,
                'bearer_authentication_configured': bool(cfg.bearer_token_file),
                'health_path': cfg.health_path if cfg.health_scheme else None}
                for name, cfg in self.config.dependencies.items()},
        })

    def network(self) -> dict[str, Any]:
        # Fixed command; no path, host, or script text comes from requests.
        command = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$rows = @(Get-NetIPConfiguration | ForEach-Object {
    [pscustomobject]@{
        adapter = $_.InterfaceAlias
        addresses = @((@($_.IPv4Address) + @($_.IPv6Address)) | ForEach-Object { $_.IPAddress } | Where-Object { $_ })
        gateways = @((@($_.IPv4DefaultGateway) + @($_.IPv6DefaultGateway)) | ForEach-Object { $_.NextHop } | Where-Object { $_ })
        dns_servers = @($_.DNSServer | ForEach-Object { $_.ServerAddresses } | Where-Object { $_ })
    }
})
$proxy = Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings' -ErrorAction SilentlyContinue
[pscustomobject]@{
    interfaces = $rows
    proxy_enabled = $(if ($null -ne $proxy.ProxyEnable) { [bool]$proxy.ProxyEnable } else { $null })
} | ConvertTo-Json -Depth 5 -Compress
"""
        try:
            output = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', command],
                                    capture_output=True, encoding='utf-8', errors='strict', timeout=8,
                                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0), check=True)
            payload = json.loads(output.stdout)
            if not isinstance(payload, dict) or not isinstance(payload.get('interfaces'), list):
                raise ValueError('unexpected network snapshot')
        except (OSError, ValueError, subprocess.SubprocessError):
            return self._evidence('network', {'error': 'network_configuration_unavailable'})
        return self._evidence('network', {'hostname': socket.gethostname(), **payload})

    def resources(self) -> dict[str, Any]:
        vm = psutil.virtual_memory()
        disks = []
        seen = set()
        for part in psutil.disk_partitions(all=False):
            if part.mountpoint in seen:
                continue
            seen.add(part.mountpoint)
            try:
                usage = psutil.disk_usage(part.mountpoint)
                disks.append({"mountpoint": part.mountpoint, "fstype": part.fstype,
                              "total": usage.total, "used": usage.used, "free": usage.free,
                              "percent": usage.percent})
            except (OSError, PermissionError):
                disks.append({"mountpoint": part.mountpoint, "error": "unavailable"})
        return self._evidence("resources", {
            "cpu_percent": psutil.cpu_percent(interval=0.1),
            "cpu_count": psutil.cpu_count(),
            "memory": {"total": vm.total, "available": vm.available, "used": vm.used, "percent": vm.percent},
            "disks": disks,
            "network": {name: stats._asdict() for name, stats in psutil.net_io_counters(pernic=True).items()},
        })

    def services(self, name: str) -> dict[str, Any]:
        cfg = self.config.service(name)
        if cfg.kind == 'docker':
            from .docker_readonly import state
            return self._evidence('services', {'service': name, **state(cfg)})
        if cfg.kind == 'process':
            return self._evidence('services', {'service': name, 'kind': cfg.kind,
                'state': 'not_applicable', 'reason': 'process application; use process and entry observations'})
        payload: dict[str, Any] = {"service": name, "service_name": cfg.service_name}
        try:
            import win32service
            manager = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_CONNECT)
            handle = win32service.OpenService(manager, cfg.service_name, win32service.SERVICE_QUERY_STATUS)
            try:
                status = win32service.QueryServiceStatusEx(handle)
                state_map = {
                    win32service.SERVICE_STOPPED: "stopped", win32service.SERVICE_START_PENDING: "start_pending",
                    win32service.SERVICE_STOP_PENDING: "stop_pending", win32service.SERVICE_RUNNING: "running",
                    win32service.SERVICE_CONTINUE_PENDING: "continue_pending", win32service.SERVICE_PAUSE_PENDING: "pause_pending",
                    win32service.SERVICE_PAUSED: "paused",
                }
                payload.update({"state": state_map.get(status["CurrentState"], str(status["CurrentState"])),
                                "status_code": status["CurrentState"], "pid": status.get("ProcessId")})
            finally:
                win32service.CloseServiceHandle(handle)
                win32service.CloseServiceHandle(manager)
        except ImportError:
            payload["error"] = "pywin32 unavailable"
        except Exception as exc:
            payload["state"] = "unavailable"
            payload["error"] = type(exc).__name__
        return self._evidence("services", payload)

    def processes(self, name: str | None = None, *, sort_by: str = 'memory') -> dict[str, Any]:
        if sort_by not in {'memory', 'cpu'}:
            raise ProbeConfigError('sort_by must be memory or cpu')
        if name and self.config.service(name).kind == 'docker':
            from .docker_readonly import state
            item = state(self.config.service(name))
            running = item['state'] == 'running'
            return self._evidence('processes', {'service': name, 'kind': 'docker',
                'matched_count': int(running), 'skipped_count': 0,
                'processes': [{'pid': item['pid'], 'name': item['container']}] if running else [],
                'coverage': 'container_main_process_only'})
        allowed = set(self.config.service(name).process_names) if name else None
        identity = self.config.service(name).process_args if name else ()
        # 一次 tasklist 拿全量 PID/名称/工作集；逐进程 memory_info() 在低权限服务账户下
        # 每个约 5 ms，330 个进程要 1.6 s，是 process 快照秒级耗时的主因。
        bulk = _tasklist_rows()
        rows = []
        sampled = []
        inspected = skipped = 0
        for proc in psutil.process_iter(["pid", "name"]):
            inspected += 1
            try:
                pname = proc.info.get("name") or ""
                if allowed is not None and not any(fnmatch.fnmatch(pname.lower(), x.lower()) for x in allowed):
                    continue
                if identity:
                    argv = proc.cmdline()
                    if not argv:
                        skipped += 1
                        continue
                    if not any(tuple(argv[i:i + len(identity)]) == identity
                               for i in range(len(argv) - len(identity) + 1)):
                        continue
                pid = proc.info.get("pid")
                memory_bytes = bulk.get(pid, (None, None))[1]
                if memory_bytes is None:
                    # 批量来源缺该进程（刚启动或 tasklist 不可用）时，才退回逐进程读取。
                    try:
                        info = proc.memory_info()
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        memory_bytes = None
                    else:
                        memory_bytes = getattr(info, "rss", None)
                row = {"pid": pid, "name": pname, "cpu_percent": None,
                       "memory_bytes": memory_bytes}
                if os.name == 'nt' and row['pid'] == 0:
                    row['cpu_role'] = 'idle_time_not_workload'
                rows.append(row)
                sampled.append((proc, row))
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                skipped += 1
        # 逐进程 CPU 没有批量接口（Windows 只能 OpenProcess 后读 GetProcessTimes，
        # 而 ctypes 在冻结运行时缺 libffi 不可用），因此只在调用方明确按 CPU 排序时才付
        # 这个代价；按内存排序时如实标记 cpu_sampled=false，不把未采样记成不可用。
        # 采样时把两次读取放进同一个 oneshot 上下文，每进程只开一次句柄：低权限服务
        # 账户下 OpenProcess 本身约 5 ms，两次读取各开一次会把 CPU 快照拖到 3 秒以上。
        if sort_by == 'cpu':
            contexts = []
            for proc, row in sampled:
                opener = getattr(proc, 'oneshot', None)
                holder = opener() if callable(opener) else None
                if holder is not None:
                    try:
                        holder.__enter__()
                    except (psutil.NoSuchProcess, psutil.AccessDenied) as exc:
                        row['cpu_error'] = type(exc).__name__
                        continue
                contexts.append((proc, row, holder))
                try:
                    # 首次非阻塞读只是基线，不是测量值。
                    proc.cpu_percent(interval=None)
                except (psutil.NoSuchProcess, psutil.AccessDenied) as exc:
                    row['cpu_error'] = type(exc).__name__
            try:
                time.sleep(0.1)
                for proc, row, _holder in contexts:
                    if 'cpu_error' in row:
                        continue
                    try:
                        row['cpu_percent'] = proc.cpu_percent(interval=None)
                    except (psutil.NoSuchProcess, psutil.AccessDenied) as exc:
                        row['cpu_error'] = type(exc).__name__
            finally:
                for _proc, _row, holder in contexts:
                    if holder is None:
                        continue
                    try:
                        holder.__exit__(None, None, None)
                    except Exception:  # noqa: BLE001 - 关闭句柄失败不影响已采到的读数
                        pass
        key = 'memory_bytes' if sort_by == 'memory' else 'cpu_percent'
        rows.sort(key=lambda row: (row[key] is not None, row[key] or 0), reverse=True)
        return self._evidence("processes", {"service": name, "processes": rows[:MAX_PROCESS_ROWS],
            'sort_by': sort_by, 'selection': 'top_accessible_processes',
            'inspected_count': inspected, 'matched_count': len(rows), 'skipped_count': skipped,
            'memory_unavailable_count': sum(row['memory_bytes'] is None for row in rows),
            'cpu_unavailable_count': sum('cpu_error' in row for row in rows),
            'cpu_sampled': sort_by == 'cpu',
            'memory_basis': 'working_set_rss_bytes_not_unique_or_total_host_memory',
            "cpu_sample_interval_seconds": 0.1 if sort_by == 'cpu' else None,
            "cpu_percent_basis": "100_per_logical_core"}, truncated=len(rows) > MAX_PROCESS_ROWS)

    def ports(self, *, limit: int = MAX_PORT_ROWS, local_port: int | None = None,
              listening_only: bool = False) -> dict[str, Any]:
        validate_port_filters(local_port, listening_only)
        limit = max(1, min(int(limit), MAX_PORT_ROWS))
        rows = []
        truncated = False
        try:
            connections = psutil.net_connections(kind="inet")
        except (psutil.AccessDenied, OSError) as exc:
            return self._evidence("ports", {"error": type(exc).__name__, "ports": [],
                "local_port": local_port, "listening_only": listening_only, "limit": limit})
        matches = [conn for conn in connections
            if (local_port is None or (conn.laddr and conn.laddr.port == local_port))
            and (not listening_only or conn.status == psutil.CONN_LISTEN)]
        for conn in matches:
            if len(rows) >= limit:
                truncated = True
                break
            local = conn.laddr
            remote = conn.raddr
            rows.append({"family": str(conn.family), "type": str(conn.type), "status": conn.status,
                         "local": {"host": local.ip, "port": local.port} if local else None,
                         "remote": {"host": remote.ip, "port": remote.port} if remote else None,
                         "pid": conn.pid})
        return self._evidence("ports", {"ports": rows, "local_port": local_port,
            "listening_only": listening_only, "limit": limit,
            "matched_count": len(matches)}, truncated=truncated)

    def event_logs(self, name: str, *, since_minutes: int = 60, limit: int = MAX_EVENT_ROWS) -> dict[str, Any]:
        cfg = self.config.service(name)
        if since_minutes < 1 or since_minutes > 24 * 60:
            raise ProbeConfigError("since_minutes must be between 1 and 1440")
        limit = max(1, min(int(limit), MAX_EVENT_ROWS))
        payload: dict[str, Any] = {"service": name, "channels": list(cfg.log_channels),
                                   "since_minutes": since_minutes, "limit": limit, "events": []}
        if not cfg.log_channels:
            payload["error"] = "no event channels configured"
            return self._evidence("event_logs", payload)
        try:
            import win32evtlog
            cutoff = datetime.now(timezone.utc) - timedelta(minutes=since_minutes)
            for channel in cfg.log_channels:
                handle = win32evtlog.OpenEventLog(None, channel)
                try:
                    flags = win32evtlog.EVENTLOG_BACKWARDS_READ | win32evtlog.EVENTLOG_SEQUENTIAL_READ
                    reached_cutoff = False
                    for batch in iter(lambda: win32evtlog.ReadEventLog(handle, flags, 0), []):
                        for event in batch:
                            created = _safe_dt(getattr(event, "TimeGenerated", None))
                            if not created:
                                continue
                            if datetime.fromisoformat(created.replace("Z", "+00:00")) < cutoff:
                                reached_cutoff = True
                                break
                            provider = getattr(event, "SourceName", None)
                            if cfg.log_providers and provider not in cfg.log_providers:
                                continue
                            row = {"channel": channel, "provider": provider,
                                                      "event_id": getattr(event, "EventID", None),
                                                      "level": getattr(event, "EventType", None),
                                                      "collected_at": created,
                                                      "strings": list(getattr(event, "StringInserts", None) or [])[:20]}
                            if len(json.dumps(row, ensure_ascii=False).encode("utf-8")) + len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > MAX_TEXT_BYTES:
                                return self._evidence("event_logs", payload, truncated=True)
                            payload["events"].append(row)
                            if len(payload["events"]) >= limit:
                                return self._evidence("event_logs", payload, truncated=True)
                        if reached_cutoff:
                            break
                finally:
                    win32evtlog.CloseEventLog(handle)
        except ImportError:
            payload["error"] = "pywin32 unavailable"
        except Exception as exc:
            payload["error"] = type(exc).__name__
        return self._evidence("event_logs", payload)

    def text_logs(self, name: str, path: str, *, lines: int = 100, contains: str = '') -> dict[str, Any]:
        if not isinstance(contains, str) or len(contains) > 120 or any(ord(c) < 32 for c in contains):
            raise ProbeConfigError('log contains must be at most 120 printable characters')
        cfg = self.config.service(name)
        if cfg.kind == 'docker':
            if path == f'docker://{cfg.docker_container}/http-exchanges' and cfg.spring_management_port:
                from .spring_readonly import request_logs
                body, truncated = request_logs(cfg, max(1, min(int(lines), 1000)), contains=contains)
                return self._evidence('text_logs', {'service': name, **body}, truncated=truncated)
            if path != f'docker://{cfg.docker_container}/stdout':
                raise ProbeConfigError('Docker log reference is not configured')
            from .docker_readonly import logs
            body, truncated = logs(cfg, max(1, min(int(lines), 1000)), contains=contains)
            return self._evidence('text_logs', {'service': name, **body}, truncated=truncated)
        if not allowed_text_path(self.config, name, path):
            raise ProbeConfigError("text log path is outside the configured allow-list")
        lines = max(1, min(int(lines), 1000))
        matches = glob.iglob(path) if any(x in path for x in "*?[") else iter([path])
        selected_path = next(matches, None)
        if selected_path is None:
            return self._evidence("text_logs", {"service": name, "path": path,
                                                 "line_limit": lines, "error": "file not found"})
        if not allowed_text_path(self.config, name, selected_path):
            raise ProbeConfigError("matched log file is outside the configured allow-list")
        raw, actual, size, _ = self._read_allowed_bytes(name, selected_path, tail=True)
        text = redact(raw.decode("utf-8", errors="replace")).splitlines()
        matched = [row for row in text if contains in row] if contains else text
        selected = matched[-lines:]
        return self._evidence("text_logs", {"service": name, "path": actual,
                                             "line_limit": lines, "lines": selected,
                                             **({'contains': contains, 'filtered_out_lines': len(text) - len(matched),
                                                 'covers_full_history': False} if contains else {})},
                              truncated=size > MAX_TEXT_BYTES or len(matched) > lines or any(x in path for x in "*?["))

    def _read_allowed_bytes(self, name, path, *, patterns=None, tail=False):
        if not allowed_text_path(self.config, name, path, patterns=patterns):
            raise ProbeConfigError('file path is outside the configured allow-list')
        with open(path, "rb") as handle:
            # Validate the opened handle, so a link swapped during open cannot escape.
            if os.name == "nt":
                import msvcrt
                import win32file
                actual = win32file.GetFinalPathNameByHandle(msvcrt.get_osfhandle(handle.fileno()), 0)
                if actual.startswith('\\\\?\\'):
                    actual = actual[4:]
            else:
                actual = str(Path(f"/proc/self/fd/{handle.fileno()}").resolve(strict=True))
            if not allowed_text_path(self.config, name, actual, patterns=patterns):
                raise ProbeConfigError("opened log file is outside the configured allow-list")
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(0, size - MAX_TEXT_BYTES) if tail else 0)
            raw = handle.read(MAX_TEXT_BYTES if tail else MAX_TEXT_BYTES + 1)
            modified = os.fstat(handle.fileno()).st_mtime_ns
        return raw, actual, size, modified

    def configuration(self, name: str) -> dict[str, Any]:
        cfg = self.config.service(name)
        body = {'service': name}
        if cfg.kind == 'docker':
            from .docker_readonly import configuration
            payload = configuration(cfg)
            payload.setdefault('source_sha256', hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest())
            return self._evidence('configuration', {**body, **payload})
        if not cfg.config_file or not cfg.config_keys:
            return self._evidence('configuration', {**body, 'error': 'configuration_not_configured'})
        try:
            raw, actual, size, modified = self._read_allowed_bytes(
                name, cfg.config_file, patterns=(cfg.config_file,))
        except FileNotFoundError:
            return self._evidence('configuration', {**body, 'error': 'file_not_found'})
        if size > MAX_TEXT_BYTES or len(raw) > MAX_TEXT_BYTES:
            return self._evidence('configuration', {**body, 'error': 'configuration_too_large'})
        body.update(path=actual, source_sha256=hashlib.sha256(raw).hexdigest(), modified_at_ns=modified)
        try:
            parsed = json.loads(raw.decode('utf-8'))
            if not isinstance(parsed, dict):
                raise ValueError('not an object')
        except (ValueError, UnicodeError):
            return self._evidence('configuration', {**body, 'error': 'invalid_json_object'})
        return self._evidence('configuration', {**body,
            'values': {key: parsed[key] for key in cfg.config_keys if key in parsed},
            'missing_keys': [key for key in cfg.config_keys if key not in parsed]})

    def dependency_probe(self, name: str) -> dict[str, Any]:
        cfg = self.config.dependency(name)
        if cfg.source_service:
            from .docker_readonly import dependency
            return self._evidence('dependency_probe', {'dependency': name, **dependency(self.config, cfg)})
        result: dict[str, Any] = {"dependency": name, "host": cfg.host, "port": cfg.port}
        started = time.monotonic()
        try:
            result["dns"] = socket.gethostbyname_ex(cfg.host)[2]
        except OSError as exc:
            result["dns_error"] = type(exc).__name__
        try:
            with socket.create_connection((cfg.host, cfg.port), timeout=3):
                result["tcp"] = "ok"
        except OSError as exc:
            result["tcp"] = "failed"
            result["tcp_error"] = type(exc).__name__
        if cfg.health_scheme and result["tcp"] == "failed":
            # A refused TCP connect already proves the endpoint cannot answer
            # HTTP; probing it again only repeats the same failure at full
            # timeout cost.  Keep the key so summaries and status stay stable.
            result["http"] = {"skipped": "tcp failed"}
        elif cfg.health_scheme:
            host = f"[{cfg.host}]" if ":" in cfg.host else cfg.host
            url = f"{cfg.health_scheme}://{host}:{cfg.port}{cfg.health_path}"
            try:
                headers, token = {"Accept": "*/*"}, None
                if cfg.bearer_token_file:
                    try:
                        path = Path(cfg.bearer_token_file)
                        if (not path.is_file() or path.is_symlink() or path.stat().st_size > 8192
                                or any(p.is_symlink() or p.is_junction() for p in path.parents)):
                            raise ProbeConfigError('local bearer token unavailable')
                        token = path.read_text(encoding='utf-8').strip()
                    except (OSError, UnicodeError) as exc:
                        raise ProbeConfigError('local bearer token unreadable') from exc
                    if not token or any(c.isspace() for c in token):
                        raise ProbeConfigError('local bearer token invalid')
                    headers['Authorization'] = 'Bearer ' + token
                req = Request(url, method="GET", headers=headers)
                class _NoRedirect(HTTPRedirectHandler):
                    def redirect_request(self, req, fp, code, msg, headers, newurl):
                        return None
                try:
                    response = build_opener(ProxyHandler({}), _NoRedirect()).open(req, timeout=cfg.http_timeout_seconds)
                except HTTPError as exc:
                    # An HTTP error is still a response from the configured server.
                    response = exc
                with response:
                    body = response.read(1025)
                    result["http"] = {"status": response.code, "url": url,
                        "body_prefix": body[:1024].decode("utf-8", errors="replace").replace(token, '[REDACTED]') if token else body[:1024].decode("utf-8", errors="replace"),
                        "truncated": len(body) > 1024}
                    if token:
                        result['http']['authenticated_request'] = True
                    # A fixed exception label from the response title is an
                    # observation, not a conclusion about configuration.
                    if ('<title>DisallowedHost ' in result['http']['body_prefix']
                            or result['http']['body_prefix'].startswith('DisallowedHost at /\n')):
                        result['http']['exception_type'] = 'DisallowedHost'
            except Exception as exc:
                result["http"] = {"error": type(exc).__name__}
        result["elapsed_ms"] = round((time.monotonic() - started) * 1000, 1)
        # Only the body prefix is bounded; status and connection fields are complete.
        return self._evidence("dependency_probe", result)

    def baseline(self) -> dict[str, Any]:
        return {
            "target_id": self.config.target_id,
            "collected_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "resources": self.resources(),
            "services": {name: self.services(name) for name in self.config.services},
            "processes": self.processes(),
            "ports": self.ports(),
        }

    def collect(self, operation: str, params: dict[str, Any]) -> dict[str, Any]:
        if operation == 'configuration':
            if set(params) != {'service'} or not isinstance(params['service'], str):
                raise ProbeConfigError('configuration accepts only a configured service name')
            return self.configuration(params['service'])
        if operation == "inventory": return self.inventory()
        if operation == "network":
            if params:
                raise ProbeConfigError('network accepts no parameters')
            return self.network()
        if operation == "resources": return self.resources()
        if operation == "services": return self.services(str(params.get("service")))
        if operation == "processes": return self.processes(params.get("service"), sort_by=params.get('sort_by', 'memory'))
        if operation == "ports": return self.ports(limit=params.get("limit", MAX_PORT_ROWS),
            local_port=params.get('local_port'), listening_only=params.get('listening_only', False))
        if operation == "event_logs": return self.event_logs(str(params.get("service")), since_minutes=params.get("since_minutes", 60), limit=params.get("limit", MAX_EVENT_ROWS))
        if operation == "text_logs": return self.text_logs(str(params.get("service")), str(params.get("path")), lines=params.get("lines", 100), contains=params.get('contains', ''))
        if operation == "dependency_probe": return self.dependency_probe(str(params.get("dependency")))
        raise ProbeConfigError(f"unsupported operation: {operation}")

