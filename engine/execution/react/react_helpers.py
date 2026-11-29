"""Pure helpers, stream accumulators, and event builders for the ReAct loop."""

from __future__ import annotations

import hashlib
import inspect
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from engine.context import (
    ActionOutcome,
    ContextReceipt,
    DroppedActionLedger,
    estimate_tokens,
)
from engine.context.compression import (
    RUNTIME_USER_NOTE_PREFIX,
    compaction_policy_for_llm,
    trim_conversation_for_context_limit,
)
from engine.execution.events import EventType, ExecutionEvent
from engine.llm.contracts import (
    ChatResponse,
    LLMContextLengthError,
    LLMResponseError,
    ToolCallData,
)
from engine.llm.events import ProviderEvent, ProviderEventType
from engine.llm.usage import USAGE_REPORTED_KEY, normalize_usage

from .budget import (
    CONTINUE_AFTER_LENGTH_HINT,
    INCOMPLETE_FINAL_AFTER_TOOL_HINT,
    MAX_INCOMPLETE_FINAL_REPAIRS,
    looks_like_incomplete_final_after_tool,
)

if TYPE_CHECKING:
    from engine.tool.registry import ToolRegistry


class IncompleteAgentRunError(RuntimeError):
    """Raised when a collected run ends incomplete, carrying the reason."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"Agent run ended incomplete: {reason}")


class FailedAgentRunError(RuntimeError):
    """Raised when a collected run ends in hard failure, carrying the reason."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"Agent run failed: {reason}")


_CURRENT_TIME_TOOL = "get_current_time"
_CURRENT_TIME_TOOL_ACK = "Time data was added to the user context."
_TOOL_SCHEMA_LOADER = "get_tool_schema"


def _tool_schema_loader_definition() -> dict:
    """Return the one stable provider tool used to load a capability contract."""
    return {
        "type": "function",
        "function": {
            "name": _TOOL_SCHEMA_LOADER,
            "description": (
                "Load the complete input schema for an available tool before using it. "
                "Pass the exact tool name from the Available Tools list."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Exact name of the tool whose schema is needed.",
                    },
                },
                "required": ["name"],
                "additionalProperties": False,
            },
        },
    }


def _requested_tool_schema(
    tool_registry: "ToolRegistry", arguments: dict,
) -> tuple[str | None, dict | None, str | None]:
    """Resolve a visible tool schema without exposing disabled capabilities."""
    name = arguments.get("name")
    if not isinstance(name, str) or not name.strip():
        return None, None, "`name` must be a non-empty tool name."
    requested = name.strip()
    schemas = tool_registry.get_schemas(enabled=[requested])
    if len(schemas) != 1:
        return requested, None, f"Tool unavailable: {requested}"
    schema = schemas[0]
    function = schema.get("function")
    canonical_name = function.get("name") if isinstance(function, dict) else None
    if not isinstance(canonical_name, str):
        return requested, None, f"Tool unavailable: {requested}"
    return canonical_name, schema, None


def _tool_result_messages(
    tool_name: str, call_id: str, content: str, *, is_error: bool
) -> list[dict[str, str]]:
    """Keep tool-call protocol valid while placing live time in user context.

    Providers require a matching ``tool`` turn for every assistant tool call.
    The actual volatile value is also appended as a user turn, per product
    policy, so it never alters the stable system-prompt prefix.  It carries the
    shared prefix so the context fitter can tell engine framing apart from the
    request being executed (see ``compression._split_active_context``).
    """
    if tool_name == _CURRENT_TIME_TOOL and not is_error:
        return [
            {"role": "tool", "tool_call_id": call_id, "content": _CURRENT_TIME_TOOL_ACK},
            {"role": "user", "content": f"{RUNTIME_USER_NOTE_PREFIX}{content}"},
        ]
    return [{"role": "tool", "tool_call_id": call_id, "content": content}]


@dataclass
class _StreamedToolCall:
    id: str | None = None
    name: str | None = None
    argument_parts: list[str] = field(default_factory=list)


