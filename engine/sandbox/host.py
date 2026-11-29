"""Host-process execution backend shared by sandbox adapters.

This is deliberately the only module that owns subprocess lifecycle
management.  A sandbox adapter transforms a command into a constrained
process invocation, then delegates here for cancellation, timeout, output
limits, and cleanup.
"""

from __future__ import annotations

import asyncio
import os
import signal
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

OutputDeltaCallback = Callable[[str, str], None]

_OUTPUT_DELTA_CALLBACK: ContextVar[OutputDeltaCallback | None] = ContextVar(
    "agent_smith_sandbox_output_delta",
    default=None,
)


@contextmanager
def use_output_delta_callback(callback: OutputDeltaCallback | None) -> Iterator[None]:
    """Bind an incremental stdout/stderr chunk callback for commands in this task."""
    token = _OUTPUT_DELTA_CALLBACK.set(callback)
    try:
        yield
    finally:
        _OUTPUT_DELTA_CALLBACK.reset(token)


def get_output_delta_callback() -> OutputDeltaCallback | None:
    """Return the active incremental output callback for the current task, if any."""
    return _OUTPUT_DELTA_CALLBACK.get()

_OFFLINE_ERROR_RE = re.compile(
    r"(?i)("
    r"network is unreachable"
    r"|enetunreach"
    r"|eai_again"
    r"|temporary failure in name resolution"
    r"|name or service not known"
    r"|nodename nor servname provided"
    r"|could not resolve host"
    r"|failed to establish a new connection"
    r"|connecterror"
    r"|failed to download"
    r"|offline mode"
    r")"
)
_EPERM_NETWORK_CONTEXT_RE = re.compile(
    r"(?i)\b(connect|socket|http|https|curl|fetch|resolve|dns|tcp|udp|ssl|tls)\b"
)


def detect_network_denied_hint(stdout: str, stderr: str) -> bool:
    """Heuristically detect failures likely caused by loopback-only sandboxing."""
    combined = f"{stderr}\n{stdout}"
    if _OFFLINE_ERROR_RE.search(combined):
        return True
    if "operation not permitted" in combined.lower() and _EPERM_NETWORK_CONTEXT_RE.search(
        combined
    ):
        return True
    return False

MAX_OUTPUT = 10 * 1024
# Retained output is split head/tail rather than head-only: a test runner puts
# collection errors at the top but its failure summary and verdict at the very
# bottom, and a head-only cap dropped exactly the evidence the TDD and review
# gates ask for.  The stream is consumed incrementally, so what is not retained
# here is unrecoverable — there is no later disk sink to fall back on.
_GAP_MARKER = b"\n... (middle truncated) ...\n"
_HEAD_BYTES = (MAX_OUTPUT - len(_GAP_MARKER)) // 2
_TAIL_BYTES = MAX_OUTPUT - len(_GAP_MARKER) - _HEAD_BYTES
_STREAM_CHUNK_SIZE = 4096
_OUTPUT_DRAIN_TIMEOUT = 1.0
_TERMINATION_GRACE_SECONDS = 1.0


@dataclass
class CommandResult:
    """Outcome of one command executed by an execution backend."""

    exit_code: int | None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    error: str | None = None
    # The command ran and exit_code/stdout/stderr are real, but a detached
    # process kept the pipes open so reading was abandoned.  Deliberately not
    # folded into ``error``: callers treat that as "the command failed" and
    # discard the exit code and output along with it.
    output_incomplete: bool = False
    # Sandbox/network observability metadata (excluded from equality so
    # callers comparing core execution results remain backwards-compatible).
    network_used: bool = field(default=False, compare=False)
    sandbox_backend: str = field(default="host", compare=False)
    network_denied_hint: bool = field(default=False, compare=False)


@runtime_checkable
class ExecutionEnvironment(Protocol):
    """Boundary through which tools turn commands into OS processes."""

    name: str

    async def run_command(
        self,
        command: str | None = None,
        *,
        argv: list[str] | None = None,
        cwd: str | None = None,
        timeout_seconds: float = 30.0,
        env: dict[str, str] | None = None,
        network: bool = False,
    ) -> CommandResult: ...


