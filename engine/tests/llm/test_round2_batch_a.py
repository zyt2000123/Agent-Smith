"""Regression tests for Round 2 Batch A (I/O hot path, prompt caching, LLM adapters)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from engine.context.assembler import (
    PromptAssembler,
    PromptAuthority,
    PromptLayer,
    PromptLoadReason,
    PromptSource,
    PromptTrust,
)
from engine.context.fitting import ContextFitStatus, fit_request
from engine.execution.events import EventType, ExecutionEvent
from engine.execution.orchestration.run_state import (
    RunStateStore,
    _HIGH_FREQUENCY_STREAM_EVENTS,
)
from engine.execution.react.react_helpers import _ProviderResponseAccumulator, _assistant_turn
from engine.execution.task_budget import TaskBudget, TaskBudgetLimits
from engine.llm.adapters.anthropic import AnthropicAdapter
from engine.llm.adapters.openai import OpenAIAdapter
from engine.llm.contracts import (
    LLMContextLengthError,
    LLMProviderConfig,
    LLMRequest,
)
from engine.llm.events import ProviderEventType
from engine.observability.trace_store import TraceStore, _DEFERRED_SYNC_EVENTS


class _SseStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        return None


def test_high_frequency_events_skip_sync_io_and_trace_seal_evicts_chain(tmp_path: Path) -> None:
    assert EventType.TOOL_OUTPUT_DELTA in _HIGH_FREQUENCY_STREAM_EVENTS
    assert EventType.SUBAGENT_PROGRESS in _HIGH_FREQUENCY_STREAM_EVENTS
    assert EventType.TOOL_OUTPUT_DELTA in _DEFERRED_SYNC_EVENTS
    assert EventType.SUBAGENT_PROGRESS in _DEFERRED_SYNC_EVENTS

    store = TraceStore(tmp_path)
    store.append("run-1", ExecutionEvent(EventType.TOOL_OUTPUT_DELTA, {"chunk": "hi"}))
    store.append("run-1", ExecutionEvent(EventType.SUBAGENT_PROGRESS, {"stage": "running"}))
    assert "run-1" in store._chains

    store.seal("run-1")
    assert "run-1" not in store._chains
    # verify() on a historical run must not leak it back into _chains.
    assert store.verify("run-1").ok is True
    assert "run-1" not in store._chains

    # RunStateStore must not persist state on TOOL_OUTPUT_DELTA / SUBAGENT_PROGRESS.
    from engine.execution.orchestration.run_state import RunStatus, project_execution_event

    run_store = RunStateStore(tmp_path)
    run_store.create("run-1", session_id="s1", agent_id="smith")
    run_store.transition("run-1", RunStatus.RUNNING)
    saves = 0
    orig_save = run_store.save

    def counting_save(*args, **kwargs):
        nonlocal saves
        saves += 1
        return orig_save(*args, **kwargs)

    run_store.save = counting_save  # type: ignore[method-assign]
    project_execution_event(run_store, "run-1", ExecutionEvent(EventType.TOOL_OUTPUT_DELTA, {"chunk": "x"}))
    project_execution_event(run_store, "run-1", ExecutionEvent(EventType.SUBAGENT_PROGRESS, {"stage": "tool"}))
    assert saves == 0


def test_fit_request_preserves_tool_outputs_when_well_inside_budget() -> None:
    """Routine turns well inside budget must not mutate old tool outputs (breaks KV cache)."""
    llm = SimpleNamespace(
        context_window=128_000,
        context_window_declared=True,
        max_output_tokens=4096,
        max_output_tokens_declared=True,
    )
    conversation = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "inspect"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "a" * 6000},
        {"role": "tool", "tool_call_id": "c1", "content": "b" * 6000},
        {"role": "tool", "tool_call_id": "c1", "content": "c" * 6000},
    ]
    res = asyncio.run(fit_request(conversation, None, llm))
    assert res.status is ContextFitStatus.FIT
    assert not res.actions
    assert res.messages[3]["content"] == "a" * 6000


def test_stable_prefix_skips_empty_volatile_layer_and_keeps_output_style() -> None:
    layers = (
        PromptLayer("role", "You are Smith.", PromptSource.AGENT_PROFILE, PromptAuthority.AGENT_POLICY, PromptTrust.CONFIGURED),
        PromptLayer("eval_guidance", "", PromptSource.ENGINE, PromptAuthority.ENGINE_CONTROL, PromptTrust.TRUSTED, load_reason=PromptLoadReason.EVAL_SENSITIVE),
        PromptLayer("output_style", "Be terse.", PromptSource.ENGINE, PromptAuthority.AGENT_POLICY, PromptTrust.CONFIGURED),
        PromptLayer("runtime_control", "Control.", PromptSource.ENGINE, PromptAuthority.ENGINE_CONTROL, PromptTrust.TRUSTED, load_reason=PromptLoadReason.RUNTIME_ONLY),
    )
    names = [layer.name for layer in PromptAssembler._stable_prefix(layers)]
    assert names == ["role", "output_style"]


def test_anthropic_thinking_signature_and_redacted_thinking_round_trip() -> None:
    adapter = AnthropicAdapter(LLMProviderConfig(
        provider="anthropic",
        api_key="k",
        base_url="https://anthropic.test",
        model="claude-test",
        thinking=True,
    ))
    sse_payload = (
        b'event: message_start\ndata: {"type":"message_start","message":{"model":"claude-test","usage":{"input_tokens":10}}}\n\n'
        b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}\n\n'
        b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"step 1"}}\n\n'
        b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"signature_delta","signature":"sig-abc"}}\n\n'
        b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
        b'event: content_block_start\ndata: {"type":"content_block_start","index":1,"content_block":{"type":"redacted_thinking","data":"opaque-blob"}}\n\n'
        b'event: content_block_stop\ndata: {"type":"content_block_stop","index":1}\n\n'
        b'event: content_block_start\ndata: {"type":"content_block_start","index":2,"content_block":{"type":"tool_use","id":"tu-1","name":"read","input":{}}}\n\n'
        b'event: content_block_delta\ndata: {"type":"content_block_delta","index":2,"delta":{"type":"input_json_delta","partial_json":"{\\"path\\":\\"a.py\\"}"}}\n\n'
        b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":20}}\n\n'
        b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
    )

    async def fake_send(request, *, stream: bool):
        return httpx.Response(200, request=request, stream=_SseStream([sse_payload]))

    adapter._http.send = fake_send  # type: ignore[method-assign]
    try:
        async def run():
            acc = _ProviderResponseAccumulator()
            async for ev in adapter.stream_response(LLMRequest(messages=[{"role": "user", "content": "hi"}])):
                acc.add(ev)
            return acc.build()

        resp = asyncio.run(run())
        assert resp.reasoning == "step 1"
        assert resp.thinking_blocks == [
            {"type": "thinking", "thinking": "step 1", "signature": "sig-abc"},
            {"type": "redacted_thinking", "data": "opaque-blob"},
        ]
        turn = _assistant_turn(resp.text, resp.reasoning, resp.thinking_blocks)
        turn["tool_calls"] = [{
            "id": "tu-1",
            "type": "function",
            "function": {"name": "read", "arguments": '{"path":"a.py"}'},
        }]
        body = adapter._request_body(
            LLMRequest(messages=[
                {"role": "user", "content": "hi"},
                turn,
                {"role": "tool", "tool_call_id": "tu-1", "content": "ok"},
            ]),
            stream=False,
        )
        assert body["messages"][1]["content"] == [
            {"type": "thinking", "thinking": "step 1", "signature": "sig-abc"},
            {"type": "redacted_thinking", "data": "opaque-blob"},
            {"type": "tool_use", "id": "tu-1", "name": "read", "input": {"path": "a.py"}},
        ]
    finally:
        asyncio.run(adapter.close())


def test_anthropic_separates_elision_notes_from_cached_system_block() -> None:
    adapter = AnthropicAdapter(LLMProviderConfig(
        provider="anthropic",
        api_key="k",
        base_url="https://anthropic.test",
        model="claude-test",
    ))
    try:
        body = adapter._request_body(
            LLMRequest(messages=[
                {"role": "system", "content": "Stable primary prompt."},
                {"role": "system", "content": "[4 earlier messages were elided to fit the context window.]"},
                {"role": "user", "content": "continue"},
            ]),
            stream=False,
        )
        assert body["system"] == [
            {
                "type": "text",
                "text": "Stable primary prompt.",
                "cache_control": {"type": "ephemeral"},
            },
            {
                "type": "text",
                "text": "[4 earlier messages were elided to fit the context window.]",
            },
        ]
    finally:
        asyncio.run(adapter.close())


def test_openai_prompt_cache_key_for_official_endpoint_and_strips_thinking_blocks() -> None:
    official = OpenAIAdapter(LLMProviderConfig(
        provider="openai",
        api_key="k",
        base_url="https://api.openai.com/v1",
        model="gpt-5",
    ))
    relay = OpenAIAdapter(LLMProviderConfig(
        provider="openai",
        api_key="k",
        base_url="https://gateway.example/v1",
        model="gpt-5",
    ))
    try:
        req = LLMRequest(
            messages=[
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "ok", "thinking_blocks": [{"type": "thinking", "thinking": "x", "signature": "s"}]},
            ],
            prefix_cache_key="abc",
        )
        official_body = official._request_body(req, stream=False)
        relay_body = relay._request_body(req, stream=False)
        assert official_body["prompt_cache_key"] == "abc"
        assert "prefix_cache_key" not in official_body
        assert relay_body["prefix_cache_key"] == "abc"
        assert "prompt_cache_key" not in relay_body
        assert "thinking_blocks" not in official_body["messages"][1]
    finally:
        asyncio.run(official.close())
        asyncio.run(relay.close())


def test_mid_stream_context_length_errors_normalized_for_openai_and_anthropic() -> None:
    openai = OpenAIAdapter(LLMProviderConfig(
        provider="openai", api_key="k", base_url="http://llm.test", model="m",
    ))
    anthropic = AnthropicAdapter(LLMProviderConfig(
        provider="anthropic", api_key="k", base_url="https://anthropic.test", model="claude",
    ))

    async def fake_openai_send(request, *, stream: bool):
        chunk = b'data: {"error":{"code":"context_length_exceeded","message":"prompt is too long: secret prompt text"}}\n\n'
        return httpx.Response(200, request=request, stream=_SseStream([chunk]))

    async def fake_anthropic_send(request, *, stream: bool):
        chunk = b'event: error\ndata: {"type":"error","error":{"type":"invalid_request_error","message":"prompt is too long: 210000 tokens"}}\n\n'
        return httpx.Response(200, request=request, stream=_SseStream([chunk]))

    openai._http.send = fake_openai_send  # type: ignore[method-assign]
    anthropic._http.send = fake_anthropic_send  # type: ignore[method-assign]
    try:
        async def drain(adapter):
            async for _ in adapter.stream_response(LLMRequest(messages=[{"role": "user", "content": "hi"}])):
                pass

        with pytest.raises(LLMContextLengthError) as oai_exc:
            asyncio.run(drain(openai))
        assert "secret prompt text" not in str(oai_exc.value)

        with pytest.raises(LLMContextLengthError) as ant_exc:
            asyncio.run(drain(anthropic))
        assert "210000" not in str(ant_exc.value)
    finally:
        asyncio.run(openai.close())
        asyncio.run(anthropic.close())


def test_task_budget_accounts_anthropic_cached_tokens_accurately() -> None:
    prices = {
        "claude-sonnet-4": {
            "input": 3.0,
            "output": 15.0,
            "cache_read": 0.3,
            "cache_write": 3.75,
        }
    }
    budget = TaskBudget(
        TaskBudgetLimits(max_total_tokens=100_000, max_cost_usd=10.0),
        price_table=prices,
    )
    check = budget.reserve_for_call(
        estimated_input_tokens=10_000,
        desired_max_output_tokens=1000,
        model="claude-sonnet-4",
    )
    assert check.allowed
    # Anthropic usage: input_tokens (10_000) EXCLUDES cache_read (20_000) and cache_write (5_000).
    snap = budget.reconcile(
        check.reservation,
        usage={
            "input_tokens": 10_000,
            "cache_read_input_tokens": 20_000,
            "cache_creation_input_tokens": 5_000,
            "output_tokens": 1_000,
        },
        model="claude-sonnet-4",
    )
    # Total tokens = 10_000 + 20_000 + 5_000 + 1_000 = 36_000
    assert snap.spent_tokens == 36_000
    assert snap.input_tokens == 35_000
    # Cost = (10k * 3.0 + 20k * 0.3 + 5k * 3.75 + 1k * 15.0) / 1M = (30k + 6k + 18.75k + 15k)/1M = 0.06975
    assert snap.spent_cost_usd == pytest.approx(0.06975, rel=1e-6)


def test_anthropic_drops_unsigned_thinking_and_skips_cache_control_on_thinking() -> None:
    """Adversarial review fixes A-1 & A-2: Anthropic rejects unsigned thinking and cache_control on thinking."""
    adapter = AnthropicAdapter(LLMProviderConfig(
        provider="anthropic",
        api_key="k",
        base_url="https://anthropic.test",
        model="claude-test",
        thinking=True,
    ))
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": "",
            "thinking_blocks": [
                {"type": "thinking", "thinking": "unsigned partial"},  # no signature -> must drop
                {"type": "thinking", "thinking": "signed step", "signature": "sig-valid"},
                {"type": "redacted_thinking", "data": ""},  # empty data -> must drop
                {"type": "redacted_thinking", "data": "opaque-1"},
            ],
        },
    ]
    body = adapter._request_body(LLMRequest(messages=messages), stream=False)
    assistant_blocks = body["messages"][-1]["content"]
    assert isinstance(assistant_blocks, list)
    assert [b["type"] for b in assistant_blocks] == ["thinking", "redacted_thinking"]
    assert assistant_blocks[0]["signature"] == "sig-valid"
    # Neither thinking nor redacted_thinking may receive cache_control.
    assert all("cache_control" not in b for b in assistant_blocks)
