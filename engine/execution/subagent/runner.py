"""Run sub-agents: isolated ReAct conversations that return only a summary.

Each task gets a fresh conversation — the parent's history, memory, and skill
prompt are deliberately *not* inherited.  That isolation is the whole point:
the parent spends the tokens of a summary, not of the sub-agent's transcript.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from engine.execution.events import EventType, ExecutionEvent
from engine.execution.task_budget import (
    BatchTokenLedger,
    SubAgentScopedBudget,
    TaskBudget,
    current_task_budget,
    use_task_budget,
)
from engine.tool.registry import ScopedToolRegistry

from .catalog import (
    DEFAULT_ISOLATION,
    DEFAULT_MODEL_ROLE,
    SUB_AGENT_TOOL_NAME,
    SUBAGENT_ISOLATION_MODES,
    SubAgentCatalog,
    SubAgentCatalogError,
    SubAgentSpec,
)

if TYPE_CHECKING:
    from engine.execution.hooks import HookRegistry
    from engine.llm.port import LLMPort
    from engine.safety.tool_guard import ToolGuard
    from engine.tool.registry import ToolRegistry

logger = logging.getLogger(__name__)

SubAgentProgressCallback = Callable[[dict[str, Any]], None]
_SUBAGENT_PROGRESS_CALLBACK: ContextVar[SubAgentProgressCallback | None] = ContextVar(
    "agent_smith_subagent_progress_callback",
    default=None,
)


@contextmanager
def use_subagent_progress_callback(
    callback: SubAgentProgressCallback | None,
) -> Iterator[None]:
    """Task-locally register a live progress sink for running sub-agents."""
    token = _SUBAGENT_PROGRESS_CALLBACK.set(callback)
    try:
        yield
    finally:
        _SUBAGENT_PROGRESS_CALLBACK.reset(token)


def _emit_progress(payload: dict[str, Any]) -> None:
    cb = _SUBAGENT_PROGRESS_CALLBACK.get()
    if cb is None:
        return
    try:
        cb(payload)
    except Exception:
        pass


_MAX_WORKTREE_DIFF_CHARS = 8192


def _run_git(cwd: Path, *args: str, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _detect_git_root(working_dir: Path) -> Path | None:
    try:
        proc = _run_git(working_dir, "rev-parse", "--show-toplevel", timeout=10.0)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    raw = proc.stdout.strip()
    if not raw:
        return None
    root = Path(raw).resolve()
    return root if root.is_dir() else None


def _create_detached_worktree(git_root: Path) -> Path | None:
    """Create a detached temporary git worktree at HEAD; return its path or None."""
    base_tmp = Path(tempfile.mkdtemp(prefix="smith-subagent-wt-"))
    wt_dir = base_tmp / "repo"
    try:
        proc = _run_git(git_root, "worktree", "add", "--detach", str(wt_dir), "HEAD", timeout=30.0)
    except (OSError, subprocess.SubprocessError):
        shutil.rmtree(base_tmp, ignore_errors=True)
        return None
    if proc.returncode != 0 or not wt_dir.is_dir():
        logger.warning(
            "git worktree add failed for %s: %s",
            git_root,
            (proc.stderr or proc.stdout).strip()[:200],
        )
        shutil.rmtree(base_tmp, ignore_errors=True)
        return None
    return wt_dir.resolve()


def _capture_worktree_diff(worktree_root: Path) -> str:
    """Capture a bounded status + unified diff summary from an isolated worktree."""
    sections: list[str] = []
    try:
        status = _run_git(worktree_root, "status", "--short", timeout=15.0)
        status_out = status.stdout.strip() if status.returncode == 0 else ""
        if status.returncode == 0 and not status_out:
            return ""
        if status_out:
            sections.append("Modified/untracked files:\n" + status_out)
        # Mark newly created untracked files as intent-to-add inside this
        # disposable isolated worktree so ``git diff HEAD`` captures their contents.
        if any(line.startswith("?? ") for line in status_out.splitlines()):
            _run_git(worktree_root, "add", "-N", ".", timeout=15.0)
        diff = _run_git(worktree_root, "diff", "HEAD", timeout=15.0)
        if diff.returncode == 0 and diff.stdout.strip():
            sections.append("Diff:\n" + diff.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return ""
    combined = "\n\n".join(sections).strip()
    if len(combined) > _MAX_WORKTREE_DIFF_CHARS:
        combined = combined[:_MAX_WORKTREE_DIFF_CHARS] + "\n…[worktree diff truncated]"
    return combined


def _remove_detached_worktree(git_root: Path, worktree_root: Path) -> None:
    """Always remove the temporary worktree directory and prune git metadata."""
    try:
        _run_git(git_root, "worktree", "remove", "--force", str(worktree_root), timeout=20.0)
    except (OSError, subprocess.SubprocessError):
        pass
    shutil.rmtree(worktree_root.parent, ignore_errors=True)
    try:
        _run_git(git_root, "worktree", "prune", timeout=10.0)
    except (OSError, subprocess.SubprocessError):
        pass


# Fan-out ceilings.  The model picks a width; these decide what the model is
# allowed to pick.  A parent turn that spawns 30 agents is a runaway, not a
# strategy.
MAX_TASKS_PER_CALL = 10
DEFAULT_MAX_PARALLEL = 4
MAX_PARALLEL_CEILING = 8
# Wall clock per sub-agent.  Without it one stuck provider call pins the
# parent turn open indefinitely, and the user sees a hang with no output.
DEFAULT_TASK_TIMEOUT_SECONDS = 600.0
# Ceiling on what one fan-out may spend in total.  Per-agent budgets bound
# each participant; this bounds the turn, which is the number that shows up
# on the bill.
DEFAULT_BATCH_TOKEN_BUDGET = 600_000

_REPORT_CONTRACT = """
## Reporting contract