@dataclass
class _StreamBuffer:
    """Live view of one stream, readable after its reader task is abandoned.

    Tracks retained bytes and the real byte count separately: the abandoned-drain
    path needs the true total, or ``_format_stream`` silently omits its
    "truncated, N bytes total" note precisely when output *was* dropped.
    """

    chunks: list[bytes] = field(default_factory=list)
    tail: bytearray = field(default_factory=bytearray)
    head: int = 0
    total: int = 0

    def add(self, chunk: bytes) -> None:
        self.total += len(chunk)
        room = _HEAD_BYTES - self.head
        if room > 0:
            self.chunks.append(chunk[:room])
            self.head += min(len(chunk), room)
            chunk = chunk[room:]
            if not chunk:
                return
        self.tail += chunk
        if len(self.tail) > _TAIL_BYTES:
            del self.tail[:-_TAIL_BYTES]

    def value(self) -> tuple[bytes, int]:
        head = b"".join(self.chunks)
        if not self.tail:
            return head, self.total
        # Only mark a gap when bytes were actually dropped: output that merely
        # spilled past the head budget is still contiguous.
        dropped = self.total - self.head - len(self.tail)
        joiner = _GAP_MARKER if dropped > 0 else b""
        return head + joiner + bytes(self.tail), self.total


async def _read_limited(
    stream: asyncio.StreamReader,
    buffer: _StreamBuffer | None = None,
    *,
    stream_name: str = "stdout",
    on_chunk: OutputDeltaCallback | None = None,
) -> tuple[bytes, int]:
    """Read a stream to EOF, retaining at most ``MAX_OUTPUT`` bytes.

    Retention keeps the head and the tail; the middle is what gets dropped.

    ``buffer`` accumulates as data arrives, so a caller forced to abandon this
    task on timeout can still recover what was read and how much was produced.
    """
    sink = buffer if buffer is not None else _StreamBuffer()
    while chunk := await stream.read(_STREAM_CHUNK_SIZE):
        sink.add(chunk)
        if on_chunk is not None:
            try:
                on_chunk(stream_name, chunk.decode("utf-8", errors="replace"))
            except Exception:
                pass
    return sink.value()


def _format_stream(data: bytes, total: int) -> str:
    text = data.decode("utf-8", errors="replace")
    return text if total <= len(data) else f"{text}\n... (truncated, {total} bytes total)"


def _signal_process_group(proc: asyncio.subprocess.Process, sig: int) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, sig)
        elif sig == signal.SIGKILL:
            proc.kill()
        else:
            proc.terminate()
    except ProcessLookupError:
        pass


async def _stop_process_group(proc: asyncio.subprocess.Process) -> None:
    _signal_process_group(proc, signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), timeout=_TERMINATION_GRACE_SECONDS)
    except asyncio.TimeoutError:
        _signal_process_group(proc, signal.SIGKILL)
        await proc.wait()


async def _drain_streams(
    proc: asyncio.subprocess.Process,
    stdout_task: asyncio.Task[tuple[bytes, int]],
    stderr_task: asyncio.Task[tuple[bytes, int]],
    stdout_buffer: _StreamBuffer | None = None,
    stderr_buffer: _StreamBuffer | None = None,
) -> tuple[tuple[bytes, int], tuple[bytes, int], bool]:
    """Drain both streams, giving up rather than waiting on a stalled pipe.

    Returns ``(stdout, stderr, complete)``.  The final wait used to be unbounded,
    which hung forever whenever the command spawned a grandchild that called
    ``setsid()`` and inherited the pipes: ``killpg`` cannot reach it, so EOF never
    arrives.  Because the shell tool is declared ``concurrency: "serial"``, that
    left its lock held and every later shell call queued behind it.
    """
    drain_task = asyncio.gather(stdout_task, stderr_task)
    try:
        stdout, stderr = await asyncio.wait_for(
            asyncio.shield(drain_task), _OUTPUT_DRAIN_TIMEOUT
        )
        return stdout, stderr, True
    except asyncio.TimeoutError:
        _signal_process_group(proc, signal.SIGTERM)
        try:
            stdout, stderr = await asyncio.wait_for(
                asyncio.shield(drain_task), _TERMINATION_GRACE_SECONDS
            )
            return stdout, stderr, True
        except asyncio.TimeoutError:
            _signal_process_group(proc, signal.SIGKILL)
            try:
                stdout, stderr = await asyncio.wait_for(
                    asyncio.shield(drain_task), _TERMINATION_GRACE_SECONDS
                )
                return stdout, stderr, True
            except asyncio.TimeoutError:
                # A detached grandchild still holds the pipes.  Abandon the read
                # and surface what we have; blocking here is what wedged the tool.
                await _cancel_stream_tasks(stdout_task, stderr_task)
                empty = _StreamBuffer()
                return (
                    (stdout_buffer or empty).value(),
                    (stderr_buffer or empty).value(),
                    False,
                )


