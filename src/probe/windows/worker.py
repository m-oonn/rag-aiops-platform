"""Isolated collector process: fixed operations only, no command execution.

Collection runs in a separate interpreter so a hang or crash in ``psutil`` or a
collector plugin cannot take the Probe service down. Starting that interpreter
is expensive on the deployed frozen runtime (roughly 1 s for a cold process
against 95 ms for an actual collection), so the child is kept warm and reused
across requests instead of being created per call. Isolation is preserved: a
timeout or a broken pipe kills the child and the next request starts a new one.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
from typing import Callable

from src.probe.protocol import OPERATIONS
from .collector import WindowsCollector
from .config import load_config


def _collector_executable() -> Path:
    # pythonservice.exe hosts a service, not a Python command line interpreter.
    executable = Path(sys.executable)
    if executable.name.lower() == "pythonservice.exe":
        executable = executable.with_name("python.exe")
    return executable


class _CollectorProcess:
    """A warmed collector child serving one request at a time."""

    def __init__(self, config_path: Path, *, cwd: str, loop: asyncio.AbstractEventLoop):
        self._config_path = str(config_path)
        self._cwd = cwd
        self._loop = loop
        self._process: asyncio.subprocess.Process | None = None

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        return self._loop

    @property
    def process(self) -> asyncio.subprocess.Process | None:
        return self._process

    async def _start(self) -> asyncio.subprocess.Process:
        process = await asyncio.create_subprocess_exec(
            str(_collector_executable()), "-m", "src.probe.windows.worker", "--serve",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=0x08000000 if os.name == "nt" else 0,
            cwd=self._cwd,
        )
        self._process = process
        return process

    async def request(self, operation: str, params: dict,
                      should_stop: Callable[[], bool], deadline: float) -> dict:
        process = self._process
        if process is None or process.returncode is not None:
            process = await self._start()
        assert process.stdin is not None and process.stdout is not None
        payload = json.dumps({"config": self._config_path, "operation": operation,
                              "params": params}).encode() + b"\n"
        try:
            process.stdin.write(payload)
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            await self.close()
            raise RuntimeError("collector process closed the request pipe") from exc
        return await self._read_response(process, should_stop, deadline)

    async def _read_response(self, process: asyncio.subprocess.Process,
                             should_stop: Callable[[], bool], deadline: float) -> dict:
        assert process.stdout is not None
        reader = asyncio.ensure_future(process.stdout.readline())
        try:
            while not reader.done():
                if should_stop():
                    raise InterruptedError("probe stopped during collection")
                if self._loop.time() >= deadline:
                    raise TimeoutError("collection exceeded time limit")
                await asyncio.wait({reader}, timeout=0.1)
            line = reader.result()
        finally:
            if not reader.done():
                reader.cancel()
            if reader.done() and not reader.cancelled():
                reader.exception()
        if not line:
            await self.close()
            raise RuntimeError("collector process exited without a response")
        response = json.loads(line)
        if "error" in response:
            raise ValueError(response["error"])
        return response["result"]

    async def close(self) -> None:
        process = self._process
        self._process = None
        if process is None:
            return
        if process.returncode is None:
            process.kill()
        try:
            await process.wait()
        except (ProcessLookupError, RuntimeError):
            pass


_PROCESSES: dict[tuple[str, str], _CollectorProcess] = {}


def _kill_sync(process: asyncio.subprocess.Process | None) -> None:
    """Reap a child whose event loop is gone; no awaits are possible there."""
    if process is None or process.returncode is not None:
        return
    try:
        process.kill()
    except (ProcessLookupError, RuntimeError):
        pass


def _collector_process(config_path: Path, loop: asyncio.AbstractEventLoop) -> _CollectorProcess:
    """Return the warm child for this config, replacing one bound to a dead loop."""
    key = (str(config_path), str(Path(__file__).resolve().parents[3]))
    worker = _PROCESSES.get(key)
    if worker is None or worker.loop is not loop:
        if worker is not None:
            # The old child belongs to a closed loop (tests, restarted service);
            # it can never be awaited again, so kill it without waiting.
            _kill_sync(worker.process)
        worker = _CollectorProcess(config_path, cwd=key[1], loop=loop)
        _PROCESSES[key] = worker
    return worker


def close_collector_sync() -> None:
    """Kill warm children when the owning loop is already closed or closing."""
    while _PROCESSES:
        _, worker = _PROCESSES.popitem()
        _kill_sync(worker.process)


async def close_collector() -> None:
    """Stop every warm child; used when the Probe service shuts down."""
    while _PROCESSES:
        _, worker = _PROCESSES.popitem()
        await worker.close()


async def collect_isolated(config_path: Path, operation: str, params: dict,
                           should_stop: Callable[[], bool] = lambda: False,
                           *, timeout: float = 15.0) -> dict:
    if operation not in OPERATIONS | {"baseline"}:
        raise ValueError("unsupported collector operation")
    loop = asyncio.get_running_loop()
    worker = _collector_process(config_path, loop)
    deadline = loop.time() + timeout
    try:
        return await worker.request(operation, params, should_stop, deadline)
    except ValueError:
        # The child answered with a collector error; it is still healthy.
        raise
    except BaseException:
        # Never reuse a child after a timeout, a stop or a broken pipe: its
        # state is unknown and the next caller must start clean.
        await worker.close()
        raise


def _serve() -> None:
    """Answer one request per stdin line so the caller pays startup cost once."""
    configs: dict[str, tuple[float, object]] = {}
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        try:
            request = json.loads(line.decode("utf-8"))
            path = str(request["config"])
            mtime = Path(path).stat().st_mtime
            cached = configs.get(path)
            if cached is None or cached[0] < mtime:
                cached = (mtime, load_config(request["config"]))
                configs[path] = cached
            collector = WindowsCollector(cached[1])
            operation = request["operation"]
            result = collector.baseline() if operation == "baseline" else collector.collect(operation, request["params"])
            output = {"result": result}
        except Exception as exc:
            output = {"error": type(exc).__name__}
        sys.stdout.buffer.write(json.dumps(output, ensure_ascii=False, default=str).encode("utf-8") + b"\n")
        sys.stdout.buffer.flush()


def main() -> None:
    if "--serve" in sys.argv[1:]:
        _serve()
        return
    request = json.load(sys.stdin)
    collector = WindowsCollector(load_config(request["config"]))
    try:
        operation = request["operation"]
        result = collector.baseline() if operation == "baseline" else collector.collect(operation, request["params"])
        output = {"result": result}
    except Exception as exc:
        output = {"error": type(exc).__name__}
    sys.stdout.buffer.write(json.dumps(output, ensure_ascii=False, default=str).encode("utf-8"))


if __name__ == "__main__":
    main()
