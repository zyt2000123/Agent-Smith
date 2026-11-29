"""Regression tests for Round 2 Batch D (Memory, MCP, Core Built-in Tools)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from engine.mcp.client import (
    StdioMCPTransport,
    StreamableHTTPMCPTransport,
    _response_from_sse_stream,
)
from engine.mcp.session_pool import MCPClientSessionPool
from engine.memory import compile as mem_compile
from engine.memory import dream as mem_dream
from engine.memory.maintenance import MemoryMaintenanceService
from engine.memory.policy import load_memory_policy
from engine.memory.user_learner import _detect_code_style, _detect_verbosity
from engine.sandbox import use_output_delta_callback

REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_tool(name: str):
    path = REPO_ROOT / "agents" / "tools" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"round2_batch_d_{name}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ── D1: Memory ──────────────────────────────────────────────────────────────


def test_maintenance_status_no_dead_knowledge_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    with caplog.at_level(logging.WARNING, logger="engine.memory.maintenance"):
        status = MemoryMaintenanceService.maintenance_status(memory_dir)

    assert status["topic_sync"] == "idle"
    assert not any("topic sync" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_compile_context_empty_view_advances_to_scanned_snapshot_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent appends arriving after _load_recent_with_count must not be skipped."""
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    recent = memory_dir / "recent.jsonl"
    project_entry = json.dumps({
        "timestamp": "2026-01-01T00:00:00Z",
        "kind": "work",
        "scope": "project",
        "task": "build",
        "summary": "built project",
    })
    recent.write_text(project_entry + "\n", encoding="utf-8")

    orig_load = mem_compile._load_recent_with_count

    def _load_then_concurrent_append(
        m_dir: Path, *, from_offset: bool = False, offset: int | None = None
    ):
        entries, count = orig_load(m_dir, from_offset=from_offset, offset=offset)
        # Simulate a user-scoped event appended concurrently after the read.
        with open(recent, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "timestamp": "2026-01-01T00:00:01Z",
                "kind": "remember",
                "scope": "user",
                "task": "pref",
                "summary": "user prefers short replies",
            }) + "\n")
        return entries, count

    monkeypatch.setattr(mem_compile, "_load_recent_with_count", _load_then_concurrent_append)

    compiled = await mem_compile.compile_context(memory_dir, llm=None, reviewer=None)  # type: ignore[arg-type]
    assert compiled is False
    # Cursor must be 1 (the snapshot read), NOT 2 (which would skip the concurrent user entry).
    assert mem_compile._read_offset(memory_dir, "context") == 1


def test_build_view_prompt_keeps_policy_prefix_before_timestamp() -> None:
    policy = load_memory_policy()
    prompt = mem_compile._build_view_prompt(
        policy,
        "durable",
        existing="# Durable\n",
        source="- [2026-01-01T00:00] work: built",
    )
    policy_idx = prompt.index("Canonical MemoryPolicy:")
    time_idx = prompt.index("Current time (UTC):")
    assert policy_idx < time_idx


@pytest.mark.asyncio
async def test_run_dream_offloads_compact_snapshots_to_worker_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    main_thread = threading.current_thread()
    called_threads: list[threading.Thread] = []

    def _fake_compact(agent_dir: Path) -> None:
        called_threads.append(threading.current_thread())

    monkeypatch.setattr(mem_dream, "compact_snapshots", _fake_compact)

    report = await mem_dream.run_dream(memory_dir, llm=None)  # type: ignore[arg-type]
    assert report.errors == []
    assert len(called_threads) == 1
    assert called_threads[0] is not main_thread


def test_user_learner_cjk_verbosity_and_code_style() -> None:
    short_zh = "帮我修一下这个报错"
    long_zh = "这是一段非常详细的中文需求描述，包含了完整的上下文背景、约束条件、边界场景和验证步骤。" * 6
    assert _detect_verbosity(short_zh) == "concise"
    assert _detect_verbosity(long_zh) == "detailed"
    assert _detect_code_style("我平时更喜欢函数式编程风格") == "functional style"
    assert _detect_code_style("请给所有函数加上类型注解谢谢") == "type hints"
    assert _detect_code_style("这里适合用面向对象来建模") == "OOP"