You are a sub-agent. The agent that spawned you sees **only your final
message** — never your tool calls, their output, or your reasoning. Work the
task, then finish with a self-contained report:

1. **Answer** — the direct result, first.
2. **Evidence** — concrete `file:line` references, commands run, values found.
3. **Gaps** — anything you could not determine, stated plainly.

Do not ask the parent questions; it cannot reply. If the task is
under-specified, state the assumption you made and continue. Never claim
something you did not verify.
""".strip()


@dataclass(frozen=True)
class SubAgentTask:
    """One unit of delegated work."""

    agent_type: str
    prompt: str
    label: str = ""
    isolation: str | None = None

    def display(self, index: int) -> str:
        return self.label.strip() or f"{self.agent_type}#{index + 1}"


@dataclass
class SubAgentOutcome:
    """What a finished sub-agent hands back to the parent."""

    label: str
    agent_type: str
    ok: bool
    summary: str = ""
    error: str = ""
    tool_calls: int = 0
    usage: dict[str, int] = field(default_factory=dict)
    model_role: str = ""
    isolation: str = DEFAULT_ISOLATION
    worktree_diff: str = ""


def _conversation(
    spec: SubAgentSpec,
    task: SubAgentTask,
    *,
    worktree_dir: Path | None = None,
) -> list[dict]:
    # The tool list is stated explicitly because a sub-agent's prompt is not
    # built by PromptAssembler and therefore carries no "Available Tools"
    # layer.  Under the runtime's lazy-schema mode the model is handed only a
    # schema *loader* and would otherwise have to guess the names to load.
    toolbox = (
        "## Your tools\n"
        f"You may call exactly these: {', '.join(spec.tools)}. "
        "Nothing else is available to you."
    )
    parts = [spec.prompt.strip(), toolbox]
    if worktree_dir is not None:
        parts.append(
            "## Workspace isolation\n"
            f"You are running inside an isolated temporary git worktree at `{worktree_dir}`. "
            "Use relative paths (or paths inside this worktree) so your edits stay isolated "
            "from the parent working tree; your diff will be attached to your report automatically."
        )
    parts.append(_REPORT_CONTRACT)
    system = "\n\n".join(parts)
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": task.prompt.strip()},
    ]


def _accumulate_usage(total: dict[str, int], event: ExecutionEvent) -> int:
    """Fold one usage event into *total*; return the tokens it added.

    Providers that report only input/output are charged the sum, so a missing
    ``total_tokens`` cannot make a run look free to the budget.
    """
    for key in ("input_tokens", "output_tokens", "total_tokens"):
        value = event.data.get(key)
        if isinstance(value, int):
            total[key] = total.get(key, 0) + value
    charged = event.data.get("total_tokens")
    if not isinstance(charged, int) or charged <= 0:
        charged = sum(
            value
            for key in ("input_tokens", "output_tokens")
            if isinstance(value := event.data.get(key), int)
        )
    return max(0, charged)


async def _run_one(
    task: SubAgentTask,
    index: int,
    *,
    catalog: SubAgentCatalog,
    llm_for_role: dict[str, "LLMPort"],
    tool_registry: "ToolRegistry",
    tool_guard: "ToolGuard | None",
    hook_registry: "HookRegistry | None",
    timeout_seconds: float,
    batch: BatchTokenLedger,
    parent_budget: TaskBudget | None = None,
) -> SubAgentOutcome:
    label = task.display(index)
    try:
        spec = catalog.get(task.agent_type)
    except SubAgentCatalogError as exc:
        _emit_progress({
            "label": label,
            "agent_type": task.agent_type,
            "index": index,
            "status": "failed",
            "tool_calls": 0,
            "isolation": DEFAULT_ISOLATION,
            "error": str(exc),
        })
        return SubAgentOutcome(label, task.agent_type, ok=False, error=str(exc))

    # An unavailable role falls back to the interactive port rather than
    # failing the task: a deployment that never built a background client
    # should still be able to run a type that prefers one.
    llm = llm_for_role.get(spec.model) or llm_for_role[DEFAULT_MODEL_ROLE]

    requested_isolation = task.isolation or spec.isolation or DEFAULT_ISOLATION
    if requested_isolation not in SUBAGENT_ISOLATION_MODES:
        requested_isolation = DEFAULT_ISOLATION

    child_guard = tool_guard
    child_taint = None
    if tool_guard is not None and hasattr(tool_guard, "fork_for_subagent"):
        child_guard, child_taint = tool_guard.fork_for_subagent()

    # Optional git worktree write isolation.
    effective_isolation = DEFAULT_ISOLATION
    git_root: Path | None = None
    worktree_root: Path | None = None
    worktree_workdir: Path | None = None
    base_workdir = getattr(tool_registry, "working_directory", None)
    if requested_isolation == "worktree" and base_workdir is not None:
        detected = await asyncio.to_thread(_detect_git_root, base_workdir)
        if detected is not None:
            created = await asyncio.to_thread(_create_detached_worktree, detected)
            if created is not None:
                git_root = detected
                worktree_root = created
                try:
                    rel_subdir = base_workdir.resolve().relative_to(detected)
                    candidate_sub = (created / rel_subdir).resolve()
                    worktree_workdir = candidate_sub if candidate_sub.is_dir() else created
                except ValueError:
                    worktree_workdir = created
                effective_isolation = "worktree"
                if child_guard is not None and hasattr(child_guard, "set_working_directory"):
                    child_guard.set_working_directory(worktree_workdir)

    # Belt and braces: the catalog already strips the spawn tool, but a spec
    # built directly (tests, embeddings) must not be able to recurse either.
    # Bind child_guard (and optional worktree working_directory) so ToolRegistry's
    # backstop check, path normalization, and taint allowlist see this sub-agent's
    # isolated workspace and live guard (M3).
    scoped = ScopedToolRegistry(
        tool_registry,
        [name for name in spec.tools if name != SUB_AGENT_TOOL_NAME],
        tool_guard=child_guard,
        working_directory=worktree_workdir,
    )
    text_parts: list[str] = []
    usage: dict[str, int] = {}
    tool_calls = 0
    failure = ""
    worktree_diff = ""

    from engine.execution.react.react_loop import react_event_loop
    from engine.execution.steering import without_steering_inbox
    from engine.safety.approval import without_approval_context
    from engine.safety.fact_gate import (
        FactGate,
        FactGateContext,
        current_fact_gate,
        use_fact_gate,
    )

    # A fresh gate per sub-agent. The parent's instance carries mutable
    # per-turn state (`_checked` / `_pending`) that `begin_round()` rewrites;
    # sharing it across a fan-out lets one agent's round boundary silently
    # satisfy a sibling's outstanding challenge. Scoped to this sub-agent's
    # own tool set, which is narrower than the parent's.
    parent_gate = current_fact_gate()
    sub_gate = (
        FactGate(
            FactGateContext(
                session_id=parent_gate.context.session_id,
                turn_id=f"{parent_gate.context.turn_id}:sub:{index}",
            ),
            enabled=parent_gate.enabled,
            tool_registry=scoped.definitions(),
        )
        if parent_gate is not None
        else None
    )

    def _cleanup_worktree_sync() -> None:
        if git_root is not None and worktree_root is not None:
            _remove_detached_worktree(git_root, worktree_root)

    def outcome(ok: bool, *, error: str = "") -> SubAgentOutcome:
        summary_text = "".join(text_parts).strip()
        if worktree_diff:
            diff_block = f"### Isolated worktree changes\n```diff\n{worktree_diff}\n```"
            summary_text = f"{summary_text}\n\n{diff_block}" if summary_text else diff_block
        _emit_progress({
            "label": label,
            "agent_type": task.agent_type,
            "index": index,
            "status": "completed" if ok else "failed",
            "tool_calls": tool_calls,
            "isolation": effective_isolation,
            "error": error,
        })
        return SubAgentOutcome(
            label,
            task.agent_type,
            ok=ok,
            summary=summary_text,
            error=error,
            tool_calls=tool_calls,
            usage=usage,
            model_role=spec.model,
            isolation=effective_isolation,
            worktree_diff=worktree_diff,
        )

    if parent_budget is not None and (
        parent_budget.exhausted or not parent_budget.check_wall_clock()
    ):
        await asyncio.to_thread(_cleanup_worktree_sync)
        return outcome(
            False,
            error=f"parent {parent_budget.stop_reason or 'budget_exhausted'} before start",
        )
    if batch.exhausted:
        await asyncio.to_thread(_cleanup_worktree_sync)
        return outcome(False, error="batch token budget exhausted before start")

    effective_timeout = float(timeout_seconds)
    if parent_budget is not None:
        parent_rem = parent_budget.remaining_wall_seconds()
        if parent_rem is not None:
            effective_timeout = min(effective_timeout, parent_rem)
            if effective_timeout <= 0.0:
                parent_budget.trip("wall_seconds")
                await asyncio.to_thread(_cleanup_worktree_sync)
                return outcome(False, error="parent budget_wall_time_exhausted before start")

    scoped_budget = SubAgentScopedBudget(
        agent_token_budget=spec.token_budget,
        batch_ledger=batch,
        task_timeout_seconds=effective_timeout,
        parent=parent_budget,
    )

    _emit_progress({
        "label": label,
        "agent_type": task.agent_type,
        "index": index,
        "status": "started",
        "tool_calls": 0,
        "isolation": effective_isolation,
    })

    try:
        # ``use_fact_gate`` also displaces the parent's gate for anything in
        # this task that reads the ContextVar directly.
        with (
            without_approval_context(),
            without_steering_inbox(),
            use_fact_gate(sub_gate),
            use_task_budget(scoped_budget),
        ):
            async with asyncio.timeout(effective_timeout):
                # ``aclosing`` finalizes the loop deterministically when a
                # budget break leaves it suspended, instead of waiting on the
                # garbage collector to close it.
                async with aclosing(
                    react_event_loop(
                        llm,
                        _conversation(spec, task, worktree_dir=worktree_workdir),
                        scoped,
                        child_guard,
                        spec.max_iters,
                        # A sub-agent's text never reaches the user's screen,
                        # so the provisional commit/retract machinery has
                        # nothing to drive.
                        provisional_lifecycle=False,
                        # Without this the built-in PreToolHooks — including
                        # config-protection — simply do not run for delegated
                        # work, so a sub-agent could edit files the parent is
                        # blocked from touching.
                        hook_registry=hook_registry,
                        task_budget=scoped_budget,
                    )
                ) as events:
                    async for event in events:
                        if event.type is EventType.TEXT_DELTA:
                            text = event.data.get("text")
                            if isinstance(text, str) and text:
                                text_parts.append(text)
                        elif event.type is EventType.TOOL_CALL_START:
                            tool_calls += 1
                            _emit_progress({
                                "label": label,
                                "agent_type": task.agent_type,
                                "index": index,
                                "status": "tool_call",
                                "tool": str(event.data.get("name") or ""),
                                "tool_calls": tool_calls,
                                "isolation": effective_isolation,
                            })
                        elif event.type is EventType.TOKEN_USAGE:
                            _accumulate_usage(usage, event)
                        elif event.type is EventType.FAILED:
                            failure = str(event.data.get("reason") or "failed")
                        elif event.type is EventType.INCOMPLETE:
                            failure = (
                                scoped_budget.failure_message
                                or str(event.data.get("reason") or "incomplete")
                            )
        if worktree_root is not None:
            worktree_diff = await asyncio.to_thread(_capture_worktree_diff, worktree_root)
    except asyncio.CancelledError:
        # Parent turn aborted — propagate so the whole fan-out unwinds instead
        # of reporting a fake per-task failure.
        raise
    except TimeoutError:
        return outcome(False, error=f"timed out after {effective_timeout:.0f}s")
    except Exception as exc:
        # One task must not sink the batch.
        logger.warning("sub-agent %s failed", label, exc_info=True)
        return outcome(False, error=f"{type(exc).__name__}: {exc}")
    finally:
        # Always remove temporary worktree off the event loop so nothing leaks
        # on disk even on timeout, exception, or cancellation.
        if git_root is not None and worktree_root is not None:
            try:
                await asyncio.shield(
                    asyncio.to_thread(_remove_detached_worktree, git_root, worktree_root)
                )
            except BaseException:
                pass
        # Monotonically propagate any taint accumulated during the subagent run
        # back up to the parent session (even on timeout/failure).
        if (
            tool_guard is not None
            and child_taint is not None
            and child_taint.is_tainted
            and getattr(tool_guard, "taint_store", None) is not None
        ):
            tool_guard.taint_store.merge_from(child_taint.sources, as_subagent=True)

    if not failure and scoped_budget.exhausted:
        failure = scoped_budget.failure_message or scoped_budget.stop_reason or "budget exhausted"
    if not "".join(text_parts).strip() and not worktree_diff:
        # A sub-agent whose only product is a summary and that produced none
        # did not succeed, whatever the loop reported.
        failure = failure or "sub-agent produced no report"
    return outcome(not failure, error=failure)


async def run_sub_agents(
    tasks: list[SubAgentTask],
    *,
    catalog: SubAgentCatalog,
    llm: "LLMPort",
    tool_registry: "ToolRegistry",
    tool_guard: "ToolGuard | None" = None,
    hook_registry: "HookRegistry | None" = None,
    background_llm: "LLMPort | None" = None,
    max_parallel: int = DEFAULT_MAX_PARALLEL,
    timeout_seconds: float = DEFAULT_TASK_TIMEOUT_SECONDS,
    batch_token_budget: int = DEFAULT_BATCH_TOKEN_BUDGET,
    parent_budget: TaskBudget | None = None,
) -> list[SubAgentOutcome]:
    """Run *tasks* concurrently and return one outcome per task, in order."""
    if not tasks:
        return []
    if len(tasks) > MAX_TASKS_PER_CALL:
        raise ValueError(
            f"at most {MAX_TASKS_PER_CALL} sub-agent tasks per call, got {len(tasks)}"
        )
    if parent_budget is None:
        ambient = current_task_budget()
        if isinstance(ambient, TaskBudget):
            parent_budget = ambient
    width = max(1, min(int(max_parallel), MAX_PARALLEL_CEILING, len(tasks)))
    limiter = asyncio.Semaphore(width)
    batch = BatchTokenLedger(max(1, int(batch_token_budget)))
    llm_for_role: dict[str, "LLMPort"] = {DEFAULT_MODEL_ROLE: llm}
    if background_llm is not None:
        llm_for_role["background"] = background_llm

    async def guarded(task: SubAgentTask, index: int) -> SubAgentOutcome:
        async with limiter:
            return await _run_one(
                task,
                index,
                catalog=catalog,
                llm_for_role=llm_for_role,
                tool_registry=tool_registry,
                tool_guard=tool_guard,
                hook_registry=hook_registry,
                timeout_seconds=timeout_seconds,
                batch=batch,
                parent_budget=parent_budget,
            )

    results = await asyncio.gather(
        *(guarded(task, index) for index, task in enumerate(tasks)),
        return_exceptions=True,
    )
    outcomes: list[SubAgentOutcome] = []
    for index, (task, result) in enumerate(zip(tasks, results, strict=True)):
        if isinstance(result, BaseException):
            if isinstance(result, asyncio.CancelledError):
                raise result
            outcomes.append(
                SubAgentOutcome(
                    task.display(index),
                    task.agent_type,
                    ok=False,
                    error=f"{type(result).__name__}: {result}",
                )
            )
        else:
            outcomes.append(result)
    return outcomes


__all__ = (
    "DEFAULT_BATCH_TOKEN_BUDGET",
    "DEFAULT_MAX_PARALLEL",
    "DEFAULT_TASK_TIMEOUT_SECONDS",
    "MAX_PARALLEL_CEILING",
    "MAX_TASKS_PER_CALL",
    "SubAgentOutcome",
    "SubAgentProgressCallback",
    "SubAgentTask",
    "run_sub_agents",
    "use_subagent_progress_callback",
)