async def _cancel_stream_tasks(
    stdout_task: asyncio.Task[tuple[bytes, int]] | None,
    stderr_task: asyncio.Task[tuple[bytes, int]] | None,
) -> None:
    tasks = [task for task in (stdout_task, stderr_task) if task is not None]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


class LocalExecutionEnvironment:
    """Explicit host backend, with hardened process handling but no isolation."""

    name = "host"
    backend_id = "host"

    async def run_command(
        self,
        command: str | None = None,
        *,
        argv: list[str] | None = None,
        cwd: str | None = None,
        timeout_seconds: float = 30.0,
        env: dict[str, str] | None = None,
        network: bool = False,
    ) -> CommandResult:
        if (command is None) == (argv is None):
            return CommandResult(exit_code=None, error="exactly one of command or argv is required")

        proc: asyncio.subprocess.Process | None = None
        stdout_task: asyncio.Task[tuple[bytes, int]] | None = None
        stderr_task: asyncio.Task[tuple[bytes, int]] | None = None
        # Live buffers, so output already read survives an abandoned drain.
        stdout_buffer = _StreamBuffer()
        stderr_buffer = _StreamBuffer()
        try:
            options: dict[str, object] = {
                "stdout": asyncio.subprocess.PIPE,
                "stderr": asyncio.subprocess.PIPE,
                "cwd": cwd,
                "env": env,
            }
            if os.name == "posix":
                options["start_new_session"] = True
            if command is not None:
                proc = await asyncio.create_subprocess_shell(command, **options)
            else:
                assert argv is not None
                proc = await asyncio.create_subprocess_exec(*argv, **options)
            assert proc.stdout is not None and proc.stderr is not None
            on_delta = _OUTPUT_DELTA_CALLBACK.get()
            stdout_task = asyncio.create_task(
                _read_limited(proc.stdout, stdout_buffer, stream_name="stdout", on_chunk=on_delta)
            )
            stderr_task = asyncio.create_task(
                _read_limited(proc.stderr, stderr_buffer, stream_name="stderr", on_chunk=on_delta)
            )
            await asyncio.wait_for(proc.wait(), timeout=timeout_seconds)
        except FileNotFoundError:
            binary = argv[0] if argv else str(command)
            return CommandResult(exit_code=None, error=f"{binary} is not installed or not in PATH")
        except asyncio.TimeoutError:
            if proc is not None:
                await _stop_process_group(proc)
            await _cancel_stream_tasks(stdout_task, stderr_task)
            # The process was reaped by _stop_process_group, so returncode is
            # real (the signal that killed it, or its own exit code).  Surface
            # whatever output was read before cancellation, mirroring the
            # abandoned-drain path, instead of dropping it.
            stdout, stdout_total = stdout_buffer.value()
            stderr, stderr_total = stderr_buffer.value()
            return CommandResult(
                exit_code=proc.returncode if proc is not None else None,
                stdout=_format_stream(stdout, stdout_total) if stdout else "",
                stderr=_format_stream(stderr, stderr_total) if stderr else "",
                timed_out=True,
            )
        except asyncio.CancelledError:
            if proc is not None and proc.returncode is None:
                await _stop_process_group(proc)
            await _cancel_stream_tasks(stdout_task, stderr_task)
            raise
        except Exception as exc:
            if proc is not None and proc.returncode is None:
                await _stop_process_group(proc)
            await _cancel_stream_tasks(stdout_task, stderr_task)
            return CommandResult(exit_code=None, error=str(exc))

        assert proc is not None and stdout_task is not None and stderr_task is not None
        (stdout, stdout_total), (stderr, stderr_total), drained = await _drain_streams(
            proc, stdout_task, stderr_task, stdout_buffer, stderr_buffer
        )
        return CommandResult(
            exit_code=proc.returncode,
            stdout=_format_stream(stdout, stdout_total) if stdout else "",
            stderr=_format_stream(stderr, stderr_total) if stderr else "",
            output_incomplete=not drained,
            network_used=True,
            sandbox_backend="host",
        )