# ── D2: MCP ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_session_pool_connects_servers_concurrently_and_cleans_up_on_cancel() -> None:
    started: list[str] = []
    closed: list[str] = []

    class _FakeClient:
        def __init__(self, name: str) -> None:
            self.name = name

        async def close(self) -> None:
            closed.append(self.name)

    async def _slow_connect(config: dict[str, Any]):
        name = config["name"]
        started.append(name)
        await asyncio.sleep(0.12)
        return _FakeClient(name), []

    pool = MCPClientSessionPool(connect_server=_slow_connect)
    configs = [
        {"name": "alpha", "command": ["echo"]},
        {"name": "beta", "command": ["echo"]},
        {"name": "gamma", "command": ["echo"]},
    ]
    t0 = time.monotonic()
    servers = await pool._connect_all(configs)
    elapsed = time.monotonic() - t0

    # Three 0.12s connects in parallel should finish far below 0.30s sequential time.
    assert elapsed < 0.28
    assert [s.client.name for s in servers] == ["alpha", "beta", "gamma"]

    # Now verify cancellation closes any server that already connected.
    gate = asyncio.Event()

    async def _mixed_connect(config: dict[str, Any]):
        name = config["name"]
        if name == "fast":
            return _FakeClient(name), []
        gate.set()
        await asyncio.sleep(10)
        return _FakeClient(name), []

    pool2 = MCPClientSessionPool(connect_server=_mixed_connect)
    task = asyncio.create_task(
        pool2._connect_all([
            {"name": "fast", "command": ["echo"]},
            {"name": "slow", "command": ["echo"]},
        ])
    )
    await gate.wait()
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert "fast" in closed


@pytest.mark.asyncio
async def test_mcp_progress_forwarded_for_stdio_and_sse() -> None:
    chunks: list[tuple[str, str]] = []

    def _capture(stream: str, text: str) -> None:
        chunks.append((stream, text))

    # 1. Stdio transport
    class _FakeStdin:
        def write(self, data: bytes) -> None:
            return None

        async def drain(self) -> None:
            return None

    class _FakeStdout:
        def __init__(self) -> None:
            self._lines = [
                b'{"jsonrpc":"2.0","method":"notifications/progress","params":{"progress":2,"total":5,"message":"Indexing"}}\n',
                b'{"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n',
            ]

        async def readline(self) -> bytes:
            return self._lines.pop(0) if self._lines else b""

    transport = StdioMCPTransport(["fake"])
    transport._process = SimpleNamespace(stdin=_FakeStdin(), stdout=_FakeStdout())
    with use_output_delta_callback(_capture):
        result = await transport.send_request("tools/call", {"name": "index"})
    assert result == {"ok": True}
    assert any("2/5" in text and "Indexing" in text for _, text in chunks)

    # 2. SSE stream
    chunks.clear()

    class _FakeSSEResponse:
        async def aiter_lines(self):
            yield 'data: {"jsonrpc":"2.0","method":"notifications/progress","params":{"progress":50,"total":100,"message":"Halfway"}}'
            yield ""
            yield 'data: {"jsonrpc":"2.0","id":9,"result":{"done":true}}'
            yield ""

    with use_output_delta_callback(_capture):
        msg = await _response_from_sse_stream(_FakeSSEResponse(), 9)
    assert msg["result"] == {"done": True}
    assert any("50/100" in text and "Halfway" in text for _, text in chunks)


