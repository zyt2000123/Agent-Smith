"""Deterministic replay regression tests for Agent-Smith engine evals.

Runs every checked-in golden recording through the full Engine pipeline
(context assembly, routing, ToolPolicy, ToolGuard, FactGate, approvals, and
real filesystem tool execution against a fresh temporary workspace) at zero
LLM cost.  Automatically executed as part of ``pytest`` locally and in CI.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from .cases import EVAL_CASES, EvalCase
from .harness import (
    GOLDEN_DIR,
    WORKSPACE_PLACEHOLDER,
    compare_reports,
    load_portable_recording,
    run_case,
    save_portable_recording,
)


def test_compare_reports_summarizes_deltas_and_regressions() -> None:
    baseline = {
        "passed": 2,
        "total": 2,
        "total_tokens": 1000,
        "total_elapsed_seconds": 10.0,
        "results": [
            {"case_id": "a", "passed": True, "total_tokens": 600, "tool_call_count": 6},
            {"case_id": "b", "passed": True, "total_tokens": 400, "tool_call_count": 2},
        ],
    }
    current = {
        "passed": 1,
        "total": 2,
        "total_tokens": 700,
        "total_elapsed_seconds": 6.0,
        "results": [
            {"case_id": "a", "passed": True, "total_tokens": 300, "tool_call_count": 2},
            {"case_id": "b", "passed": False, "total_tokens": 400, "tool_call_count": 2, "failure_reason": "boom"},
        ],
    }
    md = compare_reports(baseline, current)
    assert "-30.0%" in md
    assert "REGRESSION `b`" in md
    assert "FEWER TOOLS `a`: 6 -> 2" in md


def test_portable_recording_roundtrip_replaces_workspace_paths(tmp_path: Path) -> None:
    """Recorded absolute paths from one machine must hydrate cleanly on another."""
    origin_ws = (tmp_path / "origin" / "workspace").resolve()
    target_ws = (tmp_path / "target" / "workspace").resolve()
    origin_ws.mkdir(parents=True)
    target_ws.mkdir(parents=True)

    raw_file = tmp_path / "raw.jsonl"
    raw_payload = {
        "response": {
            "text": "",
            "reasoning": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "name": "read_file",
                    "arguments": {"path": str(origin_ws / "notes.txt")},
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            "finish_reason": "tool_calls",
            "raw_finish_reason": "tool_calls",
            "model": "test",
        }
    }
    raw_file.write_text(json.dumps(raw_payload) + "\n", encoding="utf-8")

    golden_file = tmp_path / "golden.jsonl"
    save_portable_recording(raw_file, golden_file, origin_ws)

    saved_text = golden_file.read_text(encoding="utf-8")
    assert str(origin_ws) not in saved_text
    assert WORKSPACE_PLACEHOLDER in saved_text

    replay_llm = load_portable_recording(golden_file, target_ws)
    assert len(replay_llm._turns) == 1
    turn = replay_llm._turns[0]
    assert turn.response is not None
    assert turn.response.tool_calls[0].arguments["path"] == str(target_ws / "notes.txt")


def test_portable_recording_scrubs_paths_split_across_sse_deltas(tmp_path: Path) -> None:
    """Paths split across streamed delta chunks must not leak host directories."""
    origin_ws = (tmp_path / "host-secret-user" / "workspace").resolve()
    target_ws = (tmp_path / "ci-runner" / "workspace").resolve()
    origin_ws.mkdir(parents=True)
    target_ws.mkdir(parents=True)

    full_path = str(origin_ws / "hello.txt")
    mid = len(full_path) // 2
    raw_file = tmp_path / "stream.jsonl"
    raw_payload = {
        "events": [
            {"type": "response.created", "data": {"model": "test"}},
            {"type": "response.output_text.delta", "data": {"delta": "Created " + full_path[:mid]}},
            {"type": "response.output_text.delta", "data": {"delta": full_path[mid:] + " ok"}},
            {"type": "response.completed", "data": {"finish_reason": "stop", "model": "test"}},
        ]
    }
    raw_file.write_text(json.dumps(raw_payload) + "\n", encoding="utf-8")

    golden_file = tmp_path / "golden_stream.jsonl"
    save_portable_recording(raw_file, golden_file, origin_ws)

    saved_text = golden_file.read_text(encoding="utf-8")
    assert "host-secret-user" not in saved_text
    assert WORKSPACE_PLACEHOLDER in saved_text

    replay_llm = load_portable_recording(golden_file, target_ws)
    assert replay_llm.stream is True
    deltas = [
        ev.data.get("delta", "")
        for ev in (replay_llm._turns[0].events or ())
        if ev.type.value == "response.output_text.delta"
    ]
    assert "".join(deltas) == f"Created {target_ws / 'hello.txt'} ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", EVAL_CASES, ids=lambda c: c.id)
async def test_eval_case_replay(case: EvalCase) -> None:
    """Replay each golden case through the full engine and assert world-state pass."""
    golden_path = GOLDEN_DIR / f"{case.id}.jsonl"
    assert golden_path.is_file(), (
        f"Missing golden recording {golden_path}. Record with:\n"
        f"  cd engine && uv run python -m tests.eval.run_eval --mode live --record --case {case.id}"
    )

    result = await run_case(case, mode="replay", golden_dir=GOLDEN_DIR)
    assert result.passed, (
        f"Eval replay failed for {case.id!r}: {result.failure_reason} "
        f"(status={result.terminal_status}, tools={result.tool_calls})"
    )