@dataclass
class _ProviderResponseAccumulator:
    """Reassemble one typed provider stream into the existing ChatResponse."""

    text_parts: list[str] = field(default_factory=list)
    reasoning_parts: list[str] = field(default_factory=list)
    thinking_blocks: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: dict[int, _StreamedToolCall] = field(default_factory=dict)
    usage: dict | None = None
    finish_reason: str | None = None
    raw_finish_reason: str | None = None
    streamed_text: bool = False
    model: str = ""

    def add(self, event: ProviderEvent) -> None:
        if event.type == ProviderEventType.OUTPUT_TEXT_DELTA:
            delta = event.data.get("delta")
            if isinstance(delta, str) and delta:
                self.text_parts.append(delta)
                self.streamed_text = True
            return

        if event.type == ProviderEventType.REASONING_DELTA:
            delta = event.data.get("delta")
            if isinstance(delta, str) and delta:
                self.reasoning_parts.append(delta)
            return

        if event.type == ProviderEventType.THINKING_BLOCK:
            block = event.data.get("block")
            if isinstance(block, dict):
                self.thinking_blocks.append(dict(block))
            return

        if event.type == ProviderEventType.FUNCTION_CALL_ARGUMENTS_DELTA:
            index = event.data.get("index")
            if not isinstance(index, int):
                index = 0
            call = self.tool_calls.setdefault(index, _StreamedToolCall())
            call_id = event.data.get("id")
            if isinstance(call_id, str) and call_id:
                call.id = call_id
            name = event.data.get("name")
            if isinstance(name, str) and name:
                call.name = name
            arguments_delta = event.data.get("arguments_delta")
            if isinstance(arguments_delta, str):
                call.argument_parts.append(arguments_delta)
            return

        if event.type == ProviderEventType.USAGE:
            usage = event.data.get("usage")
            if isinstance(usage, dict):
                self.usage = usage
            return

        if event.type == ProviderEventType.RESPONSE_COMPLETED:
            finish_reason = event.data.get("finish_reason")
            raw_finish_reason = event.data.get("raw_finish_reason")
            self.finish_reason = finish_reason if isinstance(finish_reason, str) else None
            self.raw_finish_reason = (
                raw_finish_reason if isinstance(raw_finish_reason, str) else None
            )
            model = event.data.get("model")
            if isinstance(model, str) and model:
                self.model = model

    def build(self) -> ChatResponse:
        tool_calls: list[ToolCallData] = []
        for index in sorted(self.tool_calls):
            streamed_call = self.tool_calls[index]
            if self.finish_reason == "length":
                # The caller will turn this into an explicit incomplete run and
                # will not execute the placeholder.  Keeping a marker here is
                # safer than failing while parsing a known-truncated call and
                # accidentally collapsing it into a generic transport error.
                tool_calls.append(ToolCallData(
                    id=streamed_call.id or f"partial-call-{index}",
                    name=streamed_call.name or "__incomplete_tool_call__",
                    arguments={},
                ))
                continue
            if not streamed_call.id or not streamed_call.name:
                raise RuntimeError("Provider stream ended with incomplete tool-call metadata.")
            arguments_json = "".join(streamed_call.argument_parts) or "{}"
            malformed_error: str | None = None
            arguments: dict[str, Any]
            try:
                parsed = json.loads(arguments_json)
            except json.JSONDecodeError as exc:
                excerpt = arguments_json[:160]
                arguments = {}
                malformed_error = (
                    f"Malformed JSON in arguments for tool '{streamed_call.name}': {exc}. "
                    f"Raw excerpt: {excerpt!r}. Please retry with a valid JSON object."
                )
            else:
                if not isinstance(parsed, dict):
                    arguments = {}
                    malformed_error = (
                        f"Arguments for tool '{streamed_call.name}' must be a JSON object, "
                        f"got {type(parsed).__name__}. Please retry with a valid JSON object."
                    )
                else:
                    arguments = parsed
            tool_calls.append(ToolCallData(
                id=streamed_call.id,
                name=streamed_call.name,
                arguments=arguments,
                malformed_error=malformed_error,
            ))

        return ChatResponse(
            text="".join(self.text_parts),
            reasoning="".join(self.reasoning_parts),
            tool_calls=tool_calls,
            usage=self.usage,
            finish_reason=self.finish_reason,
            raw_finish_reason=self.raw_finish_reason,
            model=self.model,
            thinking_blocks=[dict(block) for block in self.thinking_blocks],
        )


def _raw_response_event(
    event: ProviderEvent,
    *,
    provision_id: str | None = None,
) -> ExecutionEvent:
    data: dict[str, object] = {"type": event.type.value, "data": event.data}
    if provision_id:
        data["provision_id"] = provision_id
    return ExecutionEvent(
        EventType.RAW_RESPONSE_EVENT,
        data,
    )


def _text_event(text: str, *, already_streamed: bool = False) -> ExecutionEvent:
    data: dict[str, object] = {"text": text}
    if already_streamed:
        data["already_streamed"] = True
    return ExecutionEvent(EventType.TEXT_DELTA, data)


def _provisional_text_event(provision_id: str, text: str) -> ExecutionEvent:
    return ExecutionEvent(EventType.PROVISIONAL_TEXT_DELTA, {
        "provision_id": provision_id,
        "text": text,
    })


def _provisional_commit_event(provision_id: str) -> ExecutionEvent:
    return ExecutionEvent(EventType.PROVISIONAL_COMMIT, {"provision_id": provision_id})