@pytest.mark.asyncio
async def test_mcp_sends_notifications_cancelled_on_task_cancel() -> None:
    # 1. Stdio cancel
    written: list[dict] = []

    class _RecordingStdin:
        def write(self, data: bytes) -> None:
            written.append(json.loads(data.decode()))

        async def drain(self) -> None:
            return None

    started = asyncio.Event()

    class _HangingStdout:
        async def readline(self) -> bytes:
            started.set()
            await asyncio.sleep(10)
            return b""

    stdio = StdioMCPTransport(["fake"])
    stdio._process = SimpleNamespace(stdin=_RecordingStdin(), stdout=_HangingStdout())
    task = asyncio.create_task(stdio.send_request("tools/call", {"name": "slow"}))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Cancellation is recoverable: the shared pipe must stay usable.
    assert stdio._framing_broken is False
    assert any(
        msg.get("method") == "notifications/cancelled"
        and msg.get("params", {}).get("requestId") == 1
        for msg in written
    )

    # 2. HTTP cancel
    http_notifications: list[tuple[str, dict]] = []
    http_started = asyncio.Event()

    class _HangingHTTPClient:
        def stream(self, method: str, url: str, **kwargs: Any):
            class _Ctx:
                async def __aenter__(self_inner):
                    http_started.set()
                    await asyncio.sleep(10)

                async def __aexit__(self_inner, *args):
                    return False

            return _Ctx()

    http_transport = StreamableHTTPMCPTransport(
        "https://mcp.example.com/rpc",
        http_client=_HangingHTTPClient(),
    )

    async def _record_notify(method: str, params: dict) -> None:
        http_notifications.append((method, params))

    http_transport.send_notification = _record_notify  # type: ignore[method-assign]
    task2 = asyncio.create_task(http_transport.send_request("tools/call", {"name": "slow"}))
    await http_started.wait()
    task2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task2

    assert http_notifications == [
        ("notifications/cancelled", {"requestId": 1, "reason": "cancelled"})
    ]


# ── D3: Core Built-in Tools ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_read_file_binary_detection_trailing_whitespace_and_total_lines(
    tmp_path: Path,
) -> None:
    read_file = _load_tool("read_file")

    binary = tmp_path / "image.bin"
    binary.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
    bin_result = await read_file.execute(path=str(binary))
    assert bin_result.startswith("Error: binary file detected:")

    text = tmp_path / "doc.md"
    text.write_text("line one  \nline two\t\nline three\n", encoding="utf-8")
    text_result = await read_file.execute(path=str(text), offset=0, limit=2)
    assert "(showing lines 1-2 of 3)" in text_result
    assert "1\tline one  \n" in text_result
    assert "2\tline two\t" in text_result


@pytest.mark.asyncio
async def test_edit_file_preserves_crlf_writes_atomically_and_gives_mismatch_hint(
    tmp_path: Path,
) -> None:
    edit_file = _load_tool("edit_file")

    crlf_file = tmp_path / "win.py"
    crlf_file.write_bytes(b"def greet():\r\n    return 'hello'\r\n")

    # Model passes LF-only old_string/new_string copied from read_file output.
    res = await edit_file.execute(
        path=str(crlf_file),
        old_string="def greet():\n    return 'hello'",
        new_string="def greet():\n    return 'hi'",
    )
    assert res.startswith("OK: edited")
    assert crlf_file.read_bytes() == b"def greet():\r\n    return 'hi'\r\n"
    # No leftover temporary files.
    assert not any(p.name.startswith(".edit_file_") for p in tmp_path.iterdir())

    # Mismatch returns closest-line diagnostic hint.
    miss = await edit_file.execute(
        path=str(crlf_file),
        old_string="def greet_user():\n    return 'hi'",
        new_string="def greet_user():\n    return 'yo'",
    )
    assert miss.startswith("Error: old_string not found")
    assert "Closest matching line(s):" in miss
    assert "L1: def greet():" in miss


