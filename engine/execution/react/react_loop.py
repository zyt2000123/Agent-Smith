"""Canonical ReAct loop shared by text, stream, and skill execution paths."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
from collections import deque
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, AsyncGenerator
from uuid import uuid4

from engine.context import (
    ActionOutcome,
    ContextReceipt,
    DroppedActionLedger,
    build_action_outcome,
    estimate_tokens,
    fit_request,
    measure_request,
)
from engine.context.budget import model_limits_for
from engine.context.compression import (
    RUNTIME_USER_NOTE_PREFIX,
    compaction_policy_for_llm,
    trim_conversation_for_context_limit,
)
from engine.execution.evidence import tool_result_hash
from engine.execution.events import EventType, ExecutionEvent
from engine.execution.runtime_control import repeated_success_prompt, tool_blocked_prompt
from engine.execution.steering import (
    MAX_STEERING_CONTINUATIONS,
    current_steering_inbox,
    format_steering_message,
)
from engine.execution.task_budget import (
    BudgetReservation,
    SubAgentScopedBudget,
    TaskBudget,
    current_task_budget,
    reserve_for_call_waiting,
)
from engine.llm.contracts import (
    ChatResponse,
    LLMContextLengthError,
    LLMResponseError,
    ToolCallData,
)
from engine.llm.events import ProviderEvent, ProviderEventType
from engine.llm.usage import USAGE_REPORTED_KEY, normalize_usage
from engine.safety.approval import (
    ApprovalRequest,
    ApprovalTimeoutError,
    DEFAULT_APPROVAL_TIMEOUT_SECONDS,
    build_approval_presentation,
    current_approval_context,
    summarize_arguments,
)
from engine.safety.fact_gate import FactGate, current_fact_gate
from engine.safety.tool_policy import ToolPolicy
from engine.tool.interface import ToolCall

from .budget import (
    CONTINUE_AFTER_LENGTH_HINT,
    DEFAULT_MAX_REACT_ITERS,
    INCOMPLETE_FINAL_AFTER_TOOL_HINT,
    MAX_COMPACTION_FAILURES,
    MAX_FAILED_TOOL_RECOVERY_ITERS,
    MAX_IDENTICAL_TOOL_ERRORS,
    MAX_INCOMPLETE_FINAL_REPAIRS,
    MAX_LENGTH_CONTINUATIONS,
    MAX_PREFLIGHT_CHALLENGE_ITERS,
    REPEATED_SUCCESS_WARN_THRESHOLD,
    PREFLIGHT_BUDGET_MESSAGE,
    TOOL_CALL_BUDGET_MESSAGE,
    TOOL_FAILURE_BUDGET_MESSAGE,
    TOOL_FAILURE_HINT,
    budget_exhausted_message,
    looks_like_incomplete_final_after_tool,
    trim_conversation_to_message_cap,
)
from .smith_ui import smith_ui_fallback, validate_smith_ui_call
from .tool_batch import (
    BatchExecutionOutcome,
    MAX_PARALLEL_READ_TOOLS,
    PreparedReadCall,
    execute_read_batch,
    is_network_or_egress_tool,
    is_statically_parallel_readable,
)

if TYPE_CHECKING:
    from engine.execution.hooks import HookRegistry
    from engine.llm.port import LLMPort
    from engine.safety.tool_guard import ToolGuard
    from engine.tool.registry import ToolRegistry


from .react_helpers import (
    FailedAgentRunError,
    IncompleteAgentRunError,
    _CURRENT_TIME_TOOL,
    _CURRENT_TIME_TOOL_ACK,
    _ProviderResponseAccumulator,
    _StreamedToolCall,
    _TOOL_SCHEMA_LOADER,
    _append_incomplete_final_repair,
    _append_length_continuation,
    _assistant_turn,
    _context_usage_event,
    _estimated_usage_event_data,
    _final_text_delivery,
    _final_text_events,
    _fn_accepts_kwarg,
    _invoke_llm_method,
    _is_context_limit_error,
    _provisional_commit_event,
    _provisional_retract_event,
    _provisional_text_event,
    _raw_response_event,
    _recover_context_after_provider_rejection,
    _repeat_key,
    _requested_tool_schema,
    _should_repair_incomplete_final,
    _text_event,
    _tool_definitions_for,
    _tool_result_messages,
    _tool_schema_loader_definition,
    _usage_event_data,
)



# The two text-collecting adapters that used to sit here (``react_loop`` and
# ``react_stream_loop``) had no production caller: orchestration consumes
# ``react_event_loop`` events directly.  They now live beside the tests that
# wanted a plain string — engine/tests/execution/react_text_adapters.py.


async def react_event_loop(
    llm: "LLMPort",
    messages: list[dict],
    tool_registry: "ToolRegistry",
    tool_guard: "ToolGuard | None" = None,
    max_iters: int = DEFAULT_MAX_REACT_ITERS,
    *,
    fact_gate: FactGate | None = None,
    provisional_lifecycle: bool = True,
    prefix_cache_key: str | None = None,
    hook_registry: "HookRegistry | None" = None,
    task_budget: TaskBudget | SubAgentScopedBudget | None = None,
) -> AsyncGenerator[ExecutionEvent, None]:
    """ReAct loop: model response, tool calls, results, and next turn in one history."""
    lazy_tool_schemas = bool(getattr(tool_registry, "lazy_tool_schemas", False))
    if lazy_tool_schemas:
        # Tool descriptions live in the stable prompt prefix. Core everyday
        # tools configured in ``eager_tool_names`` are exposed immediately so
        # routine file/shell turns avoid extra get_tool_schema round-trips and
        # prompt-cache prefix churn; all remaining capabilities stay behind
        # ``get_tool_schema`` until requested.
        eager_names = getattr(tool_registry, "eager_tool_names", frozenset())
        if eager_names:
            all_schemas = tool_registry.get_schemas()
            eager_schemas = [
                schema
                for schema in all_schemas
                if isinstance(schema.get("function"), dict)
                and schema["function"].get("name") in eager_names
            ]
            has_deferred = len(eager_schemas) < len(all_schemas)
            if has_deferred:
                tools: list[dict] | None = [*eager_schemas, _tool_schema_loader_definition()]
            elif eager_schemas:
                tools = eager_schemas
            else:
                tools = [_tool_schema_loader_definition()] if tool_registry.list_tools() else None
        else:
            tools = (
                [_tool_schema_loader_definition()] if tool_registry.list_tools() else None
            )
    else:
        tools = tool_registry.get_schemas() or None
    visible_tool_names = {
        schema["function"]["name"]
        for schema in (tools or [])
        if isinstance(schema.get("function"), dict)
        and isinstance(schema["function"].get("name"), str)
    }
    # 逐条浅拷贝：prune/compress 会原地改写 content，
    # 不复制会污染调用方传入的 history dict（跨请求复用时留脏数据）。
    conversation = [dict(m) for m in messages]
    policy = ToolPolicy(
        tool_guard,
        fact_gate=fact_gate if fact_gate is not None else current_fact_gate(),
    )
    consecutive_errors = 0
    productive_iters = 0
    recovery_iters = 0
    preflight_iters = 0
    had_successful_tool = False
    incomplete_final_repairs = 0
    length_continuations = 0
    steering_continuations = 0
    # (fragment, was_streamed) per fragment, not one flag for the join: a reply
    # can mix a non-streamed fallback fragment with a streamed continuation,
    # and a single flag then mislabels one of them — see _final_text_delivery.
    final_text_parts: list[tuple[str, bool]] = []
    active_provision_ids: list[str] = []
    last_error_key: str | None = None
    identical_error_count = 0
    # Sliding window of the last 10 error keys catches oscillating loops like
    # read_file(ok) -> edit_file(old_string not found) -> read_file(ok) -> ...
    # where an intervening read would otherwise reset the consecutive counter.
    recent_error_window: deque[str] = deque(maxlen=10)

    def _repeats_of(error_key: str) -> int:
        """Count repeated occurrences of the same refusal (consecutive or sliding window).

        Shared by every path that can refuse the same call forever — a disabled
        tool, a hook that always denies, a tool that always errors, malformed
        tool arguments, and a user who keeps declining approval.
        """
        nonlocal last_error_key, identical_error_count
        if error_key == last_error_key:
            identical_error_count += 1
        else:
            last_error_key = error_key
            identical_error_count = 1
        recent_error_window.append(error_key)
        window_count = sum(1 for key in recent_error_window if key == error_key)
        return max(identical_error_count, window_count)

    def _clear_error_streak(tool_name: str) -> None:
        """Reset consecutive error streak and clear prior errors for ``tool_name`` only."""
        nonlocal last_error_key, identical_error_count
        last_error_key = None
        identical_error_count = 0
        prefix = f"{tool_name}:"
        if recent_error_window:
            kept = [key for key in recent_error_window if not key.startswith(prefix)]
            recent_error_window.clear()
            recent_error_window.extend(kept)

    # 与上面的同错熔断互补：那个数的是同错循环，这里数的是同参成功重复。
    repeat_counts: dict[str, int] = {}
    repeat_warned: set[str] = set()
    context_recoveries = 0
    model_compaction_enabled = True
    compaction_failures = 0

    active_budget = task_budget if task_budget is not None else current_task_budget()
    is_subagent_budget = isinstance(active_budget, SubAgentScopedBudget)

    def _remaining_wall_budget() -> tuple[float | None, bool]:
        """Return ``(remaining_seconds, exhausted)`` for the active task budget."""
        if active_budget is None:
            return None, False
        if active_budget.exhausted or not active_budget.check_wall_clock():
            return 0.0, True
        rem = active_budget.remaining_wall_seconds()
        if rem is not None and rem <= 0.0:
            active_budget.trip("wall_seconds")
            return 0.0, True
        return rem, False
    action_ledger = DroppedActionLedger()
    call_outcomes: dict[str, ActionOutcome] = {}
    last_elided_messages = 0
    last_ledger_total = 0

    def _maybe_elision_event(trigger: str) -> ExecutionEvent | None:
        nonlocal last_elided_messages, last_ledger_total
        current_elided = action_ledger.total_elided_messages
        current_total = len(action_ledger) + action_ledger.evicted_entries
        if current_elided <= last_elided_messages and current_total <= last_ledger_total:
            return None
        delta_elided = max(0, current_elided - last_elided_messages)
        delta_actions = max(0, current_total - last_ledger_total)
        last_elided_messages = current_elided
        last_ledger_total = current_total
        return ExecutionEvent(EventType.CONTEXT_ACTIONS_ELIDED, {
            "trigger": trigger,
            "elided_messages": delta_elided,
            "recorded_actions": delta_actions,
            "total_ledger_actions": current_total,
            "evicted_actions": action_ledger.evicted_entries,
            "highlights": action_ledger.highlights(limit=5),
        })

    def _budget_exhausted_events() -> list[ExecutionEvent]:
        assert active_budget is not None
        snap = active_budget.snapshot()
        reason = active_budget.stop_reason or "budget_tokens_exhausted"
        events: list[ExecutionEvent] = [
            _provisional_retract_event(provision_id, reason)
            for provision_id in active_provision_ids
        ]
        active_provision_ids.clear()
        if not is_subagent_budget:
            events.append(ExecutionEvent(EventType.BUDGET_UPDATE, snap.to_update_event_data()))
            events.append(
                ExecutionEvent(
                    EventType.TEXT_DELTA,
                    {"text": active_budget.format_exhausted_notice(completed_actions=len(action_ledger))},
                )
            )
        events.append(
            ExecutionEvent(
                EventType.INCOMPLETE,
                {
                    "reason": reason,
                    "budget": snap.to_dict(),
                },
            )
        )
        return events

    def _record_outcome(
        call_id: str,
        tool_name: str,
        arguments: dict,
        *,
        succeeded: bool,
        side_effect_status: str = "none",
    ) -> None:
        status = (
            side_effect_status
            if side_effect_status in {"none", "completed", "unknown"}
            else "none"
        )
        call_outcomes[call_id] = build_action_outcome(
            call_id=call_id,
            tool_name=tool_name,
            arguments=arguments,
            succeeded=succeeded,
            side_effect_status=status,  # type: ignore[arg-type]
            definition=(_tool_definitions_for(tool_registry) or {}).get(tool_name),
        )

    while productive_iters < max_iters:
        if active_budget is not None and (
            active_budget.exhausted or not active_budget.check_wall_clock()
        ):
            for ev in _budget_exhausted_events():
                yield ev
            return

        # Drain point A: fold any mid-turn user steering BEFORE fit_request()
        # so the injected note counts toward the model's context budget.
        steering_inbox = current_steering_inbox()
        if steering_inbox is not None and steering_inbox.has_pending():
            steered = steering_inbox.drain()
            if steered:
                conversation.append({
                    "role": "user",
                    "content": format_steering_message(steered),
                })
                yield ExecutionEvent(EventType.STEERING_APPLIED, {
                    "steer_ids": [item.steer_id for item in steered],
                    "count": len(steered),
                    "items": [
                        {"steer_id": item.steer_id, "content": item.content}
                        for item in steered
                    ],
                    "iteration": productive_iters,
                })

        conversation = trim_conversation_to_message_cap(
            conversation,
            ledger=action_ledger,
            call_outcomes=call_outcomes,
            tool_definitions=_tool_definitions_for(tool_registry),
        )
        elision_event = _maybe_elision_event("message_cap")
        if elision_event is not None:
            yield elision_event

        pre_fit_receipt = measure_request(conversation, tools, llm)
        compression_started = (
            pre_fit_receipt.message_tokens
            >= pre_fit_receipt.compaction_trigger
        )
        if compression_started:
            yield ExecutionEvent(EventType.CONTEXT_COMPRESSION_START)
        fit = await fit_request(
            conversation,
            tools,
            llm,
            prefix_cache_key=prefix_cache_key,
            allow_model_compaction=model_compaction_enabled,
            ledger=action_ledger,
            call_outcomes=call_outcomes,
            tool_definitions=_tool_definitions_for(tool_registry),
            task_budget=active_budget,
        )
        elision_event = _maybe_elision_event("deterministic_trim")
        if elision_event is not None:
            yield elision_event
        if any(
            action in {"compaction_failed", "compaction_rejected"}
            for action in fit.actions
        ):
            # 闩锁而不是每轮重试：真正压不动的对话（history 为空）重试无用。
            # 但一次超时/限流/被截断的摘要也会走到这里，单次即永久关停会让整
            # 个 run 只剩删除式裁剪 —— 瞬时故障给一次重试再闩锁。
            compaction_failures += 1
            model_compaction_enabled = compaction_failures < MAX_COMPACTION_FAILURES
        fit_changed = list(fit.messages) != conversation
        if fit_changed and not compression_started:
            yield ExecutionEvent(EventType.CONTEXT_COMPRESSION_START)
        conversation = [dict(message) for message in fit.messages]
        tools = [dict(tool) for tool in fit.tools] if fit.tools else None
        if compression_started or fit_changed:
            yield ExecutionEvent(EventType.CONTEXT_COMPRESSION_END)
        yield _context_usage_event(
            fit.receipt,
            fit_status=fit.status.value,
            actions=fit.actions,
        )
        if active_budget is not None and active_budget.exhausted:
            for ev in _budget_exhausted_events():
                yield ev
            return
        if not fit.fits:
            for provision_id in active_provision_ids:
                yield _provisional_retract_event(
                    provision_id,
                    "context_capacity_exhausted",
                )
            active_provision_ids.clear()
            yield ExecutionEvent(EventType.INCOMPLETE, {
                "reason": "context_capacity_exhausted",
                "fit_status": fit.status.value,
                "estimated_input_tokens": fit.receipt.estimated_input_tokens,
                "safe_input_budget": fit.receipt.safe_input_budget,
                "model_context_window": fit.receipt.model_context_window,
                "output_reserve": fit.receipt.output_reserve,
                "actions": list(fit.actions),
            })
            return

        reservation: BudgetReservation | None = None
        clamped_max_tokens: int | None = None
        call_timeout: float | None = None
        if active_budget is not None:
            desired_out = model_limits_for(llm).max_output_tokens
            model_name = str(getattr(llm, "model", "") or "")
            thinking = bool(getattr(getattr(llm, "adapter", llm), "thinking", False))
            check = await reserve_for_call_waiting(
                active_budget,
                estimated_input_tokens=fit.receipt.estimated_input_tokens,
                desired_max_output_tokens=desired_out,
                model=model_name,
                thinking=thinking,
                is_subagent=is_subagent_budget,
            )
            if not check.allowed:
                for ev in _budget_exhausted_events():
                    yield ev
                return
            reservation = check.reservation
            if reservation is not None:
                if reservation.reserved_output_tokens < desired_out:
                    clamped_max_tokens = reservation.reserved_output_tokens
                call_timeout = reservation.timeout_seconds

        yield ExecutionEvent(EventType.THINKING, {})
        provider_prefix_cache_key = (
            fit.prefix_cache_key
            if bool(
                getattr(
                    getattr(llm, "capabilities", None),
                    "prefix_cache_key",
                    False,
                )
            )
            else None
        )
        response_text_was_streamed = False
        response_provision_id: str | None = None
        stream_events = getattr(llm, "chat_events", None)
        if getattr(llm, "stream", False) and callable(stream_events):
            accumulator = _ProviderResponseAccumulator()
            saw_content_event = False
            if provisional_lifecycle:
                response_provision_id = uuid4().hex
            try:
                provider_stream = _invoke_llm_method(
                    stream_events,
                    conversation,
                    tools=tools,
                    prefix_cache_key=provider_prefix_cache_key,
                    max_tokens=clamped_max_tokens,
                )
                async with asyncio.timeout(call_timeout):
                    async for provider_event in provider_stream:
                        accumulator.add(provider_event)
                        is_text_delta = provider_event.type == ProviderEventType.OUTPUT_TEXT_DELTA
                        raw_provision_id = response_provision_id if is_text_delta else None
                        yield _raw_response_event(provider_event, provision_id=raw_provision_id)
                        if raw_provision_id:
                            delta = provider_event.data.get("delta")
                            if isinstance(delta, str) and delta:
                                if raw_provision_id not in active_provision_ids:
                                    active_provision_ids.append(raw_provision_id)
                                yield _provisional_text_event(raw_provision_id, delta)
                        # A streamed reasoning delta is not user-visible, but it
                        # still proves the provider has begun a response.  A
                        # fallback would replay that turn and can produce a
                        # different tool plan, so only retry a stream that failed
                        # before every semantic response delta.
                        if not saw_content_event and provider_event.type in (
                            ProviderEventType.OUTPUT_TEXT_DELTA,
                            ProviderEventType.REASONING_DELTA,
                            ProviderEventType.THINKING_BLOCK,
                            ProviderEventType.FUNCTION_CALL_ARGUMENTS_DELTA,
                        ):
                            saw_content_event = True
            except TimeoutError:
                if active_budget is not None:
                    if saw_content_event:
                        partial_out = estimate_tokens(
                            "".join(accumulator.text_parts) + "".join(accumulator.reasoning_parts)
                        )
                        active_budget.reconcile(
                            reservation,
                            usage={
                                "input_tokens": fit.receipt.estimated_input_tokens,
                                "output_tokens": partial_out,
                                "total_tokens": fit.receipt.estimated_input_tokens + partial_out,
                                USAGE_REPORTED_KEY: 0,
                                "estimated": True,
                            },
                            model=str(getattr(llm, "model", "") or ""),
                            estimated=True,
                        )
                    else:
                        active_budget.release(reservation)
                    active_budget.trip("wall_seconds")
                    for ev in _budget_exhausted_events():
                        yield ev
                    return
                raise
            except Exception as stream_exc:
                if _is_context_limit_error(stream_exc):
                    if active_budget is not None:
                        active_budget.release(reservation)
                    if context_recoveries >= 1:
                        for provision_id in active_provision_ids:
                            yield _provisional_retract_event(
                                provision_id,
                                "context_limit",
                            )
                        active_provision_ids.clear()
                        yield ExecutionEvent(EventType.INCOMPLETE, {
                            "reason": "context_limit",
                            "recoveries": context_recoveries,
                        })
                        return
                    context_recoveries += 1
                    # The abandoned draft was streamed to the client but is
                    # being discarded by this recovery.  Retract it before the
                    # retried stream runs, or both the old and new ids would be
                    # committed at finish and the client would keep rendering
                    # text that no longer exists.
                    for provision_id in active_provision_ids:
                        yield _provisional_retract_event(
                            provision_id,
                            "context_limit",
                        )
                    active_provision_ids.clear()
                    yield ExecutionEvent(EventType.CONTEXT_COMPRESSION_START)
                    conversation = _recover_context_after_provider_rejection(
                        conversation,
                        llm,
                        ledger=action_ledger,
                        call_outcomes=call_outcomes,
                        tool_definitions=_tool_definitions_for(tool_registry),
                    )
                    elision_event = _maybe_elision_event("provider_recovery")
                    if elision_event is not None:
                        yield elision_event
                    yield ExecutionEvent(EventType.CONTEXT_COMPRESSION_END)
                    continue
                # Fallback to non-streaming only if this response emitted no
                # semantic delta and no earlier continuation is still visible
                # as a provisional draft.  Otherwise the fallback could
                # replay an unseen suffix or a different tool plan.
                if saw_content_event or active_provision_ids:
                    if active_budget is not None:
                        if saw_content_event:
                            partial_out = estimate_tokens(
                                "".join(accumulator.text_parts) + "".join(accumulator.reasoning_parts)
                            )
                            active_budget.reconcile(
                                reservation,
                                usage={
                                    "input_tokens": fit.receipt.estimated_input_tokens,
                                    "output_tokens": partial_out,
                                    "total_tokens": fit.receipt.estimated_input_tokens + partial_out,
                                    USAGE_REPORTED_KEY: 0,
                                    "estimated": True,
                                },
                                model=str(getattr(llm, "model", "") or ""),
                                estimated=True,
                            )
                        else:
                            active_budget.release(reservation)
                    for provision_id in active_provision_ids:
                        yield _provisional_retract_event(provision_id, "stream_error")
                    active_provision_ids.clear()
                    raise
                try:
                    remaining_fallback = (
                        active_budget.remaining_wall_seconds()
                        if active_budget is not None
                        else None
                    )
                    async with asyncio.timeout(remaining_fallback):
                        response = await _invoke_llm_method(
                            llm.chat,
                            conversation,
                            tools=tools,
                            prefix_cache_key=provider_prefix_cache_key,
                            max_tokens=clamped_max_tokens,
                        )
                except TimeoutError:
                    if active_budget is not None:
                        active_budget.release(reservation)
                        active_budget.trip("wall_seconds")
                        for ev in _budget_exhausted_events():
                            yield ev
                        return
                    raise
                except Exception as exc:
                    if active_budget is not None:
                        active_budget.release(reservation)
                    if not _is_context_limit_error(exc):
                        raise
                    if context_recoveries >= 1:
                        yield ExecutionEvent(EventType.INCOMPLETE, {
                            "reason": "context_limit",
                            "recoveries": context_recoveries,
                        })
                        return
                    context_recoveries += 1
                    yield ExecutionEvent(EventType.CONTEXT_COMPRESSION_START)
                    conversation = _recover_context_after_provider_rejection(
                        conversation,
                        llm,
                        ledger=action_ledger,
                        call_outcomes=call_outcomes,
                        tool_definitions=_tool_definitions_for(tool_registry),
                    )
                    elision_event = _maybe_elision_event("provider_recovery")
                    if elision_event is not None:
                        yield elision_event
                    yield ExecutionEvent(EventType.CONTEXT_COMPRESSION_END)
                    continue
            else:
                try:
                    response = accumulator.build()
                except Exception:
                    if active_budget is not None:
                        active_budget.release(reservation)
                    for provision_id in active_provision_ids:
                        yield _provisional_retract_event(provision_id, "stream_error")
                    active_provision_ids.clear()
                    raise
                response_text_was_streamed = accumulator.streamed_text
        else:
            try:
                async with asyncio.timeout(call_timeout):
                    response = await _invoke_llm_method(
                        llm.chat,
                        conversation,
                        tools=tools,
                        prefix_cache_key=provider_prefix_cache_key,
                        max_tokens=clamped_max_tokens,
                    )
            except TimeoutError:
                if active_budget is not None:
                    active_budget.release(reservation)
                    active_budget.trip("wall_seconds")
                    for ev in _budget_exhausted_events():
                        yield ev
                    return
                raise
            except Exception as exc:
                if active_budget is not None:
                    active_budget.release(reservation)
                if not _is_context_limit_error(exc):
                    raise
                if context_recoveries >= 1:
                    yield ExecutionEvent(EventType.INCOMPLETE, {
                        "reason": "context_limit",
                        "recoveries": context_recoveries,
                    })
                    return
                context_recoveries += 1
                yield ExecutionEvent(EventType.CONTEXT_COMPRESSION_START)
                conversation = _recover_context_after_provider_rejection(
                    conversation,
                    llm,
                    ledger=action_ledger,
                    call_outcomes=call_outcomes,
                    tool_definitions=_tool_definitions_for(tool_registry),
                )
                elision_event = _maybe_elision_event("provider_recovery")
                if elision_event is not None:
                    yield elision_event
                yield ExecutionEvent(EventType.CONTEXT_COMPRESSION_END)
                continue
        usage = _usage_event_data(response.usage) or _estimated_usage_event_data(
            fit.receipt, response
        )
        yield ExecutionEvent(EventType.TOKEN_USAGE, usage)
        yield _context_usage_event(
            fit.receipt,
            # Only a provider-reported count may pass as exact.  The estimated
            # fallback feeds back receipt.estimated_input_tokens, so handing it
            # over produced a positive int and flipped ``estimated`` to False —
            # the one field whose whole job is telling the two apart.
            input_tokens=(
                usage.get("input_tokens") if usage.get(USAGE_REPORTED_KEY) else None
            ),
            fit_status=fit.status.value,
            actions=fit.actions,
        )
        if active_budget is not None:
            reconciled_snapshot = active_budget.reconcile(
                reservation,
                usage=usage,
                model=str(response.model or getattr(llm, "model", "") or ""),
                estimated=not bool(usage.get(USAGE_REPORTED_KEY)),
            )
            if (
                reconciled_snapshot is not None
                and not is_subagent_budget
                and (active_budget.has_limits or reconciled_snapshot.subagent_tokens > 0)
            ):
                yield ExecutionEvent(
                    EventType.BUDGET_UPDATE,
                    reconciled_snapshot.to_update_event_data(),
                )
            if active_budget.exhausted and (response.has_tool_calls or is_subagent_budget):
                for ev in _budget_exhausted_events():
                    yield ev
                return

        thought = (response.reasoning or (response.text if response.has_tool_calls else "")).strip()
        if thought:
            yield ExecutionEvent(EventType.THINKING, {"text": thought, "done": True})

        if response.has_tool_calls:
            # Any pending draft is a potential final response.  A tool call
            # re-enters evidence gathering, so neither a current preamble nor
            # an earlier length-continuation fragment may become durable text.
            for provision_id in active_provision_ids:
                yield _provisional_retract_event(provision_id, "tool_call_pending")
            active_provision_ids.clear()
            final_text_parts.clear()

        if response.finish_reason == "length" and response.has_tool_calls:
            # A length-limited tool call may have incomplete JSON arguments.
            # Never execute it or append a generic continuation prompt that
            # could change the requested action.
            # 上面的 has_tool_calls 分支已把草稿 retract（tool_call_pending），
            # 屏幕上的流式文本已被消费方删除；这里若再打 already_streamed
            # 标记，消费方会跳过渲染 → 文本落库但用户永远看不到。
            if response.text:
                yield _text_event(response.text)
            yield ExecutionEvent(EventType.INCOMPLETE, {
                "reason": "model_output_limit",
                "phase": "tool_call",
                "continuations": length_continuations,
            })
            return

        if response.has_tool_calls and response.finish_reason in {"content_filter", "other", "error"}:
            # 同上：草稿已 retract，不能再标 already_streamed。
            if response.text:
                yield _text_event(response.text)
            if response.finish_reason == "error":
                yield ExecutionEvent(EventType.FAILED, {"reason": "provider_finish_error"})
            else:
                yield ExecutionEvent(EventType.INCOMPLETE, {
                    "reason": (
                        "content_filter"
                        if response.finish_reason == "content_filter"
                        else "unknown_provider_finish_reason"
                    ),
                    "raw_finish_reason": response.raw_finish_reason,
                })
            return

        if not response.has_tool_calls:
            if response.text:
                final_text_parts.append((response.text, response_text_was_streamed))
            final_text, final_text_streamed = _final_text_delivery(final_text_parts)

            if response.finish_reason == "length":
                if (
                    length_continuations < MAX_LENGTH_CONTINUATIONS
                    and not (active_budget is not None and active_budget.exhausted)
                ):
                    length_continuations += 1
                    _append_length_continuation(
                        conversation,
                        response.text,
                        response.reasoning,
                        response.thinking_blocks,
                    )
                    continue
                if final_text:
                    for event in _final_text_events(
                        final_text,
                        streamed=final_text_streamed,
                        provision_ids=active_provision_ids,
                    ):
                        yield event
                    active_provision_ids.clear()
                if active_budget is not None and active_budget.exhausted:
                    for ev in _budget_exhausted_events():
                        yield ev
                    return
                yield ExecutionEvent(EventType.INCOMPLETE, {
                    "reason": "model_output_limit",
                    "continuations": length_continuations,
                })
                return

            if response.finish_reason == "content_filter":
                if active_provision_ids:
                    for provision_id in active_provision_ids:
                        yield _provisional_retract_event(provision_id, "content_filter")
                    active_provision_ids.clear()
                elif final_text:
                    yield _text_event(final_text, already_streamed=final_text_streamed)
                yield ExecutionEvent(EventType.INCOMPLETE, {"reason": "content_filter"})
                return

            if response.finish_reason == "error":
                for provision_id in active_provision_ids:
                    yield _provisional_retract_event(provision_id, "provider_finish_error")
                active_provision_ids.clear()
                yield ExecutionEvent(EventType.FAILED, {"reason": "provider_finish_error"})
                return

            if response.finish_reason == "other":
                if active_provision_ids:
                    for provision_id in active_provision_ids:
                        yield _provisional_retract_event(provision_id, "unknown_provider_finish_reason")
                    active_provision_ids.clear()
                elif final_text:
                    yield _text_event(final_text, already_streamed=final_text_streamed)
                yield ExecutionEvent(EventType.INCOMPLETE, {
                    "reason": "unknown_provider_finish_reason",
                    "raw_finish_reason": response.raw_finish_reason,
                })
                return

            if (
                not (active_budget is not None and active_budget.exhausted)
                and _should_repair_incomplete_final(
                    final_text,
                    had_successful_tool=had_successful_tool,
                    repair_count=incomplete_final_repairs,
                )
            ):
                for provision_id in active_provision_ids:
                    yield _provisional_retract_event(provision_id, "incomplete_final_repair")
                active_provision_ids.clear()
                incomplete_final_repairs += 1
                # 只追加本轮分片：更早的分片已由 _append_length_continuation
                # 写进 conversation，重复追加会让同一段文本在修复提示里出现
                # 两次。这条路径现在真的够得到 —— INCOMPLETE_FINAL_MAX_CHARS
                # 放宽后，一段续写过的文本可以同时是假结尾，交互由
                # test_a_continued_answer_can_still_be_repaired_without_duplication 锁住。
                _append_incomplete_final_repair(
                    conversation,
                    response.text,
                    response.reasoning,
                    response.thinking_blocks,
                )
                final_text_parts.clear()
                continue
            # Drain point B: if a steering message arrived while the model was
            # generating its final answer, fold it in and continue (up to cap)
            # instead of silently dropping it.
            steering_inbox = current_steering_inbox()
            if (
                not (active_budget is not None and active_budget.exhausted)
                and steering_inbox is not None
                and steering_inbox.has_pending()
                and steering_continuations < MAX_STEERING_CONTINUATIONS
            ):
                steered = steering_inbox.drain()
                if steered:
                    steering_continuations += 1
                    for provision_id in active_provision_ids:
                        yield _provisional_retract_event(provision_id, "steering_redirect")
                    active_provision_ids.clear()
                    # Append only this round's fragment (response.text): any
                    # earlier length-continuation fragments were already written
                    # to conversation by _append_length_continuation.
                    if response.text or response.thinking_blocks:
                        conversation.append(
                            _assistant_turn(
                                response.text,
                                response.reasoning,
                                response.thinking_blocks,
                            )
                        )
                    final_text_parts.clear()
                    conversation.append({
                        "role": "user",
                        "content": format_steering_message(steered),
                    })
                    yield ExecutionEvent(EventType.STEERING_APPLIED, {
                        "steer_ids": [item.steer_id for item in steered],
                        "count": len(steered),
                        "items": [
                            {"steer_id": item.steer_id, "content": item.content}
                            for item in steered
                        ],
                        "iteration": productive_iters,
                    })
                    continue

            if final_text:
                for event in _final_text_events(
                    final_text,
                    streamed=final_text_streamed,
                    provision_ids=active_provision_ids,
                ):
                    yield event
                active_provision_ids.clear()
            else:
                # A successful tool call is evidence gathering, not a valid
                # chat completion.  The caller still needs a final assistant
                # response to render and persist.
                yield ExecutionEvent(EventType.INCOMPLETE, {"reason": "empty_model_response"})
            return

        policy.begin_round()
        assistant_message = _assistant_turn(
            response.text, response.reasoning, response.thinking_blocks
        )
        assistant_message["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.name, "arguments": json.dumps(tc.arguments, ensure_ascii=False)},
            }
            for tc in response.tool_calls
        ]
        conversation.append(assistant_message)

        round_had_success = False
        round_had_failure = False
        round_had_preflight = False
        deferred_round_notes: list[dict[str, str]] = []
        pending_batch: list[PreparedReadCall] = []
        pending_batch_has_local = False
        pending_bucket_counts: dict[tuple[str, str], int] = {}
        early_stop_reason: str | None = None

        def _build_result_event(
            *,
            raw_id: str,
            call: ToolCall,
            result,
            granted_approval_id: str | None = None,
            batch_id: str | None = None,
        ) -> dict[str, object]:
            event_payload: dict[str, object] = {
                "id": raw_id,
                "name": call.name,
                "error": result.is_error,
                "blocked": False,
                "preflight": False,
                # Evidence binding: hash the FULL result (content is truncated
                # below for transport) so a gate verdict can be checked against
                # the exact output this call produced.  Only the hash is stored.
                "result_hash": tool_result_hash(
                    tool_name=call.name,
                    call_id=result.call_id,
                    arguments=call.arguments,
                    content=result.content,
                    is_error=result.is_error,
                ),
                "content": result.content[:200],
                "error_kind": result.error_kind,
                "retryable": result.retryable,
                "timed_out": result.timed_out,
                "side_effect_status": result.side_effect_status,
                "metadata": result.metadata,
            }
            if granted_approval_id is not None:
                event_payload["approval_outcome"] = "granted"
                event_payload["approval_id"] = granted_approval_id
            if batch_id is not None:
                event_payload["batch_id"] = batch_id
                event_payload["parallel"] = True
            return event_payload

        async def _flush_pending_batch() -> AsyncGenerator[ExecutionEvent, None]:
            nonlocal pending_batch, pending_batch_has_local
            nonlocal round_had_success, round_had_failure, had_successful_tool
            nonlocal consecutive_errors, last_error_key, identical_error_count
            nonlocal early_stop_reason

            if not pending_batch:
                return

            batch = pending_batch
            pending_batch = []
            pending_batch_has_local = False
            pending_bucket_counts.clear()

            is_parallel = len(batch) > 1
            batch_id = uuid4().hex[:12] if is_parallel else None

            for item in batch:
                start_data: dict[str, object] = {
                    "name": item.raw_name,
                    "id": item.raw_id,
                    "arguments": item.call.arguments,
                }
                if batch_id is not None:
                    start_data["batch_id"] = batch_id
                    start_data["parallel"] = True
                yield ExecutionEvent(EventType.TOOL_CALL_START, start_data)

            outcomes_by_slot: dict[int, BatchExecutionOutcome] = {}
            recorded_slots: set[int] = set()
            active_ctx = current_approval_context()
            active_run_id = active_ctx[1] if active_ctx is not None else ""

            def _record_post_exec_for_slot(slot: int, outcome: BatchExecutionOutcome) -> None:
                if slot in recorded_slots:
                    return
                recorded_slots.add(slot)
                if not outcome.result.is_error:
                    policy.record_tool_success(outcome.item.call)
                if tool_guard is not None and hasattr(tool_guard, "record_post_execution"):
                    tool_guard.record_post_execution(
                        outcome.item.call,
                        outcome.result,
                        run_id=active_run_id,
                    )

            rem_wall, budget_expired = _remaining_wall_budget()
            if budget_expired:
                early_stop_reason = "__budget_exhausted__"
                for ev in _budget_exhausted_events():
                    yield ev
                return

            try:
                async with asyncio.timeout(rem_wall):
                    if not is_parallel:
                        item = batch[0]
                        with tool_registry.authorize_execution(
                            item.call,
                            approval_id=None,
                            approval_scope=item.decision.approval_scope,
                        ):
                            result = await tool_registry.execute(item.call)
                        warnings = (
                            await hook_registry.run_post_hooks(
                                item.call.name,
                                item.call.arguments,
                                result,
                            )
                            if hook_registry is not None
                            else []
                        )
                        outcome = BatchExecutionOutcome(
                            slot=item.slot,
                            item=item,
                            result=result,
                            warnings=warnings,
                        )
                        outcomes_by_slot[outcome.slot] = outcome
                        yield ExecutionEvent(
                            EventType.TOOL_CALL_RESULT,
                            _build_result_event(
                                raw_id=item.raw_id,
                                call=item.call,
                                result=result,
                            ),
                        )
                    else:
                        async with aclosing(
                            execute_read_batch(
                                batch,
                                tool_registry=tool_registry,
                                hook_registry=hook_registry,
                                max_parallel=MAX_PARALLEL_READ_TOOLS,
                            )
                        ) as batch_outcomes:
                            async for outcome in batch_outcomes:
                                outcomes_by_slot[outcome.slot] = outcome
                                yield ExecutionEvent(
                                    EventType.TOOL_CALL_RESULT,
                                    _build_result_event(
                                        raw_id=outcome.item.raw_id,
                                        call=outcome.item.call,
                                        result=outcome.result,
                                        batch_id=batch_id,
                                    ),
                                )

                for slot in sorted(outcomes_by_slot):
                    outcome = outcomes_by_slot[slot]
                    item = outcome.item
                    result = outcome.result

                    # Update repeat-sensitive counters and SessionTaintStore in
                    # deterministic slot order (including is_error=True paths).
                    _record_post_exec_for_slot(slot, outcome)
                    _record_outcome(
                        item.raw_id,
                        item.call.name,
                        item.call.arguments,
                        succeeded=not result.is_error,
                        side_effect_status=result.side_effect_status,
                    )

                    if outcome.warnings:
                        deferred_round_notes.append({
                            "role": "system",
                            "content": "\n\n".join(outcome.warnings),
                        })

                    tool_msgs = _tool_result_messages(
                        item.call.name, result.call_id, result.content, is_error=result.is_error,
                    )
                    conversation.append(tool_msgs[0])
                    deferred_round_notes.extend(tool_msgs[1:])

                    if result.is_error:
                        round_had_failure = True
                        consecutive_errors += 1
                        if early_stop_reason is None:
                            if _repeats_of(f"{item.raw_name}:{result.content[:120]}") >= MAX_IDENTICAL_TOOL_ERRORS:
                                early_stop_reason = "identical_tool_error_loop"
                            elif consecutive_errors >= 3:
                                deferred_round_notes.append({"role": "system", "content": TOOL_FAILURE_HINT})
                                consecutive_errors = 0
                    else:
                        round_had_success = True
                        had_successful_tool = True
                        consecutive_errors = 0
                        _clear_error_streak(item.raw_name)
                        repeat_key = _repeat_key(item.raw_name, item.call.arguments)
                        repeat_counts[repeat_key] = repeat_counts.get(repeat_key, 0) + 1
                        if (
                            repeat_counts[repeat_key] >= REPEATED_SUCCESS_WARN_THRESHOLD
                            and repeat_key not in repeat_warned
                        ):
                            repeat_warned.add(repeat_key)
                            deferred_round_notes.append({
                                "role": "system",
                                "content": repeated_success_prompt(
                                    item.raw_name, repeat_counts[repeat_key]
                                ),
                            })
            except TimeoutError:
                if active_budget is not None:
                    active_budget.trip("wall_seconds")
                    early_stop_reason = "__budget_exhausted__"
                else:
                    raise
            finally:
                # M2: If the batch is cancelled or raises mid-way, still record
                # post-execution taint/repeat state for any already-completed
                # reads in deterministic slot order so taint is never dropped.
                for slot in sorted(outcomes_by_slot):
                    _record_post_exec_for_slot(slot, outcomes_by_slot[slot])

            if early_stop_reason == "__budget_exhausted__":
                for ev in _budget_exhausted_events():
                    yield ev
            elif early_stop_reason is not None:
                yield ExecutionEvent(
                    EventType.TEXT_DELTA,
                    {"text": budget_exhausted_message(TOOL_FAILURE_BUDGET_MESSAGE)},
                )
                yield ExecutionEvent(EventType.INCOMPLETE, {"reason": early_stop_reason})

        for slot_index, tc in enumerate(response.tool_calls):
            _, budget_expired = _remaining_wall_budget()
            if budget_expired:
                for ev in _budget_exhausted_events():
                    yield ev
                return

            # If mid-turn user steering arrived while an earlier tool in this
            # multi-tool turn was running, skip remaining unstarted calls and
            # preserve protocol pairing so Drain point A can re-plan immediately.
            if slot_index > 0:
                live_steering = current_steering_inbox()
                if live_steering is not None and live_steering.has_pending():
                    if pending_batch:
                        skipped_batch = pending_batch
                        pending_batch = []
                        pending_batch_has_local = False
                        pending_bucket_counts.clear()
                        for skipped_item in skipped_batch:
                            skip_msg = "[SKIPPED: superseded by user steering]"
                            conversation.append({
                                "role": "tool",
                                "tool_call_id": skipped_item.call.id,
                                "content": skip_msg,
                            })
                            yield ExecutionEvent(EventType.TOOL_CALL_START, {
                                "name": skipped_item.raw_name,
                                "id": skipped_item.raw_id,
                                "arguments": skipped_item.call.arguments,
                            })
                            yield ExecutionEvent(EventType.TOOL_CALL_RESULT, {
                                "id": skipped_item.raw_id,
                                "name": skipped_item.raw_name,
                                "error": False,
                                "blocked": True,
                                "preflight": False,
                                "reason": "superseded by user steering",
                                "content": skip_msg,
                            })
                    skip_msg = "[SKIPPED: superseded by user steering]"
                    conversation.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": skip_msg,
                    })
                    yield ExecutionEvent(EventType.TOOL_CALL_START, {
                        "name": tc.name,
                        "id": tc.id,
                        "arguments": tc.arguments,
                    })
                    yield ExecutionEvent(EventType.TOOL_CALL_RESULT, {
                        "id": tc.id,
                        "name": tc.name,
                        "error": False,
                        "blocked": True,
                        "preflight": False,
                        "reason": "superseded by user steering",
                        "content": skip_msg,
                    })
                    continue

            if tc.malformed_error:
                async with aclosing(_flush_pending_batch()) as batch_events:
                    async for ev in batch_events:
                        yield ev
                if early_stop_reason is not None:
                    return
                err_content = f"Error: {tc.malformed_error}"
                conversation.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": err_content,
                })
                yield ExecutionEvent(EventType.TOOL_CALL_START, {
                    "name": tc.name,
                    "id": tc.id,
                    "arguments": {},
                })
                yield ExecutionEvent(EventType.TOOL_CALL_RESULT, {
                    "id": tc.id,
                    "name": tc.name,
                    "error": True,
                    "blocked": False,
                    "preflight": False,
                    "content": err_content[:200],
                    "error_kind": "invalid_arguments",
                    "retryable": True,
                    "timed_out": False,
                    "side_effect_status": "none",
                    "metadata": {},
                })
                round_had_failure = True
                consecutive_errors += 1
                if _repeats_of(f"{tc.name}:{err_content[:120]}") >= MAX_IDENTICAL_TOOL_ERRORS:
                    yield ExecutionEvent(
                        EventType.TEXT_DELTA,
                        {"text": budget_exhausted_message(TOOL_FAILURE_BUDGET_MESSAGE)},
                    )
                    yield ExecutionEvent(EventType.INCOMPLETE, {
                        "reason": "identical_tool_error_loop",
                    })
                    return
                if consecutive_errors >= 3:
                    deferred_round_notes.append({"role": "system", "content": TOOL_FAILURE_HINT})
                    consecutive_errors = 0
                continue

            if lazy_tool_schemas and tc.name == _TOOL_SCHEMA_LOADER:
                async with aclosing(_flush_pending_batch()) as batch_events:
                    async for ev in batch_events:
                        yield ev
                if early_stop_reason is not None:
                    return
                requested_name, schema, error = _requested_tool_schema(
                    tool_registry, tc.arguments,
                )
                content = (
                    json.dumps(schema, ensure_ascii=False, sort_keys=True)
                    if schema is not None
                    else f"Error: {error}"
                )
                conversation.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": content,
                })
                yield ExecutionEvent(EventType.TOOL_CALL_START, {
                    "name": tc.name,
                    "id": tc.id,
                    "arguments": tc.arguments,
                })
                yield ExecutionEvent(EventType.TOOL_CALL_RESULT, {
                    "id": tc.id,
                    "name": tc.name,
                    "error": schema is None,
                    "blocked": False,
                    "preflight": False,
                    "content": content[:200],
                    "error_kind": "tool_unavailable" if schema is None else None,
                    "retryable": False,
                    "timed_out": False,
                    "side_effect_status": "none",
                    "metadata": {},
                })
                if schema is None:
                    round_had_failure = True
                    consecutive_errors += 1
                else:
                    assert requested_name is not None
                    visible_tool_names.add(requested_name)
                    if tools is None:
                        tools = [_tool_schema_loader_definition(), schema]
                    elif not any(
                        isinstance(candidate.get("function"), dict)
                        and candidate["function"].get("name") == requested_name
                        for candidate in tools
                    ):
                        # Provider adapters may retain the argument list for
                        # diagnostics; replace rather than mutate it so a past
                        # request remains an accurate snapshot of its tools.
                        tools = [*tools, schema]
                    # Loading a schema consumes an iteration, but is not an
                    # evidence-gathering tool success: a following text answer
                    # is still valid even when no operational tool ran.
                    round_had_success = True
                    consecutive_errors = 0
                continue

            call = tool_registry.normalize_call(
                ToolCall(
                    id=tc.id,
                    name=tc.name,
                    arguments=tc.arguments,
                )
            )

            # Lazy schemas exist to keep large JSON contracts out of the stable
            # prompt prefix; they are not a permission boundary.  A model that
            # calls a tool by name without first loading its schema is asking
            # for a capability the profile/identity allowlist already grants, so
            # complete the handshake here.  Reporting it as ``Tool disabled``
            # read as terminal and made runs abandon a working tool for the rest
            # of the conversation.  ``_requested_tool_schema`` resolves through
            # ``get_schemas``, so a pipeline-scoped registry still refuses a
            # capability its node never had.
            if lazy_tool_schemas and call.name not in visible_tool_names:
                loaded_name, loaded_schema, _ = _requested_tool_schema(
                    tool_registry, {"name": call.name},
                )
                if loaded_schema is not None and loaded_name is not None:
                    visible_tool_names.add(loaded_name)
                    tools = [*(tools or []), loaded_schema]

            # ``render_ui`` is an engine-owned presentation capability. It is
            # deliberately not executed like a provider tool: rendering it
            # cannot write files, call the network, or make arbitrary JSON a
            # client-side component tree. The validated event is sent only to
            # clients that explicitly understand the smith-ui contract.
            if call.name == "render_ui":
                async with aclosing(_flush_pending_batch()) as batch_events:
                    async for ev in batch_events:
                        yield ev
                if early_stop_reason is not None:
                    return
                if call.name not in visible_tool_names:
                    conversation.append({
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": "Error: render_ui is disabled for this agent",
                    })
                    yield ExecutionEvent(EventType.TOOL_CALL_START, {
                        "name": call.name,
                        "id": tc.id,
                        "arguments": call.arguments,
                    })
                    yield ExecutionEvent(EventType.TOOL_CALL_RESULT, {
                        "id": tc.id,
                        "error": True,
                        "blocked": False,
                        "preflight": False,
                        "content": "render_ui is disabled for this agent",
                    })
                    round_had_failure = True
                    consecutive_errors += 1
                    continue

                decision = policy.evaluate(call)
                if not decision.allowed:
                    conversation.append({"role": "tool", "tool_call_id": call.id, "content": decision.observation})
                    yield ExecutionEvent(EventType.TOOL_CALL_START, {
                        "name": call.name,
                        "id": tc.id,
                        "arguments": call.arguments,
                    })
                    yield ExecutionEvent(EventType.TOOL_CALL_RESULT, {
                        "id": tc.id,
                        "error": False,
                        "blocked": True,
                        "preflight": False,
                        "reason": decision.reason,
                    })
                    round_had_failure = True
                    consecutive_errors += 1
                    continue

                validated = validate_smith_ui_call(
                    call.arguments,
                    working_dir=tool_registry.working_directory,
                )
                if not validated.ok or validated.payload is None:
                    reason = validated.reason or "Invalid smith-ui payload"
                    conversation.append({"role": "tool", "tool_call_id": call.id, "content": f"Error: {reason}"})
                    yield ExecutionEvent(EventType.SMITH_UI_FALLBACK, smith_ui_fallback(call.arguments, reason))
                    round_had_failure = True
                    consecutive_errors += 1
                    continue

                conversation.append({
                    "role": "tool",
                    "tool_call_id": call.id,
                    "content": "Smith UI rendered successfully. Do not repeat its contents as raw JSON.",
                })
                yield ExecutionEvent(EventType.SMITH_UI, validated.payload)
                round_had_success = True
                had_successful_tool = True
                consecutive_errors = 0
                _clear_error_streak("render_ui")
                continue

            # A node-scoped registry deliberately hides capabilities that are
            # not part of this stage.  Reject a hallucinated or disabled call
            # before ToolPolicy sees it: a capability that cannot execute must
            # never turn into an approval request merely because it exists in
            # the broader identity-level registry.
            if call.name not in visible_tool_names:
                async with aclosing(_flush_pending_batch()) as batch_events:
                    async for ev in batch_events:
                        yield ev
                if early_stop_reason is not None:
                    return
                unavailable_message = getattr(
                    tool_registry,
                    "unavailable_tool_message",
                    None,
                )
                content = (
                    unavailable_message(call.name)
                    if callable(unavailable_message)
                    else f"Tool disabled: {call.name}"
                )
                conversation.append({
                    "role": "tool",
                    "tool_call_id": call.id,
                    "content": content,
                })
                yield ExecutionEvent(EventType.TOOL_CALL_START, {
                    "name": tc.name,
                    "id": tc.id,
                    "arguments": call.arguments,
                })
                yield ExecutionEvent(EventType.TOOL_CALL_RESULT, {
                    "id": tc.id,
                    "error": True,
                    "blocked": False,
                    "preflight": False,
                    "content": content[:200],
                    "error_kind": "tool_disabled",
                    "retryable": False,
                    "timed_out": False,
                    "side_effect_status": "none",
                    "metadata": {},
                })
                round_had_failure = True
                consecutive_errors += 1
                if _repeats_of(f"{tc.name}:{content[:120]}") >= MAX_IDENTICAL_TOOL_ERRORS:
                    yield ExecutionEvent(
                        EventType.TEXT_DELTA,
                        {"text": budget_exhausted_message(TOOL_FAILURE_BUDGET_MESSAGE)},
                    )
                    yield ExecutionEvent(EventType.INCOMPLETE, {
                        "reason": "identical_tool_error_loop",
                    })
                    return
                if consecutive_errors >= 3:
                    deferred_round_notes.append({"role": "system", "content": TOOL_FAILURE_HINT})
                    consecutive_errors = 0
                continue

            defn = tool_registry.definitions().get(call.name)
            parallel_candidate = is_statically_parallel_readable(call.name, defn)
            is_net = is_network_or_egress_tool(defn)

            # Barrier 1: any non-parallel-readable tool (write, execute, serial,
            # private-data reader) flushes pending reads BEFORE policy.evaluate().
            if not parallel_candidate:
                async with aclosing(_flush_pending_batch()) as batch_events:
                    async for ev in batch_events:
                        yield ev
                if early_stop_reason is not None:
                    return
            # Barrier 2 (Cross-tool taint race protection): local read batches
            # MUST flush and complete record_post_execution (including is_error)
            # BEFORE any network/egress tool or taint-dependent declarative rule
            # is preflight-evaluated.
            elif pending_batch and pending_batch_has_local and (
                is_net
                or (
                    tool_guard is not None
                    and hasattr(tool_guard, "is_taint_sensitive_if_tainted")
                    and tool_guard.is_taint_sensitive_if_tainted(call)
                )
            ):
                async with aclosing(_flush_pending_batch()) as batch_events:
                    async for ev in batch_events:
                        yield ev
                if early_stop_reason is not None:
                    return
            # Barrier 3 (RepeatGuard accuracy): flush pending batch before a
            # call that could reach or cross repeat_guard.threshold.
            elif pending_batch and tool_guard is not None and hasattr(tool_guard, "repeat_guard_headroom"):
                headroom_info = tool_guard.repeat_guard_headroom(call)
                if headroom_info is not None:
                    bucket_key, headroom = headroom_info
                    if pending_bucket_counts.get(bucket_key, 0) >= headroom:
                        async with aclosing(_flush_pending_batch()) as batch_events:
                            async for ev in batch_events:
                                yield ev
                        if early_stop_reason is not None:
                            return

            preflight_decision = None
            if parallel_candidate:
                preflight_decision = policy.evaluate(call)
                if preflight_decision.allowed:
                    pre_allowed = True
                    pre_denial_reason: str | None = None
                    if hook_registry is not None:
                        pre_allowed, pre_denial_reason = await hook_registry.run_pre_hooks(
                            call.name,
                            call.arguments,
                        )
                    if pre_allowed:
                        pending_batch.append(
                            PreparedReadCall(
                                slot=slot_index,
                                raw_id=tc.id,
                                raw_name=tc.name,
                                call=call,
                                decision=preflight_decision,
                                is_network=is_net,
                            )
                        )
                        if not is_net:
                            pending_batch_has_local = True
                        if tool_guard is not None and hasattr(tool_guard, "repeat_guard_headroom"):
                            headroom_info = tool_guard.repeat_guard_headroom(call)
                            if headroom_info is not None:
                                bk = headroom_info[0]
                                pending_bucket_counts[bk] = pending_bucket_counts.get(bk, 0) + 1
                        continue
                    # PreToolHook denied a parallel-readable call: flush prior
                    # batch first, then report denial in deterministic order.
                    async with aclosing(_flush_pending_batch()) as batch_events:
                        async for ev in batch_events:
                            yield ev
                    if early_stop_reason is not None:
                        return
                    yield ExecutionEvent(EventType.TOOL_CALL_START, {
                        "name": tc.name,
                        "id": tc.id,
                        "arguments": call.arguments,
                    })
                    denial = pre_denial_reason or "Blocked by pre-tool hook"
                    _record_outcome(tc.id, call.name, call.arguments, succeeded=False)
                    conversation.append({
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": f"[BLOCKED] {denial}",
                    })
                    deferred_round_notes.append({"role": "system", "content": tool_blocked_prompt()})
                    yield ExecutionEvent(EventType.TOOL_CALL_RESULT, {
                        "id": tc.id,
                        "error": True,
                        "blocked": True,
                        "preflight": False,
                        "reason": denial,
                    })
                    round_had_failure = True
                    consecutive_errors += 1
                    if _repeats_of(f"{tc.name}:{denial[:120]}") >= MAX_IDENTICAL_TOOL_ERRORS:
                        yield ExecutionEvent(
                            EventType.TEXT_DELTA,
                            {"text": budget_exhausted_message(TOOL_FAILURE_BUDGET_MESSAGE)},
                        )
                        yield ExecutionEvent(EventType.INCOMPLETE, {
                            "reason": "identical_tool_error_loop",
                        })
                        return
                    if consecutive_errors >= 3:
                        deferred_round_notes.append({"role": "system", "content": TOOL_FAILURE_HINT})
                        consecutive_errors = 0
                    continue
                # Policy blocked/challenged/approval_required: flush prior reads
                # before handling this barrier call serially.
                async with aclosing(_flush_pending_batch()) as batch_events:
                    async for ev in batch_events:
                        yield ev
                if early_stop_reason is not None:
                    return

            granted_approval_id: str | None = None
            yield ExecutionEvent(EventType.TOOL_CALL_START, {"name": tc.name, "id": tc.id, "arguments": call.arguments})

            decision = preflight_decision if preflight_decision is not None else policy.evaluate(call)
            if not decision.allowed:
                if decision.challenged:
                    conversation.append({"role": "tool", "tool_call_id": call.id, "content": decision.observation})
                    yield ExecutionEvent(EventType.TOOL_CALL_RESULT, {
                        "id": tc.id,
                        "error": False,
                        "blocked": False,
                        "preflight": True,
                        "reason": decision.reason,
                        "level": decision.level.value,
                    })
                    round_had_preflight = True
                    continue
                if decision.approval_required:
                    approval_context = current_approval_context()
                    if approval_context is not None:
                        broker, run_id = approval_context
                        arguments_summary = summarize_arguments(call.arguments)
                        definition = tool_registry.definitions().get(call.name)
                        presentation = build_approval_presentation(
                            call.name,
                            decision.level.value,
                            decision.reason,
                            arguments_summary,
                            tool_description=definition.description if definition else "",
                            scope=decision.approval_scope,
                            taint_sources=decision.taint_sources,
                            repeat_count=decision.repeat_count,
                            rule_id=decision.rule_id,
                        )
                        approval_request = broker.open(
                            ApprovalRequest(
                                approval_id=uuid4().hex,
                                run_id=run_id,
                                tool_name=call.name,
                                level=decision.level.value,
                                reason=decision.reason,
                                arguments_summary=arguments_summary,
                                scope=decision.approval_scope,
                                risk=decision.risk,
                                presentation=presentation,
                                rule_id=decision.rule_id,
                                taint_sources=decision.taint_sources,
                                repeat_count=decision.repeat_count,
                            )
                        )
                        approval_event_data: dict[str, object] = {
                            "id": tc.id,
                            "error": False,
                            "blocked": True,
                            "preflight": False,
                            "reason": approval_request.reason,
                            "level": approval_request.level,
                            "needs_confirmation": True,
                            "approval_required": True,
                            "approval_id": approval_request.approval_id,
                            "tool": approval_request.tool_name,
                            "arguments": approval_request.arguments_summary,
                            "risk": approval_request.risk.value if approval_request.risk is not None else None,
                            "presentation": presentation.to_dict(),
                            "scope": (
                                approval_request.scope.to_dict()
                                if approval_request.scope is not None
                                else None
                            ),
                        }
                        if decision.rule_id:
                            approval_event_data["rule_id"] = decision.rule_id
                        if decision.taint_sources:
                            approval_event_data["taint_sources"] = list(decision.taint_sources)
                        if decision.repeat_count >= 2:
                            approval_event_data["repeat_count"] = decision.repeat_count
                        yield ExecutionEvent(EventType.TOOL_CALL_RESULT, approval_event_data)
                        wait_timeout: float = DEFAULT_APPROVAL_TIMEOUT_SECONDS
                        clamped_by_wall_budget = False
                        if active_budget is not None:
                            rem_wall = active_budget.remaining_wall_seconds()
                            if rem_wall is not None:
                                if rem_wall <= 0.0:
                                    broker.resolve(run_id, approval_request.approval_id, False)
                                    active_budget.trip("wall_seconds")
                                    for ev in _budget_exhausted_events():
                                        yield ev
                                    return
                                if rem_wall < wait_timeout:
                                    wait_timeout = rem_wall
                                    clamped_by_wall_budget = True
                        try:
                            approved = await broker.wait(
                                approval_request,
                                timeout_seconds=wait_timeout,
                            )
                            denial = "User denied approval"
                            approval_outcome = "denied"
                        except ApprovalTimeoutError:
                            if (
                                clamped_by_wall_budget
                                and active_budget is not None
                                and (
                                    active_budget.remaining_wall_seconds() is not None
                                    and (active_budget.remaining_wall_seconds() or 0.0) <= 0.1
                                )
                            ):
                                active_budget.trip("wall_seconds")
                                for ev in _budget_exhausted_events():
                                    yield ev
                                return
                            approved = False
                            denial = "Approval timed out"
                            approval_outcome = "timed_out"
                        if approved:
                            # The hard guard already passed. Continue with the
                            # exact suspended call instead of asking the model
                            # to recreate it and risking a duplicate side effect.
                            granted_approval_id = approval_request.approval_id
                        else:
                            _record_outcome(tc.id, call.name, call.arguments, succeeded=False)
                            conversation.append({
                                "role": "tool",
                                "tool_call_id": call.id,
                                "content": f"[BLOCKED] {denial}",
                            })
                            deferred_round_notes.append({"role": "system", "content": tool_blocked_prompt()})
                            yield ExecutionEvent(EventType.TOOL_CALL_RESULT, {
                                "id": tc.id,
                                "error": False,
                                "blocked": True,
                                "preflight": False,
                                "reason": denial,
                                "level": decision.level.value,
                                "needs_confirmation": False,
                                "approval_id": approval_request.approval_id,
                                "approval_outcome": approval_outcome,
                                "risk": decision.risk.value,
                            })
                            round_had_failure = True
                            consecutive_errors += 1
                            # 没有拒绝记忆：模型重发同一调用就再弹一次审批窗、
                            # 再等最长 300 秒。"Approval timed out" 读起来像瞬时
                            # 故障，天然诱导重试 —— 无人值守时整个 run 就这么挂
                            # 到恢复上限。同错熔断和其它三条拒绝路径一致。
                            if _repeats_of(
                                f"{tc.name}:{denial[:120]}"
                            ) >= MAX_IDENTICAL_TOOL_ERRORS:
                                yield ExecutionEvent(
                                    EventType.TEXT_DELTA,
                                    {"text": budget_exhausted_message(
                                        TOOL_FAILURE_BUDGET_MESSAGE
                                    )},
                                )
                                yield ExecutionEvent(EventType.INCOMPLETE, {
                                    "reason": "identical_tool_error_loop",
                                })
                                return
                            continue
                    else:
                        conversation.append({"role": "tool", "tool_call_id": call.id, "content": decision.observation})
                        deferred_round_notes.append({"role": "system", "content": tool_blocked_prompt()})
                        yield ExecutionEvent(EventType.TOOL_CALL_RESULT, {
                            "id": tc.id,
                            "error": False,
                            "blocked": True,
                            "preflight": False,
                            "reason": "Approval broker unavailable",
                            "level": decision.level.value,
                            "needs_confirmation": True,
                            "risk": decision.risk.value,
                        })
                        round_had_failure = True
                        consecutive_errors += 1
                        continue
                else:
                    conversation.append({"role": "tool", "tool_call_id": call.id, "content": decision.observation})
                    deferred_round_notes.append({"role": "system", "content": tool_blocked_prompt()})
                    yield ExecutionEvent(EventType.TOOL_CALL_RESULT, {
                        "id": tc.id,
                        "error": False,
                        "blocked": True,
                        "preflight": False,
                        "reason": decision.reason,
                        "level": decision.level.value,
                        "needs_confirmation": decision.needs_confirmation,
                        "risk": decision.risk.value,
                    })
                    round_had_failure = True
                    consecutive_errors += 1
                    if consecutive_errors >= 3:
                        deferred_round_notes.append({"role": "system", "content": TOOL_FAILURE_HINT})
                        consecutive_errors = 0
                    continue

            # ========== PreToolUse Hook 检查 ==========
            if hook_registry is not None:
                allowed, denial_reason = await hook_registry.run_pre_hooks(
                    call.name,
                    call.arguments
                )
                if not allowed:
                    # Pre Hook 阻止了工具执行。
                    # 每个 assistant.tool_calls 条目都必须有配对的 tool 结果消息，
                    # 否则**下一次**请求整个被 provider 拒收（OpenAI 400；Anthropic
                    # "tool_use ids were found without tool_result blocks"）。这条
                    # 分支曾是本循环里唯一漏掉配对的阻断路径，而 config-protection
                    # 是默认开启的 PreToolHook —— 编辑 pyproject.toml / tsconfig.json
                    # 就会走到这里。
                    denial = denial_reason or "Blocked by pre-tool hook"
                    _record_outcome(tc.id, call.name, call.arguments, succeeded=False)
                    conversation.append({
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": f"[BLOCKED] {denial}",
                    })
                    deferred_round_notes.append({"role": "system", "content": tool_blocked_prompt()})
                    blocked_event: dict[str, object] = {
                        "id": tc.id,
                        "error": True,
                        "blocked": True,
                        "preflight": False,
                        "reason": denial,
                    }
                    if granted_approval_id is not None:
                        # The call already passed the approval gate; carry the
                        # resolution so run state leaves WAITING_APPROVAL
                        # instead of staying stuck with a stale approval_id.
                        blocked_event["approval_id"] = granted_approval_id
                        blocked_event["approval_outcome"] = "granted"
                    yield ExecutionEvent(EventType.TOOL_CALL_RESULT, blocked_event)
                    round_had_failure = True
                    consecutive_errors += 1
                    # A hook that denies the same call every round is a loop the
                    # other error paths already bound; without this the model can
                    # retry a permanently-blocked edit until the whole iteration
                    # budget is gone.
                    if _repeats_of(f"{tc.name}:{denial[:120]}") >= MAX_IDENTICAL_TOOL_ERRORS:
                        yield ExecutionEvent(
                            EventType.TEXT_DELTA,
                            {"text": budget_exhausted_message(TOOL_FAILURE_BUDGET_MESSAGE)},
                        )
                        yield ExecutionEvent(EventType.INCOMPLETE, {
                            "reason": "identical_tool_error_loop",
                        })
                        return
                    if consecutive_errors >= 3:
                        deferred_round_notes.append({"role": "system", "content": TOOL_FAILURE_HINT})
                        consecutive_errors = 0
                    continue

            with tool_registry.authorize_execution(
                call,
                approval_id=granted_approval_id,
                approval_scope=decision.approval_scope,
            ):
                from engine.execution.subagent import use_subagent_progress_callback
                from engine.sandbox import use_output_delta_callback

                live_queue: asyncio.Queue[ExecutionEvent] = asyncio.Queue(maxsize=128)
                streamed_chars = 0
                _max_stream_chars = 65_536

                def _enqueue_output_delta(stream_name: str, chunk_text: str) -> None:
                    nonlocal streamed_chars
                    if not chunk_text or streamed_chars >= _max_stream_chars:
                        return
                    remaining = _max_stream_chars - streamed_chars
                    clipped = chunk_text[:remaining]
                    streamed_chars += len(clipped)
                    try:
                        live_queue.put_nowait(
                            ExecutionEvent(
                                EventType.TOOL_OUTPUT_DELTA,
                                {
                                    "id": tc.id,
                                    "name": call.name,
                                    "stream": stream_name,
                                    "delta": clipped,
                                },
                            )
                        )
                    except asyncio.QueueFull:
                        pass

                def _enqueue_subagent_progress(payload: dict) -> None:
                    event_data = dict(payload)
                    event_data.setdefault("call_id", tc.id)
                    try:
                        live_queue.put_nowait(
                            ExecutionEvent(EventType.SUBAGENT_PROGRESS, event_data)
                        )
                    except asyncio.QueueFull:
                        pass

                async def _run_serial_tool() -> ToolResult:
                    with (
                        use_output_delta_callback(_enqueue_output_delta),
                        use_subagent_progress_callback(_enqueue_subagent_progress),
                    ):
                        return await tool_registry.execute(call)

                rem_wall, budget_expired = _remaining_wall_budget()
                if budget_expired:
                    for ev in _budget_exhausted_events():
                        yield ev
                    return

                exec_task = asyncio.create_task(_run_serial_tool())
                get_task: asyncio.Task[ExecutionEvent] | None = None
                try:
                    async with asyncio.timeout(rem_wall):
                        while not exec_task.done():
                            get_task = asyncio.create_task(live_queue.get())
                            done_set, _ = await asyncio.wait(
                                {exec_task, get_task},
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            if get_task in done_set:
                                yield get_task.result()
                                get_task = None
                            else:
                                get_task.cancel()
                                try:
                                    await get_task
                                except asyncio.CancelledError:
                                    pass
                                get_task = None
                        while not live_queue.empty():
                            yield live_queue.get_nowait()
                        result = await exec_task
                except TimeoutError:
                    if get_task is not None and not get_task.done():
                        get_task.cancel()
                        try:
                            await get_task
                        except BaseException:
                            pass
                    if not exec_task.done():
                        exec_task.cancel()
                        try:
                            await exec_task
                        except BaseException:
                            pass
                    if active_budget is not None:
                        active_budget.trip("wall_seconds")
                        for ev in _budget_exhausted_events():
                            yield ev
                        return
                    raise
                except BaseException:
                    if get_task is not None and not get_task.done():
                        get_task.cancel()
                        try:
                            await get_task
                        except BaseException:
                            pass
                    if not exec_task.done():
                        exec_task.cancel()
                        try:
                            await exec_task
                        except BaseException:
                            pass
                    raise

            _record_outcome(
                tc.id,
                call.name,
                call.arguments,
                succeeded=not result.is_error,
                side_effect_status=result.side_effect_status,
            )

            # Immediately update repeat-sensitive counters, FactGate read evidence,
            # and SessionTaintStore BEFORE evaluating the next tool call in this
            # same assistant turn.
            if not result.is_error:
                policy.record_tool_success(call)
            if tool_guard is not None and hasattr(tool_guard, "record_post_execution"):
                active_ctx = current_approval_context()
                active_run_id = active_ctx[1] if active_ctx is not None else ""
                tool_guard.record_post_execution(call, result, run_id=active_run_id)

            # ========== PostToolUse Hook 检查 ==========
            if hook_registry is not None:
                warnings = await hook_registry.run_post_hooks(
                    call.name,
                    call.arguments,
                    result
                )
                if warnings:
                    # 将警告注入到对话中（作为 system 消息）
                    warning_text = "\n\n".join(warnings)
                    deferred_round_notes.append({"role": "system", "content": warning_text})

            tool_msgs = _tool_result_messages(
                call.name, result.call_id, result.content, is_error=result.is_error,
            )
            conversation.append(tool_msgs[0])
            deferred_round_notes.extend(tool_msgs[1:])
            yield ExecutionEvent(
                EventType.TOOL_CALL_RESULT,
                _build_result_event(
                    raw_id=tc.id,
                    call=call,
                    result=result,
                    granted_approval_id=granted_approval_id,
                ),
            )
            if active_budget is not None and not is_subagent_budget and call.name == "sub_agent":
                post_sub_snap = active_budget.snapshot()
                if post_sub_snap.subagent_tokens > 0 or active_budget.has_limits:
                    yield ExecutionEvent(
                        EventType.BUDGET_UPDATE,
                        post_sub_snap.to_update_event_data(),
                    )
                if active_budget.exhausted:
                    for ev in _budget_exhausted_events():
                        yield ev
                    return
            _, post_budget_expired = _remaining_wall_budget()
            if post_budget_expired:
                for ev in _budget_exhausted_events():
                    yield ev
                return
            if result.is_error:
                round_had_failure = True
                consecutive_errors += 1
                if _repeats_of(f"{tc.name}:{result.content[:120]}") >= MAX_IDENTICAL_TOOL_ERRORS:
                    yield ExecutionEvent(
                        EventType.TEXT_DELTA,
                        {"text": budget_exhausted_message(TOOL_FAILURE_BUDGET_MESSAGE)},
                    )
                    yield ExecutionEvent(EventType.INCOMPLETE, {"reason": "identical_tool_error_loop"})
                    return
                if consecutive_errors >= 3:
                    deferred_round_notes.append({"role": "system", "content": TOOL_FAILURE_HINT})
                    consecutive_errors = 0
            else:
                round_had_success = True
                had_successful_tool = True
                consecutive_errors = 0
                _clear_error_streak(tc.name)
                repeat_key = _repeat_key(tc.name, call.arguments)
                repeat_counts[repeat_key] = repeat_counts.get(repeat_key, 0) + 1
                if (
                    repeat_counts[repeat_key] >= REPEATED_SUCCESS_WARN_THRESHOLD
                    and repeat_key not in repeat_warned
                ):
                    # Warn once per call shape: re-appending every round would
                    # itself flood the context this guard exists to protect.
                    repeat_warned.add(repeat_key)
                    deferred_round_notes.append({
                        "role": "system",
                        "content": repeated_success_prompt(
                            tc.name, repeat_counts[repeat_key]
                        ),
                    })

        async with aclosing(_flush_pending_batch()) as batch_events:
            async for ev in batch_events:
                yield ev
        if early_stop_reason is not None:
            return
        if deferred_round_notes:
            conversation.extend(deferred_round_notes)

        if round_had_preflight:
            preflight_iters += 1
            if preflight_iters >= MAX_PREFLIGHT_CHALLENGE_ITERS:
                yield ExecutionEvent(
                    EventType.TEXT_DELTA,
                    {"text": budget_exhausted_message(PREFLIGHT_BUDGET_MESSAGE)},
                )
                yield ExecutionEvent(EventType.INCOMPLETE, {"reason": "preflight_budget"})
                return

        if round_had_success:
            productive_iters += 1
            continue

        if round_had_failure:
            recovery_iters += 1
            if recovery_iters >= MAX_FAILED_TOOL_RECOVERY_ITERS:
                yield ExecutionEvent(
                    EventType.TEXT_DELTA,
                    {"text": budget_exhausted_message(TOOL_FAILURE_BUDGET_MESSAGE)},
                )
                yield ExecutionEvent(EventType.INCOMPLETE, {"reason": "tool_failure_budget"})
                return
        # 纯 preflight 轮不计入任何预算直接进入下一轮（preflight_iters 已在上方封顶）。

    for provision_id in active_provision_ids:
        yield _provisional_retract_event(provision_id, "tool_call_budget")
    yield ExecutionEvent(
        EventType.TEXT_DELTA,
        {"text": budget_exhausted_message(TOOL_CALL_BUDGET_MESSAGE)},
    )
    yield ExecutionEvent(EventType.INCOMPLETE, {"reason": "tool_call_budget"})
