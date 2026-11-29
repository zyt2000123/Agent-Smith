"""Regression tests for Round 2 Batch C (Context Fitting, ReAct Resilience, Pipeline & SubAgent)."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from engine.context.action_ledger import DroppedActionLedger
from engine.context.budget import (
    CONTEXT_COMPACTION_TRIGGER,
    context_budget_for,
    estimate_messages_tokens,
    estimate_tool_schema_tokens,
)
from engine.context.compression import (
    STEERING_USER_NOTE_PREFIX,
    compact_active_turn_rounds,
    trim_conversation_for_context_limit,
)
from engine.context.fitting import ContextFitStatus, fit_request, measure_request
from engine.context.summary import _summary_request
from engine.execution.events import EventType
from engine.execution.pipeline.backtrack import FailureLoopGuard
from engine.execution.pipeline.checkpoint import SessionCheckpoint, SessionStateManager
from engine.execution.pipeline.gate import GateResult, _MAX_GATE_OUTPUT_CHARS
from engine.execution.pipeline.pipeline import run_pipeline
from engine.execution.pipeline.pipeline_context import CTX_NODE_EVIDENCE
from engine.execution.pipeline.skill_chain import SkillChain, SkillNode
from engine.execution.react.react_helpers import _ProviderResponseAccumulator
from engine.execution.react.react_loop import react_event_loop
from engine.execution.steering import SteeringInbox, use_steering_inbox
from engine.execution.subagent.runner import _capture_worktree_diff, _run_git
from engine.execution.task_budget import TaskBudget, TaskBudgetLimits
from engine.llm.contracts import (
    ChatResponse,
    LLMResponseError,
    ModelLimits,
    ToolCallData,
)
from engine.llm.events import ProviderEvent, ProviderEventType
from engine.skill.loader import SkillBody, SkillMeta
from engine.skill.registry import SkillRegistry
from engine.tool.registry import ToolRegistry


# ---------------------------------------------------------------------------
# C1: Declared window budget, tool_calls preservation, protocol tokens, active-turn compaction
# ---------------------------------------------------------------------------


def test_c1_declared_200k_window_not_artificially_capped_to_128k() -> None:
    declared = context_budget_for(
        ModelLimits(
            context_window=200_000,
            context_window_declared=True,
            max_output_tokens=16_384,
            max_output_tokens_declared=True,
        )
    )
    assert declared.effective_context_window == 200_000
    assert declared.safe_input_budget > 128_000

    undeclared = context_budget_for(
        ModelLimits(
            context_window=256_000,
            context_window_declared=False,
            max_output_tokens=16_384,
            max_output_tokens_declared=False,
        )
    )
    assert undeclared.effective_context_window == CONTEXT_COMPACTION_TRIGGER


def test_c1_summary_and_trim_preserve_tool_calls_with_non_empty_assistant_text() -> None:
    history = [
        {"role": "user", "content": "check config"},
        {
            "role": "assistant",
            "content": "Let me inspect config.yaml first.",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"config.yaml"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "port: 8000"},
    ]
    summary_msgs, _ = _summary_request(history)
    transcript = "\n".join(str(m.get("content", "")) for m in summary_msgs)
    assert "Let me inspect config.yaml first." in transcript
    assert "read_file" in transcript
    assert "config.yaml" in transcript

    convo = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "earlier filler " + ("z" * 1200)},
        *history,
        {"role": "user", "content": "now summarize"},
    ]
    trimmed = trim_conversation_for_context_limit(convo, token_budget=260)
    recovered_text = "\n".join(str(m.get("content", "")) for m in trimmed)
    assert "read_file" in recovered_text
    assert "Let me inspect config.yaml first." in recovered_text


def test_c1_protocol_tokens_not_double_counted() -> None:
    class _LLM:
        context_window = 100_000
        max_output_tokens = 4096

    msgs = [{"role": "user", "content": f"msg {i}"} for i in range(25)]
    tools = [
        {
            "type": "function",
            "function": {"name": f"tool_{i}", "description": "d", "parameters": {"type": "object"}},
        }
        for i in range(15)
    ]
    receipt = measure_request(msgs, tools, _LLM())
    assert receipt.protocol_tokens == 32
    assert receipt.estimated_input_tokens == (
        estimate_messages_tokens(msgs) + estimate_tool_schema_tokens(tools) + 32
    )


@pytest.mark.asyncio
async def test_c1_active_turn_round_compaction_recovers_long_tool_session() -> None:
    class _SmallWindowLLM:
        context_window = 4_000
        max_output_tokens = 512

        async def chat(self, messages, tools=None, **kwargs):
            return ChatResponse(text="should not summarize")

    # Build a single active turn with 8 large tool rounds + a mid-turn steering note
    convo: list[dict[str, Any]] = [
        {"role": "system", "content": "You are Smith."},
        {"role": "user", "content": "Refactor the payment module carefully."},
    ]
    for i in range(8):
        convo.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"tc_{i}",
                        "type": "function",
                        "function": {
                            "name": "edit_file" if i == 1 else "read_file",
                            "arguments": json.dumps({"path": f"src/file_{i}.py"}),
                        },
                    }
                ],
            }
        )
        convo.append(
            {
                "role": "tool",
                "tool_call_id": f"tc_{i}",
                "content": f"result {i}: " + ("a" * 1600),
            }
        )
        if i == 2:
            convo.append(
                {
                    "role": "user",
                    "content": f"{STEERING_USER_NOTE_PREFIX}1. Do not break billing webhooks.",
                }
            )

    ledger = DroppedActionLedger()
    fit = await fit_request(
        convo,
        None,
        _SmallWindowLLM(),
        allow_model_compaction=False,
        ledger=ledger,
    )
    assert fit.fits is True
    assert "active_turn_rounds_compacted" in fit.actions
    rendered = "\n".join(str(m.get("content", "")) for m in fit.messages)
    assert "Refactor the payment module carefully." in rendered
    assert "Do not break billing webhooks." in rendered
    # Verify every surviving tool message still has its matching assistant tool_call
    declared_ids = {
        tc["id"]
        for m in fit.messages
        if m.get("role") == "assistant"
        for tc in (m.get("tool_calls") or [])
    }
    for m in fit.messages:
        if m.get("role") == "tool":
            assert m["tool_call_id"] in declared_ids

    # Single oversized user turn still returns UNFIT_REQUEST untouched
    oversized_single = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "x" * 20_000},
    ]
    compacted, changed = compact_active_turn_rounds(oversized_single, token_budget=500)
    assert changed is False
    assert compacted is oversized_single


# ---------------------------------------------------------------------------
# C2: Malformed tool-call JSON recovery, wall-clock tool budget, oscillating errors, steering skip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c2_malformed_tool_call_json_becomes_recoverable_tool_error() -> None:
    acc = _ProviderResponseAccumulator()
    acc.add(
        ProviderEvent(
            ProviderEventType.FUNCTION_CALL_ARGUMENTS_DELTA,
            {"index": 0, "id": "tc_bad", "name": "read_file", "arguments_delta": '{"path": "a.py"'},
        )
    )
    acc.add(ProviderEvent(ProviderEventType.RESPONSE_COMPLETED, {"finish_reason": "tool_calls"}))
    resp = acc.build()
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].malformed_error is not None
    assert "Malformed JSON" in resp.tool_calls[0].malformed_error

    # Run through react_event_loop: turn 1 emits malformed JSON, turn 2 recovers with valid text
    class _StreamingRecoveryLLM:
        stream = True

        def __init__(self) -> None:
            self.calls: list[list[dict]] = []

        async def chat_events(self, messages, tools=None, **kwargs):
            self.calls.append([dict(m) for m in messages])
            if len(self.calls) == 1:
                yield ProviderEvent(
                    ProviderEventType.FUNCTION_CALL_ARGUMENTS_DELTA,
                    {"index": 0, "id": "tc_bad", "name": "echo", "arguments_delta": "{broken json"},
                )
                yield ProviderEvent(
                    ProviderEventType.RESPONSE_COMPLETED, {"finish_reason": "tool_calls"}
                )
            else:
                yield ProviderEvent(
                    ProviderEventType.OUTPUT_TEXT_DELTA, {"delta": "Recovered after fixing JSON."}
                )
                yield ProviderEvent(ProviderEventType.RESPONSE_COMPLETED, {"finish_reason": "stop"})

    reg = ToolRegistry()
    reg.register(
        "echo",
        "echo",
        {"type": "object", "properties": {"text": {"type": "string"}}},
        lambda text="": text,
    )
    llm = _StreamingRecoveryLLM()
    events = [
        ev
        async for ev in react_event_loop(
            llm,
            [{"role": "user", "content": "say hi"}],
            reg,
        )
    ]
    tool_results = [ev for ev in events if ev.type is EventType.TOOL_CALL_RESULT]
    assert len(tool_results) == 1
    assert tool_results[0].data["error"] is True
    assert tool_results[0].data["error_kind"] == "invalid_arguments"
    texts = "".join(ev.data.get("text", "") for ev in events if ev.type is EventType.TEXT_DELTA)
    assert "Recovered after fixing JSON." in texts


@pytest.mark.asyncio
async def test_c2_wall_clock_budget_enforced_during_serial_tool_and_read_batch() -> None:
    async def slow_write(x: str = "") -> str:
        await asyncio.sleep(2.0)
        return "done"

    async def slow_read(x: str = "") -> str:
        await asyncio.sleep(2.0)
        return "read"

    reg = ToolRegistry()
    reg.register(
        "slow_write",
        "write",
        {"type": "object", "properties": {"x": {"type": "string"}}},
        slow_write,
        permission_level="write",
        side_effect="write",
        concurrency="serial",
    )
    reg.register(
        "slow_read",
        "read",
        {"type": "object", "properties": {"x": {"type": "string"}}},
        slow_read,
        permission_level="read",
        side_effect="none",
        concurrency="safe",
    )

    class _OneCallLLM:
        def __init__(self, calls: list[ToolCallData]) -> None:
            self._calls = calls

        async def chat(self, messages, tools=None, **kwargs):
            return ChatResponse(text="", tool_calls=self._calls, finish_reason="tool_calls")

    # 1) Serial write tool interrupted by wall-clock budget
    budget1 = TaskBudget(TaskBudgetLimits(max_wall_seconds=0.12))
    events1 = [
        ev
        async for ev in react_event_loop(
            _OneCallLLM([ToolCallData(id="w1", name="slow_write", arguments={"x": "1"})]),
            [{"role": "user", "content": "run slow write"}],
            reg,
            task_budget=budget1,
        )
    ]
    assert budget1.exhausted is True
    assert any(
        ev.type is EventType.INCOMPLETE and "wall" in str(ev.data.get("reason", ""))
        for ev in events1
    )

    # 2) Parallel read batch interrupted by wall-clock budget
    budget2 = TaskBudget(TaskBudgetLimits(max_wall_seconds=0.12))
    events2 = [
        ev
        async for ev in react_event_loop(
            _OneCallLLM(
                [
                    ToolCallData(id="r1", name="slow_read", arguments={"x": "1"}),
                    ToolCallData(id="r2", name="slow_read", arguments={"x": "2"}),
                ]
            ),
            [{"role": "user", "content": "run slow reads"}],
            reg,
            task_budget=budget2,
        )
    ]
    assert budget2.exhausted is True
    assert any(
        ev.type is EventType.INCOMPLETE and "wall" in str(ev.data.get("reason", ""))
        for ev in events2
    )


@pytest.mark.asyncio
async def test_c2_sliding_window_catches_oscillating_read_edit_error_loop() -> None:
    reg = ToolRegistry()
    reg.register(
        "read_item",
        "read",
        {"type": "object", "properties": {}},
        lambda: "file contents",
        permission_level="read",
        side_effect="none",
        concurrency="safe",
    )
    reg.register(
        "edit_item",
        "edit",
        {"type": "object", "properties": {}},
        lambda: (_ for _ in ()).throw(RuntimeError("old_string not found")),
        permission_level="write",
        side_effect="write",
        concurrency="serial",
    )

    class _OscillatingLLM:
        def __init__(self) -> None:
            self.turn = 0

        async def chat(self, messages, tools=None, **kwargs):
            self.turn += 1
            if self.turn % 2 == 1:
                return ChatResponse(
                    tool_calls=[ToolCallData(id=f"r{self.turn}", name="read_item", arguments={})]
                )
            return ChatResponse(
                tool_calls=[ToolCallData(id=f"e{self.turn}", name="edit_item", arguments={})]
            )

    llm = _OscillatingLLM()
    events = [
        ev
        async for ev in react_event_loop(
            llm,
            [{"role": "user", "content": "edit the file"}],
            reg,
            max_iters=20,
        )
    ]
    assert any(
        ev.type is EventType.INCOMPLETE and ev.data.get("reason") == "identical_tool_error_loop"
        for ev in events
    )
    # 6 oscillating read(ok) -> edit(same error) pairs trip the circuit breaker
    assert llm.turn == 12


@pytest.mark.asyncio
async def test_c2_mid_turn_steering_skips_remaining_queued_tool_calls() -> None:
    inbox = SteeringInbox()
    executed: list[str] = []

    async def write_step(step: str) -> str:
        executed.append(step)
        if step == "first":
            inbox.push("Stop! Skip the second write and answer immediately.")
        return f"wrote {step}"

    reg = ToolRegistry()
    reg.register(
        "write_step",
        "write step",
        {"type": "object", "properties": {"step": {"type": "string"}}, "required": ["step"]},
        write_step,
        permission_level="write",
        side_effect="write",
        concurrency="serial",
    )

    class _TwoWriteThenDoneLLM:
        def __init__(self) -> None:
            self.calls: list[list[dict]] = []

        async def chat(self, messages, tools=None, **kwargs):
            self.calls.append([dict(m) for m in messages])
            if len(self.calls) == 1:
                return ChatResponse(
                    tool_calls=[
                        ToolCallData(id="tc1", name="write_step", arguments={"step": "first"}),
                        ToolCallData(id="tc2", name="write_step", arguments={"step": "second"}),
                    ]
                )
            return ChatResponse(text="Honored steering and skipped second write.")

    llm = _TwoWriteThenDoneLLM()
    with use_steering_inbox(inbox):
        events = [
            ev
            async for ev in react_event_loop(
                llm,
                [{"role": "user", "content": "do two writes"}],
                reg,
            )
        ]

    assert executed == ["first"]
    second_turn_msgs = llm.calls[1]
    tc2_results = [m for m in second_turn_msgs if m.get("tool_call_id") == "tc2"]
    assert len(tc2_results) == 1
    assert "superseded by user steering" in tc2_results[0]["content"]
    assert any(ev.type is EventType.STEERING_APPLIED for ev in events)


# ---------------------------------------------------------------------------
# C3: Gate evidence, soft skill retry, checkpoint steer/outage preservation, worktree diff/cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c3_gate_receives_node_evidence_and_soft_retry_keeps_skill_before_fallback() -> None:
    assert _MAX_GATE_OUTPUT_CHARS >= 6000
    seen_evidence: list[list[dict]] = []
    seen_system_prompts: list[str] = []

    class _EvidenceCheckingRetryGate:
        def __init__(self) -> None:
            self.calls = 0

        async def check(self, output: str, context: dict) -> GateResult:
            self.calls += 1
            seen_evidence.append(list(context.get(CTX_NODE_EVIDENCE) or []))
            if self.calls == 1:
                return GateResult("retry", "needs more detail", retry_hint="Include file summary.")
            return GateResult("pass", "good")

    class _SkillRunLLM:
        def __init__(self) -> None:
            self.step = 0

        async def chat(self, messages, tools=None, **kwargs):
            self.step += 1
            sys_text = "\n".join(str(m.get("content", "")) for m in messages if m.get("role") == "system")
            seen_system_prompts.append(sys_text)
            if self.step == 1:
                return ChatResponse(
                    tool_calls=[ToolCallData(id="c1", name="probe", arguments={})]
                )
            if self.step == 2:
                return ChatResponse(text="first draft")
            return ChatResponse(text="revised draft with file summary")

    reg = ToolRegistry()
    reg.register(
        "probe",
        "probe",
        {"type": "object", "properties": {}},
        lambda: "probe ok",
        permission_level="read",
        side_effect="none",
        concurrency="safe",
    )
    skills = SkillRegistry()
    skills._skills["demo"] = SkillBody(
        meta=SkillMeta(name="demo", description="demo skill"),
        content="UNIQUE_SKILL_METHODOLOGY_MARKER",
    )

    gate = _EvidenceCheckingRetryGate()
    chain = SkillChain([SkillNode("demo", gate)])
    ctx: dict[str, Any] = {"user_message": "run demo"}
    events = [
        ev
        async for ev in run_pipeline(
            chain=chain,
            llm=_SkillRunLLM(),
            user_message="run demo",
            base_messages=[{"role": "system", "content": "base"}, {"role": "user", "content": "run demo"}],
            tool_registry=reg,
            skill_registry=skills,
            tool_guard=None,
            guard=FailureLoopGuard(),
            max_react_iters=5,
            context=ctx,
        )
    ]

    assert gate.calls == 2
    # Gate saw tool execution evidence from attempt 1
    assert len(seen_evidence[0]) == 1
    assert seen_evidence[0][0]["tool"] == "probe"
    # CTX_NODE_EVIDENCE was cleaned up after gate evaluation
    assert CTX_NODE_EVIDENCE not in ctx
    # Attempt 2 still ran with the skill's own SKILL.md (not bare ReAct fallback) + retry hint
    assert "UNIQUE_SKILL_METHODOLOGY_MARKER" in seen_system_prompts[-1]
    assert "Pipeline Node React Fallback" not in seen_system_prompts[-1]
    assert "Include file summary." in seen_system_prompts[-1]
    assert any(ev.type is EventType.TEXT_DELTA and "revised draft" in str(ev.data.get("text")) for ev in events)


@pytest.mark.asyncio
async def test_c3_checkpoint_persists_accumulated_steers_and_survives_llm_outage(
    tmp_path: Path,
) -> None:
    inbox = SteeringInbox()
    inbox.push("Always use dataclasses.")

    class _PassGate:
        async def check(self, output: str, context: dict) -> GateResult:
            return GateResult("pass", "ok")

    class _Node1PassNode2OutageLLM:
        def __init__(self) -> None:
            self.calls = 0

        async def chat(self, messages, tools=None, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return ChatResponse(text="node 1 output")
            raise LLMResponseError("503 upstream overloaded")

    reg = ToolRegistry()
    skills = SkillRegistry()
    skills._skills["step1"] = SkillBody(meta=SkillMeta(name="step1", description="s1"), content="step1")
    skills._skills["step2"] = SkillBody(meta=SkillMeta(name="step2", description="s2"), content="step2")

    chain = SkillChain([SkillNode("step1", _PassGate()), SkillNode("step2", _PassGate())])
    ctx: dict[str, Any] = {
        "agent_id": "agent-1",
        "session_id": "sess-steer-outage",
        "identity_id": "smith",
        "route_id": "demo",
        "user_message": "build thing",
        "_state_dir": str(tmp_path),
        "_working_dir": str(tmp_path),
        "_run_id": "run-outage-1",
    }

    with pytest.raises(LLMResponseError):
        with use_steering_inbox(inbox):
            async for _ in run_pipeline(
                chain=chain,
                llm=_Node1PassNode2OutageLLM(),
                user_message="build thing",
                base_messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "build thing"}],
                tool_registry=reg,
                skill_registry=skills,
                tool_guard=None,
                guard=FailureLoopGuard(),
                max_react_iters=4,
                context=ctx,
            ):
                pass

    # Checkpoint from node 1 MUST survive transient LLMResponseError and retain accumulated_steers!
    cp = SessionStateManager(tmp_path).restore("sess-steer-outage")
    assert cp is not None
    assert cp.skill_chain_index == 0
    assert cp.context.get("step1_output") == "node 1 output"
    assert len(cp.accumulated_steers) == 1
    assert cp.accumulated_steers[0]["content"] == "Always use dataclasses."


def test_c3_subagent_worktree_diff_includes_untracked_files(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _run_git(repo, "init")
    _run_git(repo, "config", "user.email", "test@example.com")
    _run_git(repo, "config", "user.name", "Test")
    (repo / "existing.txt").write_text("hello\n", encoding="utf-8")
    _run_git(repo, "add", "existing.txt")
    _run_git(repo, "commit", "-m", "init")

    # Create a brand-new untracked file (never git-added)
    (repo / "brand_new.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")

    diff_text = _capture_worktree_diff(repo)
    assert "brand_new.py" in diff_text
    assert "+def greet():" in diff_text


def test_compact_active_turn_rounds_collapses_prior_compaction_banners() -> None:
    """Adversarial review fix C-1: repeated compaction collapses prior banners instead of stacking them."""
    from engine.context.compression import compact_active_turn_rounds

    conv = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "long task"},
    ]
    for i in range(4):
        conv.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": f"c{i}", "type": "function", "function": {"name": "read", "arguments": "{}"}}],
        })
        conv.append({"role": "tool", "tool_call_id": f"c{i}", "content": f"res-{i} " + ("x" * 1600)})

    first, changed1 = compact_active_turn_rounds(conv, token_budget=1500)
    assert changed1 is True
    # Append more tool rounds and compact a second time.
    for i in range(4, 7):
        first.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": f"c{i}", "type": "function", "function": {"name": "read", "arguments": "{}"}}],
        })
        first.append({"role": "tool", "tool_call_id": f"c{i}", "content": f"res-{i} " + ("y" * 1600)})

    second, changed2 = compact_active_turn_rounds(first, token_budget=1500)
    assert changed2 is True
    banner_count = sum(
        1
        for m in second
        if m.get("role") == "assistant"
        and isinstance(m.get("content"), str)
        and m["content"].startswith("[Compacted ")
    )
    assert banner_count == 1