@pytest.mark.asyncio
async def test_grep_fixed_strings_and_expanded_excludes(tmp_path: Path) -> None:
    grep_tool = _load_tool("grep")

    src = tmp_path / "app.py"
    src.write_text("value = arr[0] + (foo*bar)\n", encoding="utf-8")
    for ignored_dir in ("target", ".next", ".pytest_cache", ".mypy_cache", ".ruff_cache"):
        d = tmp_path / ignored_dir
        d.mkdir()
        (d / "cached.py").write_text("value = arr[0] + (foo*bar)\n", encoding="utf-8")

    result = await grep_tool.execute(
        pattern="arr[0] + (foo*bar)",
        path=str(tmp_path),
        fixed_strings=True,
    )
    assert "app.py" in result
    for ignored_dir in ("target", ".next", ".pytest_cache", ".mypy_cache", ".ruff_cache"):
        assert ignored_dir not in result


# ── Review-fix regressions ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_mcp_http_timeout_exception_family_sends_cancel() -> None:
    """httpx.TimeoutException does not subclass TimeoutError; it must still cancel."""

    class TimeoutException(Exception):  # mirrors httpx's base class name
        pass

    class ReadTimeout(TimeoutException):
        pass

    class _TimingOutClient:
        def stream(self, method: str, url: str, **kwargs: Any):
            class _Ctx:
                async def __aenter__(self_inner):
                    raise ReadTimeout("read timed out")

                async def __aexit__(self_inner, *args):
                    return False

            return _Ctx()

    sent: list[tuple[str, dict]] = []
    transport = StreamableHTTPMCPTransport(
        "https://mcp.example.com/rpc", http_client=_TimingOutClient()
    )

    async def _record(method: str, params: dict) -> None:
        sent.append((method, params))

    transport.send_notification = _record  # type: ignore[method-assign]
    with pytest.raises(ReadTimeout):
        await transport.send_request("tools/call", {"name": "slow"})
    assert sent == [("notifications/cancelled", {"requestId": 1, "reason": "timeout"})]


@pytest.mark.asyncio
async def test_mcp_stdio_stays_usable_after_cancel_and_skips_late_response() -> None:
    lines: asyncio.Queue[bytes] = asyncio.Queue()

    class _Stdin:
        def write(self, data: bytes) -> None:
            return None

        async def drain(self) -> None:
            return None

    class _Stdout:
        async def readline(self) -> bytes:
            return await lines.get()

    stdio = StdioMCPTransport(["fake"])
    stdio._process = SimpleNamespace(stdin=_Stdin(), stdout=_Stdout())
    first = asyncio.create_task(stdio.send_request("tools/call", {"name": "a"}))
    await asyncio.sleep(0.01)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    # Late response for request 1 arrives, then the real one for request 2.
    lines.put_nowait(b'{"jsonrpc":"2.0","id":1,"result":{"stale":true}}\n')
    lines.put_nowait(b'{"jsonrpc":"2.0","id":2,"result":{"fresh":true}}\n')
    assert await stdio.send_request("tools/call", {"name": "b"}) == {"fresh": True}


@pytest.mark.asyncio
async def test_edit_file_preserves_hardlinks(tmp_path: Path) -> None:
    import os

    edit_file = _load_tool("edit_file")
    original = tmp_path / "a.txt"
    original.write_text("alpha\n", encoding="utf-8")
    linked = tmp_path / "b.txt"
    os.link(original, linked)

    res = await edit_file.execute(path=str(original), old_string="alpha", new_string="beta")
    assert res.startswith("OK: edited")
    assert linked.read_text(encoding="utf-8") == "beta\n"
    assert os.stat(original).st_ino == os.stat(linked).st_ino


def test_closest_match_hint_is_bounded_on_huge_minified_lines() -> None:
    edit_file = _load_tool("edit_file")
    content = ("x" * 1_000_000 + "\n") * 3 + "def target_fn():\n"
    t0 = time.monotonic()
    hint = edit_file._closest_match_hint(content, "def target_func():")
    assert time.monotonic() - t0 < 2.0
    assert "def target_fn():" in hint
