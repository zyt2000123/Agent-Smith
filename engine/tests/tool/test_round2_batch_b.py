"""Regression tests for Round 2 Batch B (Tools, Sandbox, and Hook Wiring)."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

from engine.execution.events import EventType
from engine.execution.hooks.tool.interface import PostToolHook, PreToolHook, StopHook
from engine.execution.hooks.tool.manager import HookRegistry
from engine.execution.orchestration.agent_loop import run_agent_stream
from engine.execution.orchestration.builtin_tools import bind_snapshot_tools
from engine.execution.pipeline.backtrack import FailureLoopGuard
from engine.execution.pipeline.skill_chain import SkillChain, SkillNode
from types import SimpleNamespace
from engine.identity import IdentitySpec, RouteDecision
from engine.llm.contracts import ChatResponse, LLMRequest, ToolCallData
from engine.llm.events import ProviderEvent, ProviderEventType
from engine.safety.tool_guard import FileGuard, ToolGuard
from engine.sandbox import CommandResult, MacOSSeatbeltEnvironment
from engine.sandbox.preflight import check_hardlinks
from engine.skill.loader import SkillBody, SkillMeta
from engine.skill.registry import SkillRegistry
from engine.tool import snapshot as snapshot_mod
from engine.tool import truncation as truncation_mod
from engine.tool.interface import ToolCall, ToolDefinition
from engine.tool.ledger import ToolExecutionLedger
from engine.tool.registry import ToolRegistry
from engine.tool.snapshot import FileSnapshot, get_snapshot, use_snapshot_context

ROOT = Path(__file__).resolve().parents[3]


# ---------------------------------------------------------------------------
# B1: Ledger lifecycle + snapshot deduplication + backup GC + LRU cap
# ---------------------------------------------------------------------------


class _FailingVault:
    def all_entries(self) -> list[Any]:
        return []

    def resolve_arguments(
        self, *args: Any, **kwargs: Any
    ) -> tuple[dict[str, Any], list[tuple[str, str]]]:
        raise ValueError("missing secret vault://missing")


def _ledger_rows(ledger: ToolExecutionLedger, run_id: str) -> list[tuple[str, str]]:
    with sqlite3.connect(ledger.path) as conn:
        return list(
            conn.execute(
                "SELECT call_id, status FROM tool_executions WHERE run_id = ?",
                (run_id,),
            )
        )


@pytest.mark.asyncio
async def test_b1_vault_resolution_error_does_not_leave_wedged_ledger_entry(
    tmp_path: Path,
) -> None:
    ledger = ToolExecutionLedger(tmp_path, "run-b1-vault")
    reg = ToolRegistry()
    reg.bind_vault_store(_FailingVault())
    reg.bind_execution_ledger(ledger)

    async def write_something(content: str) -> str:
        return f"wrote:{content}"

    reg.register(
        "write_note",
        "write note",
        {
            "type": "object",
            "properties": {"content": {"type": "string"}},
            "required": ["content"],
        },
        write_something,
        side_effect="write",
        idempotent=False,
    )

    res = await reg.execute(
        ToolCall(id="tc-vault-1", name="write_note", arguments={"content": "{{vault:MISSING_KEY}}"})
    )

    assert res.is_error is True
    assert "missing secret" in res.content
    # Vault resolution runs BEFORE ledger.begin(), so no wedged running row exists.
    assert _ledger_rows(ledger, "run-b1-vault") == []


@pytest.mark.asyncio
async def test_b1_cancelled_tool_finishes_claimed_ledger_row(tmp_path: Path) -> None:
    ledger = ToolExecutionLedger(tmp_path, "run-b1-cancel")
    reg = ToolRegistry()
    reg.bind_execution_ledger(ledger)
    started = asyncio.Event()

    async def slow_write(path: str) -> str:
        started.set()
        await asyncio.sleep(10)
        return "done"

    reg.register(
        "slow_write",
        "slow write",
        {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
        slow_write,
        side_effect="write",
        idempotent=False,
    )

    async def _run_call() -> None:
        await reg.execute(
            ToolCall(id="tc-cancel-1", name="slow_write", arguments={"path": "a.txt"})
        )

    task = asyncio.create_task(_run_call())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    rows = _ledger_rows(ledger, "run-b1-cancel")
    assert rows == [("tc-cancel-1", "uncertain")]


@pytest.mark.asyncio
async def test_b1_no_duplicate_snapshot_when_registry_context_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import common.config

    monkeypatch.setattr(common.config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(snapshot_mod, "_active_snapshots", snapshot_mod.OrderedDict())

    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / "file.txt"
    target.write_text("v1\n", encoding="utf-8")

    reg = ToolRegistry()
    seen_tracker: list[Any] = []

    async def write_file(path: str, content: str, _snapshot_tracker: Any = None) -> str:
        seen_tracker.append(_snapshot_tracker)
        Path(path).write_text(content, encoding="utf-8")
        return "ok"

    reg.register(
        "write_file",
        "write file",
        {
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
        write_file,
        side_effect="write",
        is_write_tool=True,
        path_args=("path",),
    )
    bind_snapshot_tools(SimpleNamespace(tool_registry=reg), "sess-b1")
    snap = get_snapshot("sess-b1")

    with use_snapshot_context("sess-b1", "run-b1-snap"):
        res = await reg.execute(
            ToolCall(
                id="tc-snap-1",
                name="write_file",
                arguments={"path": str(target), "content": "v2\n"},
            )
        )

    assert res.is_error is False
    # bind_snapshot_tools skips duplicate _snapshot_tracker injection under active context
    assert seen_tracker == [None]
    cps = snap.list_checkpoints()
    assert len(cps) == 1
    assert cps[0]["run_id"] == "run-b1-snap"
    # Only one backup file created (not duplicated)
    backup_files = [p for p in snap._backup_dir.iterdir() if p.name != "checkpoints.json"]
    assert len(backup_files) == 1


def test_b1_snapshot_backup_gc_and_lru_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import common.config

    monkeypatch.setattr(common.config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(snapshot_mod, "_MAX_CHECKPOINTS_PER_SESSION", 2)
    monkeypatch.setattr(snapshot_mod, "_MAX_ACTIVE_SNAPSHOTS", 3)
    monkeypatch.setattr(snapshot_mod, "_active_snapshots", snapshot_mod.OrderedDict())

    ws = tmp_path / "ws"
    ws.mkdir()
    snap = FileSnapshot("sess-gc")

    files = []
    for i in range(3):
        f = ws / f"f{i}.txt"
        f.write_text(f"orig-{i}", encoding="utf-8")
        files.append(f)
        snap.track(str(f), run_id=f"run-{i}")
        f.write_text(f"mod-{i}", encoding="utf-8")

    # Evicting oldest checkpoint (run-0) should have GC'd its unreferenced backup
    backups = [p for p in snap._backup_dir.iterdir() if p.name != "checkpoints.json"]
    assert len(backups) == 2

    # Rewind both remaining checkpoints -> all backups GC'd
    r2 = snap.rewind_run("run-2")
    r1 = snap.rewind_run("run-1")
    assert r2["rewound"] is True
    assert r1["rewound"] is True
    backups_after = [p for p in snap._backup_dir.iterdir() if p.name != "checkpoints.json"]
    assert backups_after == []
    assert files[1].read_text(encoding="utf-8") == "orig-1"
    assert files[2].read_text(encoding="utf-8") == "orig-2"

    # Active snapshot LRU cap evicts oldest session when > 3 sessions
    for i in range(5):
        get_snapshot(f"sess-lru-{i}")
    assert len(snapshot_mod._active_snapshots) == 3
    assert "sess-lru-0" not in snapshot_mod._active_snapshots
    assert "sess-lru-4" in snapshot_mod._active_snapshots


# ---------------------------------------------------------------------------
# B2: Spill files (UUID + head/tail), FileGuard/ToolGuard exemption, shell timeout
# ---------------------------------------------------------------------------


def test_b2_truncation_unique_spill_files_and_head_tail_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(truncation_mod, "_OUTPUT_DIR", tmp_path / "spill")
    payload = "HEAD_MARKER\n" + ("middle line content\n" * 4000) + "TAIL_TRACEBACK_SUMMARY\n"

    out1 = truncation_mod.truncate_output(payload, tool_name="shell")
    out2 = truncation_mod.truncate_output(payload, tool_name="shell")

    assert "HEAD_MARKER" in out1
    assert "TAIL_TRACEBACK_SUMMARY" in out1
    assert "truncated" in out1.lower()

    spill_files = sorted((tmp_path / "spill").glob("tool_shell_*.txt"))
    assert len(spill_files) == 2
    assert spill_files[0].name != spill_files[1].name
    assert spill_files[0].read_text(encoding="utf-8") == payload


def test_b2_file_guard_and_taint_exempt_read_only_spill_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    spill_dir = tmp_path / "tool-output"
    spill_dir.mkdir()
    monkeypatch.setattr(truncation_mod, "_OUTPUT_DIR", spill_dir)

    spill_file = spill_dir / "tool_shell_12345_1_abcdef123456.txt"
    spill_file.write_text("pytest passed 10/10\n", encoding="utf-8")

    fg = FileGuard()
    fg.set_working_directory(ws)

    # Reading spill file is allowed without approval
    read_res = fg.check_path(str(spill_file), writing=False)
    assert read_res.allowed is True

    # Writing spill file is STILL blocked
    write_res = fg.check_path(str(spill_file), writing=True)
    assert write_res.allowed is False
    assert write_res.boundary_block is True

    # Post-execution taint does not mark spill read as outside_workspace
    from engine.safety.taint import SessionTaintStore
    from engine.tool.interface import ToolResult

    reg = ToolRegistry()
    reg.register(
        "read_file",
        "read",
        {"type": "object", "properties": {"path": {"type": "string"}}},
        lambda path: "",
        path_args=("path",),
    )
    taint_store = SessionTaintStore()
    tg = ToolGuard(
        tmp_path / "no_rules.json",
        allowed_dirs=[ws],
        tool_registry=reg.definitions(),
    )
    tg.file_guard.set_working_directory(ws)
    tg.configure_safety(taint_store=taint_store)
    call = ToolCall(id="tc-spill-read", name="read_file", arguments={"path": str(spill_file)})
    tg.record_post_execution(call, ToolResult(call_id="tc-spill-read", content="pytest passed 10/10\n"))
    assert taint_store.is_tainted is False


@pytest.mark.asyncio
async def test_b2_shell_timeout_preserves_partial_stdout_and_stderr() -> None:
    path = ROOT / "agents" / "tools" / "shell.py"
    spec = importlib.util.spec_from_file_location("shell_tool_b2_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    class _TimeoutEnv:
        name = "sandbox"

        async def run_command(self, command: str | None = None, **kwargs: Any) -> CommandResult:
            return CommandResult(
                exit_code=None,
                stdout="passed test_alpha\nrunning test_hang...",
                stderr="WARNING: stalled on lock",
                timed_out=True,
                error="Command timed out after 5s",
            )

    out = await module.execute(
        command="pytest",
        timeout=5,
        environment=_TimeoutEnv(),
    )
    assert "timed out" in out.lower()
    assert "passed test_alpha" in out
    assert "stalled on lock" in out


# ---------------------------------------------------------------------------
# B3: Preflight cache-only hardlinks + macOS Seatbelt scratch TMPDIR
# ---------------------------------------------------------------------------


def test_b3_preflight_allows_cache_only_cross_repo_hardlinks_but_blocks_workspace_and_secrets(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    cache = tmp_path / "cache"
    other_repo = tmp_path / "other_repo"
    for d in (ws, cache, other_repo):
        d.mkdir()

    # Cache-only hardlink shared with another repo's venv: MUST be allowed
    pkg = other_repo / "wheel.py"
    pkg.write_text("print('ok')\n", encoding="utf-8")
    os.link(pkg, cache / "wheel.py")
    assert check_hardlinks((ws,), (), cache_roots=(cache,)) is None

    # Runtime secret hardlinked into cache: MUST STILL be rejected
    secret = tmp_path / "vault.json"
    secret.write_text('{"k":"v"}\n', encoding="utf-8")
    os.link(secret, cache / "secret_copy.bin")
    err = check_hardlinks(
        (ws,), (), cache_roots=(cache,), runtime_secret_paths=(secret,)
    )
    assert err is not None and "runtime secret" in err


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")
@pytest.mark.asyncio
async def test_b3_seatbelt_uses_ephemeral_scratch_tmpdir_outside_workspace(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    env = MacOSSeatbeltEnvironment(workspace=ws)

    result = await env.run_command(
        command='printf "%s" "$TMPDIR" && printf scratch > "$TMPDIR/ephemeral.txt" && /bin/cat "$TMPDIR/ephemeral.txt"',
        cwd=str(ws),
    )
    assert result.exit_code == 0, result.stderr or result.error
    assert result.stdout.endswith("scratch")
    tmpdir_used = Path(result.stdout.removesuffix("scratch"))
    assert tmpdir_used != ws.resolve()
    assert not tmpdir_used.is_relative_to(ws.resolve())
    # Cleaned up automatically after command exits, and workspace stayed spotless
    assert not tmpdir_used.exists()
    assert list(ws.iterdir()) == []


# ---------------------------------------------------------------------------
# B4: Forced skill & pipeline hook wiring + HookRegistry timeout
# ---------------------------------------------------------------------------


class _BlockingPreHook(PreToolHook):
    def __init__(self) -> None:
        self.seen: list[str] = []

    @property
    def id(self) -> str:
        return "block-echo"

    @property
    def priority(self) -> int:
        return 10

    async def check(
        self, tool_name: str, tool_input: dict[str, Any]
    ) -> tuple[bool, str | None]:
        self.seen.append(tool_name)
        return False, "blocked by test hook"


class _SlowPreHook(PreToolHook):
    @property
    def id(self) -> str:
        return "slow-pre"

    @property
    def priority(self) -> int:
        return 10

    async def check(
        self, tool_name: str, tool_input: dict[str, Any]
    ) -> tuple[bool, str | None]:
        await asyncio.sleep(5)
        return True, None


class _SlowPostHook(PostToolHook):
    def __init__(self, *, async_execution: bool) -> None:
        self._async_exec = async_execution

    @property
    def id(self) -> str:
        return f"slow-post-{self._async_exec}"

    @property
    def async_execution(self) -> bool:
        return self._async_exec

    async def check(
        self, tool_name: str, tool_input: dict[str, Any], tool_output: Any
    ) -> list[str]:
        await asyncio.sleep(5)
        return ["should-never-arrive"]


class _SlowStopHook(StopHook):
    @property
    def id(self) -> str:
        return "slow-stop"

    @property
    def async_execution(self) -> bool:
        return True

    async def run(self, session_id: str, session_context: dict[str, Any]) -> None:
        await asyncio.sleep(5)


class _OneToolThenTextLLM:
    def __init__(self) -> None:
        self.calls = 0

    async def chat(self, messages: list[dict[str, Any]], tools: Any = None, **kwargs: Any) -> ChatResponse:
        self.calls += 1
        if self.calls == 1:
            tc = ToolCallData(id="tc-hook-1", name="echo", arguments={"text": "hi"})
            return ChatResponse(text="", tool_calls=[tc], finish_reason="tool_calls")
        return ChatResponse(text="done after block", tool_calls=[], finish_reason="stop")


@pytest.mark.asyncio
async def test_b4_hooks_run_in_forced_skill_and_pipeline_nodes() -> None:
    executed: list[str] = []

    async def echo(text: str) -> str:
        executed.append(text)
        return text

    tools = ToolRegistry()
    tools.register(
        "echo",
        "echo text",
        {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
        echo,
    )

    skills = SkillRegistry()
    skills._skills["demo-skill"] = SkillBody(
        meta=SkillMeta(name="demo-skill", description="demo"),
        content="Run echo.",
    )

    smith_identity = IdentitySpec(
        id="smith",
        name="Smith",
        description="test",
        prompt="",
        enabled_tools=None,
        enabled_skills=None,
        routes=(),
        is_default=True,
    )

    # 1) Forced skill path
    hook_forced = _BlockingPreHook()
    hooks_forced = HookRegistry()
    hooks_forced.register_pre_hook(hook_forced)
    llm_forced = _OneToolThenTextLLM()
    events_forced = [
        e
        async for e in run_agent_stream(
            llm=llm_forced,
            system_prompt="sys",
            user_message="run",
            tool_registry=tools,
            skill_registry=skills,
            route=RouteDecision(identity=smith_identity, route_id="default", pipeline_id=None),
            skill_chain=None,
            guard=FailureLoopGuard(),
            forced_skill="demo-skill",
            hook_registry=hooks_forced,
        )
    ]
    assert hook_forced.seen == ["echo"]
    assert executed == []
    assert any(
        e.type is EventType.TOOL_CALL_RESULT and "blocked by test hook" in str(e.data)
        for e in events_forced
    )

    # 2) Pipeline node path
    class _PassGate:
        async def check(self, output: str, context: dict) -> dict:
            return {"verdict": "pass", "reason": "ok"}

    hook_pipe = _BlockingPreHook()
    hooks_pipe = HookRegistry()
    hooks_pipe.register_pre_hook(hook_pipe)
    llm_pipe = _OneToolThenTextLLM()
    chain = SkillChain(nodes=[SkillNode(skill_name="demo-skill", gate=_PassGate())])
    events_pipe = [
        e
        async for e in run_agent_stream(
            llm=llm_pipe,
            system_prompt="sys",
            user_message="run pipeline",
            tool_registry=tools,
            skill_registry=skills,
            route=RouteDecision(identity=smith_identity, route_id="demo", pipeline_id="demo"),
            skill_chain=chain,
            guard=FailureLoopGuard(),
            hook_registry=hooks_pipe,
        )
    ]
    assert hook_pipe.seen == ["echo"]
    assert executed == []
    assert any(
        e.type is EventType.TOOL_CALL_RESULT and "blocked by test hook" in str(e.data)
        for e in events_pipe
    )


@pytest.mark.asyncio
async def test_b4_hook_registry_enforces_timeouts() -> None:
    hooks = HookRegistry(timeout_seconds=0.05)
    hooks.register_pre_hook(_SlowPreHook())
    hooks.register_post_hook(_SlowPostHook(async_execution=False))
    hooks.register_post_hook(_SlowPostHook(async_execution=True))
    hooks.register_stop_hook(_SlowStopHook())

    allowed, reason = await hooks.run_pre_hooks("echo", {})
    assert allowed is True
    assert reason is None

    warnings = await hooks.run_post_hooks("echo", {}, "ok")
    assert warnings == []

    await hooks.run_stop_hooks("sess-1", {})


def test_tool_output_spill_exemption_rejects_arbitrary_names_and_subdirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adversarial review fix B-1: only direct top-level tool_*.txt files get the spill exemption."""
    from engine.safety.tool_guard import _is_tool_output_spill_path
    from engine.tool import truncation as trunc

    spill_dir = tmp_path / "tool-output"
    spill_dir.mkdir()
    monkeypatch.setattr(trunc, "_OUTPUT_DIR", spill_dir)

    valid = spill_dir / "tool_shell_123_456_abcdef123456.txt"
    valid.write_text("ok", encoding="utf-8")
    assert _is_tool_output_spill_path(valid.resolve(), valid) is True

    arbitrary = spill_dir / "notes.txt"
    arbitrary.write_text("no", encoding="utf-8")
    assert _is_tool_output_spill_path(arbitrary.resolve(), arbitrary) is False

    nested = spill_dir / "sub" / "tool_shell_1_2_abc.txt"
    nested.parent.mkdir()
    nested.write_text("no", encoding="utf-8")
    assert _is_tool_output_spill_path(nested.resolve(), nested) is False