def _provisional_retract_event(provision_id: str, reason: str) -> ExecutionEvent:
    return ExecutionEvent(EventType.PROVISIONAL_RETRACT, {
        "provision_id": provision_id,
        "reason": reason,
    })


def _final_text_delivery(parts: list[tuple[str, bool]]) -> tuple[str, bool]:
    """Join the collected fragments and say whether the client already has them.

    ``already_streamed`` means "skip rendering" to the consumer, so it may only
    be set when *every* fragment reached the client as a stream.  A stream that
    dies before its first semantic delta falls back to a non-streaming
    ``llm.chat`` call, and that fragment was never sent; if it then finishes on
    the length limit, the streamed continuation used to mark the whole join as
    already rendered — the first half was persisted but never shown.

    Reporting a mixed reply as not streamed re-renders it.  Under provisional
    lifecycle the caller retracts the streamed draft first, so nothing is
    duplicated; without it (pipeline nodes, sub-agents) the streamed fragment
    is not retractable and shows twice — a visible repeat is recoverable for
    the reader, silently losing half the answer is not.
    """
    text = "".join(part for part, _ in parts)
    return text, bool(parts) and all(streamed for _, streamed in parts)


def _final_text_events(
    final_text: str,
    *,
    streamed: bool,
    provision_ids: list[str],
) -> list[ExecutionEvent]:
    """Close the open drafts and emit the final text as one consistent pair.

    Committing a draft and then re-sending the same text unmarked renders it
    twice, so the draft is retracted exactly when the join is re-sent.
    """
    events: list[ExecutionEvent] = [
        _provisional_commit_event(provision_id)
        if streamed
        else _provisional_retract_event(provision_id, "unstreamed_fragment_pending")
        for provision_id in provision_ids
    ]
    events.append(_text_event(final_text, already_streamed=streamed))
    return events


def _usage_event_data(usage: dict | None) -> dict | None:
    normalized = normalize_usage(usage)
    if not any(normalized.values()):
        return None
    # Detail keys (cache/reasoning) appear only when non-zero so traces stay
    # compact and pre-existing three-key consumers see an unchanged payload.
    return {
        key: value
        for key, value in normalized.items()
        if value or key in ("input_tokens", "output_tokens", "total_tokens")
    }


def _estimated_usage_event_data(
    receipt: ContextReceipt,
    response: ChatResponse,
) -> dict:
    """Charge an estimate when the provider reported no usage at all.

    Streaming usage arrives only if the provider honours
    ``stream_options.include_usage``; plenty of OpenAI-compatible relays drop
    it, and then no TOKEN_USAGE event was emitted for the turn.  Sub-agent
    spend is metered from exactly those events, so both the per-agent and the
    per-batch token budgets silently stopped applying — a runaway was bounded
    only by the iteration cap and the wall-clock timeout.  An estimate is
    wrong in the last digit; no event is wrong by the whole budget.

    ``usage_reported`` stays 0: this is not a provider number, and the
    observability side must keep being able to tell the difference.
    """
    output_text = (response.text or "") + (response.reasoning or "")
    for call in response.tool_calls or ():
        output_text += json.dumps(
            getattr(call, "arguments", ""), ensure_ascii=False, default=str
        )
    input_tokens = receipt.estimated_input_tokens
    output_tokens = estimate_tokens(output_text)
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        USAGE_REPORTED_KEY: 0,
        "estimated": True,
    }


def _context_usage_event(
    receipt: ContextReceipt,
    *,
    input_tokens: int | None = None,
    fit_status: str,
    actions: tuple[str, ...] = (),
) -> ExecutionEvent:
    """Report selected-route capacity, request cost, and what fitting dropped.

    ``fit_status`` alone cannot distinguish a cheap tool-output prune from an
    LLM re-summary of the whole history, and ``recovered`` means messages were
    deleted outright.  ``actions`` used to reach the trace only when the
    request ended up UNFIT — the successful-but-lossy path recorded that the
    conversation shrank without recording what left it.
    """
    estimated = not isinstance(input_tokens, int) or input_tokens <= 0
    context_tokens = (
        input_tokens if not estimated else receipt.estimated_input_tokens
    )
    context_percent = round(
        min(context_tokens, receipt.safe_input_budget)
        / receipt.safe_input_budget
        * 100
    )
    return ExecutionEvent(EventType.CONTEXT_USAGE, {
        "context_tokens": context_tokens,
        "context_window": receipt.model_context_window,
        "context_percent": context_percent,
        "estimated": estimated,
        "message_tokens": receipt.message_tokens,
        "tool_schema_tokens": receipt.tool_schema_tokens,
        "protocol_tokens": receipt.protocol_tokens,
        "effective_context_window": receipt.effective_context_window,
        "safe_input_budget": receipt.safe_input_budget,
        "output_reserve": receipt.output_reserve,
        "safety_margin": receipt.safety_margin,
        "window_declared": receipt.window_declared,
        "output_limit_declared": receipt.output_limit_declared,
        "fit_status": fit_status,
        "actions": list(actions),
    })


def _is_context_limit_error(error: BaseException) -> bool:
    if isinstance(error, LLMContextLengthError):
        return True
    if not isinstance(error, LLMResponseError):
        return False
    message = str(error).casefold()
    return any(marker in message for marker in (
        "context_length_exceeded",
        "context length",
        "context limit",
        "maximum context",
        "max context",
        "input length",
        "prompt is too long",
        "input is too long",
        "too many tokens",
    ))


def _recover_context_after_provider_rejection(
    conversation: list[dict],
    llm: object,
    *,
    ledger: DroppedActionLedger | None = None,
    call_outcomes: dict[str, ActionOutcome] | None = None,
    tool_definitions: dict | None = None,
) -> list[dict]:
    input_budget, _ = compaction_policy_for_llm(llm)
    # Keep a second cushion for request framing the local estimator cannot see
    # (tool schemas, provider envelopes, and tokenizer differences).
    return trim_conversation_for_context_limit(
        conversation,
        token_budget=max(1, int(input_budget * 0.65)),
        ledger=ledger,
        call_outcomes=call_outcomes,
        tool_definitions=tool_definitions,
    )


def _tool_definitions_for(tool_registry: object) -> dict | None:
    getter = getattr(tool_registry, "definitions", None)
    if callable(getter):
        result = getter()
        if isinstance(result, dict):
            return result
    return None


def _fn_accepts_kwarg(fn: object, name: str) -> bool:
    try:
        sig = inspect.signature(fn)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == name:
            return True
    return False


def _invoke_llm_method(
    fn: Any,
    conversation: list[dict],
    *,
    tools: list[dict] | None,
    prefix_cache_key: str | None,
    max_tokens: int | None,
) -> Any:
    kwargs: dict[str, Any] = {"tools": tools}
    if prefix_cache_key:
        kwargs["prefix_cache_key"] = prefix_cache_key
    if max_tokens is not None and _fn_accepts_kwarg(fn, "max_tokens"):
        kwargs["max_tokens"] = max_tokens
    return fn(conversation, **kwargs)


def _should_repair_incomplete_final(
    text: str,
    *,
    had_successful_tool: bool,
    repair_count: int,
) -> bool:
    return (
        had_successful_tool
        and repair_count < MAX_INCOMPLETE_FINAL_REPAIRS
        and looks_like_incomplete_final_after_tool(text)
    )


def _repeat_key(tool_name: str, arguments: object) -> str:
    """Identify a call by name plus arguments.

    Hashed rather than truncated: two different calls that share a long common
    prefix -- the same directory, the same file with a different line range --
    would collide under a slice and warn about a repeat that never happened.
    """
    try:
        rendered = json.dumps(arguments, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        rendered = repr(arguments)
    digest = hashlib.sha256(rendered.encode("utf-8", "replace")).hexdigest()[:16]
    return f"{tool_name}:{digest}"


def _assistant_turn(
    text: str,
    reasoning: str = "",
    thinking_blocks: list[dict[str, Any]] | None = None,
) -> dict[str, object]:
    """构造一条 assistant 消息，按需带上 reasoning 与 thinking_blocks。

    推理模型（thinking 模式）要求本轮 reasoning_content（OpenAI 兼容）或带签名的
    thinking/redacted_thinking 块（Anthropic）原样回传，否则**下一次**请求会被
    provider 整个以 400 拒收。非推理模型这些字段为空时不出现，同一条路径同时支持
    两类模型，无需探测模型能力。

    每一条"追加 assistant 消息后还会再发请求"的路径都必须走这里。收敛在一处是因为
    第一次修复只补了工具调用那条，漏掉了长度续写与残句修复 —— 加第四条路径时别再漏。
    """
    message: dict[str, object] = {"role": "assistant", "content": text}
    if reasoning:
        message["reasoning_content"] = reasoning
    if thinking_blocks:
        message["thinking_blocks"] = [dict(block) for block in thinking_blocks]
    return message


def _append_incomplete_final_repair(
    conversation: list[dict],
    text: str,
    reasoning: str = "",
    thinking_blocks: list[dict[str, Any]] | None = None,
) -> None:
    conversation.append(_assistant_turn(text, reasoning, thinking_blocks))
    conversation.append({"role": "system", "content": INCOMPLETE_FINAL_AFTER_TOOL_HINT})


def _append_length_continuation(
    conversation: list[dict],
    text: str,
    reasoning: str = "",
    thinking_blocks: list[dict[str, Any]] | None = None,
) -> None:
    conversation.append(_assistant_turn(text, reasoning, thinking_blocks))
    conversation.append({"role": "system", "content": CONTINUE_AFTER_LENGTH_HINT})
