"""Durable lifecycle state for one Agent execution.

RunState is intentionally smaller than a conversation/session snapshot.  It
tracks where an execution is in its lifecycle and a few bounded progress
fields, but it does not persist model messages or raw tool arguments.  That
keeps the state safe to expose for status polling and avoids accidental
re-execution of side-effectful tools during a future resume flow.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from uuid import uuid4

from common.paths import PRIVATE_DIR_MODE, PRIVATE_FILE_MODE
from engine.execution.events import EventType, ExecutionEvent

logger = logging.getLogger(__name__)

# A RunStateStore can be written from the engine's streaming turn (offloaded to
# a worker thread so the blocking fsync never stalls the server event loop) and
# concurrently from the server event loop itself (resolve_approval).  Each is a
# read-modify-write of the same JSON file; without a per-root lock two writers
# can interleave and lose an update.  The lock is shared across store instances
# for the same root so engine threads and the server loop serialize.
_ROOT_LOCKS: dict[Path, threading.RLock] = {}
_ROOT_LOCKS_GUARD = threading.Lock()


def _root_lock(root: Path) -> threading.RLock:
    with _ROOT_LOCKS_GUARD:
        lock = _ROOT_LOCKS.get(root)
        if lock is None:
            lock = threading.RLock()
            _ROOT_LOCKS[root] = lock
        return lock


class RunStatus(str, Enum):
    """Lifecycle states that can be observed for one execution."""

    QUEUED = "queued"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    COMPLETED = "completed"
    INCOMPLETE = "incomplete"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RunStateError(RuntimeError):
    """Base error for invalid or unreadable persisted run state."""


class RunStateTransitionError(RunStateError):
    """Raised when a run tries to skip or leave an invalid lifecycle state."""


class RunScopeMismatchError(RunStateError):
    """Raised when a resume request does not belong to the persisted run."""


_ALLOWED_TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    RunStatus.QUEUED: frozenset({
        RunStatus.RUNNING,
        RunStatus.FAILED,
        RunStatus.CANCELLED,
    }),
    RunStatus.RUNNING: frozenset({
        RunStatus.RUNNING,
        RunStatus.WAITING_APPROVAL,
        RunStatus.COMPLETED,
        RunStatus.INCOMPLETE,
        RunStatus.FAILED,
        RunStatus.CANCELLED,
    }),
    RunStatus.WAITING_APPROVAL: frozenset({
        RunStatus.RUNNING,
        RunStatus.FAILED,
        RunStatus.CANCELLED,
    }),
    RunStatus.COMPLETED: frozenset({RunStatus.COMPLETED}),
    RunStatus.INCOMPLETE: frozenset({RunStatus.INCOMPLETE, RunStatus.RUNNING}),
    RunStatus.FAILED: frozenset({RunStatus.FAILED, RunStatus.RUNNING}),
    RunStatus.CANCELLED: frozenset({RunStatus.CANCELLED, RunStatus.RUNNING}),
}

_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_HIGH_FREQUENCY_STREAM_EVENTS = frozenset({
    EventType.RAW_RESPONSE_EVENT,
    EventType.PROVISIONAL_TEXT_DELTA,
    EventType.TOOL_OUTPUT_DELTA,
    EventType.SUBAGENT_PROGRESS,
})
# Progress-only events: they move the two counters a status poll displays and
# nothing else — never status, approval, current_skill or current_tool, the
# fields resume and approval recovery actually read.  Unlike the set above they
# are still *counted*; only the disk write is deferred (RunStateStore.defer_event).
# TOOL_CALL_START/RESULT deliberately stay synchronous even though they are just
# as frequent: RESULT carries the approval transition, and START sets the "what
# is this run doing right now" field a status poll needs *while* a slow tool is
# still running — exactly when someone polls.
# A run in one of these is either executing now or waiting on a person; its
# state file is load-bearing and must outlive any retention sweep.
_LIVE_RUN_STATUSES = frozenset({
    RunStatus.QUEUED,
    RunStatus.RUNNING,
    RunStatus.WAITING_APPROVAL,
})
_DEFERRED_STATE_EVENTS = frozenset({
    EventType.THINKING,
    EventType.TOKEN_USAGE,
    EventType.CONTEXT_USAGE,
    EventType.BUDGET_UPDATE,
})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _bounded_text(value: object | None, *, limit: int = 200) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text[:limit] or None


def _bounded_error_details(value: object) -> dict[str, object] | None:
    """Keep only the small, non-sensitive error classification fields."""
    if not isinstance(value, dict):
        return None
    details: dict[str, object] = {}
    for key in ("kind", "stage", "type", "provider"):
        text = _bounded_text(value.get(key), limit=100)
        if text is not None:
            details[key] = text
    status = value.get("http_status")
    if isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599:
        details["http_status"] = status
    retryable = value.get("retryable")
    if isinstance(retryable, bool):
        details["retryable"] = retryable
    return details or None


@dataclass
class RunState:
    """Persisted metadata for one execution attempt."""

    run_id: str
    agent_id: str
    session_id: str | None = None
    message_id: str | None = None
    identity_id: str | None = None
    working_dir: str | None = None
    forced_skill: str | None = None
    status: RunStatus = RunStatus.QUEUED
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
    event_seq: int = 0
    last_event_type: str | None = None
    current_skill: str | None = None
    current_tool: str | None = None
    active_tools: list[dict[str, str]] = field(default_factory=list)
    reason: str | None = None
    error: str | None = None
    error_details: dict[str, object] | None = None
    approval_id: str | None = None
    approval_tool: str | None = None
    approval_level: str | None = None
    approval_reason: str | None = None

    def transition(
        self,
        status: RunStatus | str,
        *,
        reason: str | None = None,
        error: str | None = None,
        error_details: dict[str, object] | None = None,
    ) -> None:
        target = RunStatus(status)
        if target not in _ALLOWED_TRANSITIONS[self.status]:
            raise RunStateTransitionError(
                f"Cannot transition run {self.run_id!r} from "
                f"{self.status.value!r} to {target.value!r}"
            )
        self.status = target
        if reason is not None:
            self.reason = _bounded_text(reason)
        if error is not None:
            self.error = _bounded_text(error)
        if error_details is not None:
            self.error_details = _bounded_error_details(error_details)
        self.updated_at = _now()

    def record_event(
        self,
        event_type: str,
        *,
        current_skill: str | None = None,
        current_tool: str | None = None,
        tool_call_id: str | None = None,
        remove_tool_id: str | None = None,
        clear_skill: bool = False,
        clear_tool: bool = False,
    ) -> None:
        self.event_seq += 1
        self.last_event_type = _bounded_text(event_type)
        if current_skill is not None:
            self.current_skill = _bounded_text(current_skill)
        elif clear_skill:
            self.current_skill = None
        if current_tool is not None:
            bounded_name = _bounded_text(current_tool)
            bounded_id = _bounded_text(tool_call_id) or ""
            if bounded_name is not None:
                if bounded_id:
                    self.active_tools = [
                        entry for entry in self.active_tools if entry.get("id") != bounded_id
                    ]
                if len(self.active_tools) < 16:
                    self.active_tools.append({"id": bounded_id, "name": bounded_name})
                self.current_tool = self.active_tools[0]["name"]
        elif remove_tool_id is not None:
            bounded_id = _bounded_text(remove_tool_id)
            if bounded_id is not None:
                remaining = [
                    entry for entry in self.active_tools if entry.get("id") != bounded_id
                ]
                if len(remaining) != len(self.active_tools):
                    self.active_tools = remaining
                elif self.active_tools:
                    # Legacy start without id followed by result with id
                    self.active_tools.pop(0)
            self.current_tool = self.active_tools[0]["name"] if self.active_tools else None
        elif clear_tool:
            self.active_tools = []
            self.current_tool = None
        self.updated_at = _now()

    def to_dict(self) -> dict[str, object | None]:
        return {
            "run_id": self.run_id,
            "agent_id": self.agent_id,
            "session_id": self.session_id,
            "message_id": self.message_id,
            "identity_id": self.identity_id,
            "working_dir": self.working_dir,
            "forced_skill": self.forced_skill,
            "status": self.status.value,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "event_seq": self.event_seq,
            "last_event_type": self.last_event_type,
            "current_skill": self.current_skill,
            "current_tool": self.current_tool,
            "active_tools": [dict(entry) for entry in self.active_tools],
            "reason": self.reason,
            "error": self.error,
            "error_details": self.error_details,
            "approval_id": self.approval_id,
            "approval_tool": self.approval_tool,
            "approval_level": self.approval_level,
            "approval_reason": self.approval_reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> "RunState":
        try:
            run_id = str(data["run_id"])
            agent_id = str(data["agent_id"])
            status = RunStatus(str(data["status"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise RunStateError("Invalid persisted run state") from exc

        event_seq = data.get("event_seq", 0)
        try:
            parsed_event_seq = max(0, int(event_seq))
        except (TypeError, ValueError) as exc:
            raise RunStateError("Invalid persisted run event sequence") from exc

        raw_active_tools = data.get("active_tools")
        active_tools: list[dict[str, str]] = []
        if isinstance(raw_active_tools, list):
            for entry in raw_active_tools[:16]:
                if isinstance(entry, dict):
                    name = _bounded_text(entry.get("name"))
                    if name is not None:
                        active_tools.append({
                            "id": _bounded_text(entry.get("id")) or "",
                            "name": name,
                        })
        current_tool = _bounded_text(data.get("current_tool"))
        if current_tool is None and active_tools:
            current_tool = active_tools[0]["name"]

        return cls(
            run_id=run_id,
            agent_id=agent_id,
            session_id=_bounded_text(data.get("session_id")),
            message_id=_bounded_text(data.get("message_id")),
            identity_id=_bounded_text(data.get("identity_id")),
            working_dir=_bounded_text(data.get("working_dir"), limit=1024),
            forced_skill=_bounded_text(data.get("forced_skill")),
            status=status,
            created_at=str(data.get("created_at") or _now()),
            updated_at=str(data.get("updated_at") or _now()),
            event_seq=parsed_event_seq,
            last_event_type=_bounded_text(data.get("last_event_type")),
            current_skill=_bounded_text(data.get("current_skill")),
            current_tool=current_tool,
            active_tools=active_tools,
            reason=_bounded_text(data.get("reason")),
            error=_bounded_text(data.get("error")),
            error_details=_bounded_error_details(data.get("error_details")),
            approval_id=_bounded_text(data.get("approval_id")),
            approval_tool=_bounded_text(data.get("approval_tool")),
            approval_level=_bounded_text(data.get("approval_level")),
            approval_reason=_bounded_text(data.get("approval_reason")),
        )


@dataclass(frozen=True)
class RunScope:
    """Identity and request coordinates that one persisted run is bound to."""

    agent_id: str
    session_id: str | None = None
    message_id: str | None = None
    identity_id: str | None = None
    working_dir: str | None = None
    forced_skill: str | None = None

    @classmethod
    def create(
        cls,
        *,
        agent_id: str,
        session_id: str | None = None,
        message_id: str | None = None,
        identity_id: str | None = None,
        working_dir: str | None = None,
        forced_skill: str | None = None,
    ) -> "RunScope":
        return cls(
            agent_id=_bounded_text(agent_id) or "unknown",
            session_id=_bounded_text(session_id),
            message_id=_bounded_text(message_id),
            identity_id=_bounded_text(identity_id),
            working_dir=_bounded_text(working_dir, limit=1024),
            forced_skill=_bounded_text(forced_skill),
        )

    @classmethod
    def from_state(cls, state: RunState) -> "RunScope":
        return cls(
            agent_id=state.agent_id,
            session_id=state.session_id,
            message_id=state.message_id,
            identity_id=state.identity_id,
            working_dir=state.working_dir,
            forced_skill=state.forced_skill,
        )

    def mismatched_fields(self, state: RunState) -> list[str]:
        persisted = self.from_state(state)
        return [
            field_name
            for field_name in (
                "agent_id",
                "session_id",
                "message_id",
                "identity_id",
                "working_dir",
                "forced_skill",
            )
            if getattr(persisted, field_name) != getattr(self, field_name)
        ]


def _fsync_directory(path: Path) -> None:
    """Persist an ``os.replace`` so a power loss cannot lose the rename.

    File contents are fsynced before the rename; syncing the parent directory
    afterward makes the rename entry itself durable.  Best-effort: some
    platforms reject directory fsync, and the already-fsynced file data
    survives regardless.
    """
    try:
        dir_fd = os.open(path, os.O_RDONLY)
    except OSError:
        logger.warning("cannot open runs directory for fsync: %s", path, exc_info=True)
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        logger.warning("directory fsync failed for runs directory: %s", path, exc_info=True)
    finally:
        os.close(dir_fd)


class RunStateStore:
    """Atomic, private JSON persistence for run metadata."""

    def __init__(self, profile_dir: Path) -> None:
        self.root = Path(profile_dir) / "runs"
        self.root.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
        self.root.chmod(PRIVATE_DIR_MODE)
        self._lock = _root_lock(self.root)
        # run_id -> (buffered event count, last buffered event type)
        self._deferred: dict[str, tuple[int, str | None]] = {}

    @staticmethod
    def _validate_run_id(run_id: str) -> str:
        if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id):
            raise ValueError("invalid run id")
        return run_id

    def _path(self, run_id: str) -> Path:
        return self.root / f"{self._validate_run_id(run_id)}.json"

    def create(
        self,
        run_id: str,
        *,
        agent_id: str,
        session_id: str | None = None,
        message_id: str | None = None,
        identity_id: str | None = None,
        working_dir: str | None = None,
        forced_skill: str | None = None,
    ) -> RunState:
        with self._lock:
            path = self._path(run_id)
            if path.exists():
                raise RunStateError(f"Run state already exists for {run_id!r}")
            state = RunState(
                run_id=run_id,
                agent_id=_bounded_text(agent_id) or "unknown",
                session_id=_bounded_text(session_id),
                message_id=_bounded_text(message_id),
                identity_id=_bounded_text(identity_id),
                working_dir=_bounded_text(working_dir, limit=1024),
                forced_skill=_bounded_text(forced_skill),
            )
            self.save(state)
            return state

    def validate_resume(
        self,
        run_id: str,
        *,
        scope: RunScope | None = None,
    ) -> RunState:
        """Validate resume ownership and status without changing persisted state."""
        state = self._require(run_id)
        if scope is not None:
            mismatches = scope.mismatched_fields(state)
            if mismatches:
                raise RunScopeMismatchError(
                    f"Run {run_id!r} does not match resume scope fields: "
                    f"{', '.join(mismatches)}"
                )
        if state.status not in {
            RunStatus.INCOMPLETE,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
        }:
            raise RunStateTransitionError(
                f"Run {run_id!r} is not resumable from {state.status.value!r}"
            )
        return state

    def resume(self, run_id: str, *, scope: RunScope | None = None) -> RunState:
        """Resume a recoverable run without allowing completed work to rerun."""
        with self._lock:
            state = self.validate_resume(run_id, scope=scope)
            state.transition(RunStatus.RUNNING, reason="resumed")
            state.record_event("run_resumed")
            self.save(state)
            return state

    def bind_identity(self, run_id: str, identity_id: str) -> RunState:
        """Persist the identity selected during runtime preparation."""
        with self._lock:
            state = self._require(run_id)
            normalized = _bounded_text(identity_id)
            if normalized is None:
                raise ValueError("identity id is required")
            if state.identity_id not in {None, normalized}:
                raise RunScopeMismatchError(
                    f"Run {run_id!r} is already bound to a different identity"
                )
            if state.identity_id == normalized:
                return state
            state.identity_id = normalized
            state.updated_at = _now()
            self.save(state)
            return state

    def request_approval(
        self,
        run_id: str,
        *,
        approval_id: str,
        tool_name: str,
        level: str,
        reason: str,
    ) -> RunState:
        with self._lock:
            state = self._require(run_id)
            if state.status is not RunStatus.RUNNING:
                raise RunStateTransitionError(
                    f"Run {run_id!r} cannot request approval from {state.status.value!r}"
                )
            state.approval_id = _bounded_text(approval_id)
            state.approval_tool = _bounded_text(tool_name)
            state.approval_level = _bounded_text(level)
            state.approval_reason = _bounded_text(reason)
            state.record_event("approval_required", clear_tool=True)
            state.transition(RunStatus.WAITING_APPROVAL, reason=reason)
            self.save(state)
            return state

    def resolve_approval(
        self,
        run_id: str,
        approval_id: str,
        *,
        approved: bool,
        event_type: str | None = None,
        reason: str | None = None,
    ) -> RunState:
        """Clear a pending approval and return the run to its execution state.

        ``event_type`` and ``reason`` let the engine record automatic
        resolutions such as an approval timeout without pretending that the
        user explicitly denied the request.
        """
        with self._lock:
            state = self._require(run_id)
            if state.status is not RunStatus.WAITING_APPROVAL:
                raise RunStateTransitionError(
                    f"Run {run_id!r} is not waiting for approval"
                )
            if state.approval_id != approval_id:
                raise RunStateError("Approval request does not match the pending run")
            state.approval_id = None
            state.approval_tool = None
            state.approval_level = None
            state.approval_reason = None
            resolution = "approval_granted" if approved else "approval_denied"
            state.record_event(event_type or resolution)
            state.transition(
                RunStatus.RUNNING,
                reason=reason or resolution,
            )
            self.save(state)
            return state

    def resolve_approval_if_waiting(
        self,
        run_id: str,
        approval_id: str,
        *,
        approved: bool,
        event_type: str | None = None,
        reason: str | None = None,
    ) -> RunState:
        """Atomically resolve a pending approval only when still waiting.

        Unlike :meth:`resolve_approval`, this never raises for a run that has
        already left ``WAITING_APPROVAL`` (e.g. a concurrent resolution won);
        it returns the current state unchanged.  Replaying a
        ``TOOL_CALL_RESULT`` approval outcome must be idempotent: the engine's
        worker thread and the server's event loop both touch the same run, so
        a separate lock-free read followed by a locked write is a TOCTOU race.
        """
        with self._lock:
            state = self._require(run_id)
            if state.status is not RunStatus.WAITING_APPROVAL:
                return state
            if state.approval_id != approval_id:
                return state
            state.approval_id = None
            state.approval_tool = None
            state.approval_level = None
            state.approval_reason = None
            resolution = "approval_granted" if approved else "approval_denied"
            state.record_event(event_type or resolution)
            state.transition(
                RunStatus.RUNNING,
                reason=reason or resolution,
            )
            self.save(state)
            return state

    def recover_interrupted(self) -> list[str]:
        """Mark runs left active by a previous server process as resumable.

        A live approval continuation only exists in that process's memory, so
        neither a queued/running run nor a waiting approval can safely remain
        active after startup.  ``CANCELLED`` is intentionally resumable and
        preserves the existing ledger-based replay safeguards.
        """
        recovered: list[str] = []
        with self._lock:
            for path in sorted(self.root.glob("*.json")):
                run_id = path.stem
                if not _RUN_ID_RE.fullmatch(run_id):
                    continue
                try:
                    state = self.get(run_id)
                except RunStateError:
                    # A torn or edited state file must not abort startup recovery
                    # of every other run.  Leave it untouched for the operator
                    # rather than silently writing a second copy over it.
                    logger.warning(
                        "skipping unrecoverable run state file %s", path.name,
                        exc_info=True,
                    )
                    continue
                if state is None or state.status not in {
                    RunStatus.QUEUED,
                    RunStatus.RUNNING,
                    RunStatus.WAITING_APPROVAL,
                }:
                    continue
                state.approval_id = None
                state.approval_tool = None
                state.approval_level = None
                state.approval_reason = None
                state.record_event("run_interrupted", clear_skill=True, clear_tool=True)
                state.transition(RunStatus.CANCELLED, reason="server_restarted")
                self.save(state)
                recovered.append(run_id)
        return recovered

    def list_states(self) -> list[RunState]:
        """Return readable run states for startup reconciliation.

        A malformed state file is left untouched and does not prevent healthy
        runs from being reconciled into their observability summaries.
        """
        states: list[RunState] = []
        with self._lock:
            for path in sorted(self.root.glob("*.json")):
                run_id = path.stem
                if not _RUN_ID_RE.fullmatch(run_id):
                    continue
                try:
                    state = self.get(run_id)
                except RunStateError:
                    logger.warning(
                        "skipping unreadable run state file %s during listing",
                        path.name,
                        exc_info=True,
                    )
                    continue
                if state is not None:
                    states.append(state)
        return states

    def get(self, run_id: str) -> RunState | None:
        path = self._path(run_id)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RunStateError(f"Unable to read run state for {run_id!r}") from exc
        if not isinstance(data, dict):
            raise RunStateError(f"Invalid run state payload for {run_id!r}")
        state = RunState.from_dict(data)
        if state.run_id != run_id:
            raise RunStateError(f"Run state id mismatch for {run_id!r}")
        self._apply_deferred(state)
        return state

    def prune(self, run_id: str) -> bool:
        """Delete a finished run's state file; refuse while it is still live.

        Observability retention decides *when* a run leaves the window, but the
        filename and "is this run still executing?" belong here -- the two
        stores share ``profile_dir/runs`` and nothing but a matching string
        literal kept them in step.

        The refusal is not theoretical: a resumed run keeps the ``finished_at``
        of its previous attempt in the summary index, so it can be picked as a
        retention candidate *while it runs*.  Deleting its state then strands
        it -- every later transition raises (best-effort, so silently), it never
        reaches a terminal status, and an approval it raises never becomes
        visible to the server, leaving the tool to sit out its timeout.
        """
        run_id = self._validate_run_id(run_id)
        with self._lock:
            try:
                state = self.get(run_id)
            except (RunStateError, OSError, ValueError):
                state = None
            if state is not None and state.status in _LIVE_RUN_STATUSES:
                return False
            self._path(run_id).unlink(missing_ok=True)
            self._deferred.pop(run_id, None)
            try:
                from engine.tool.ledger import ToolExecutionLedger

                ToolExecutionLedger.prune_run(self.root.parent, run_id)
            except Exception:
                # Best-effort cleanup: ledger pruning must never prevent run
                # state retention from progressing.
                pass
            return True

    def defer_event(self, run_id: str, event_type: str) -> None:
        """Buffer a progress-only event instead of rewriting the state file.

        Projecting an event is a read-modify-write of the JSON state, and
        :meth:`save` costs two fsyncs (the file, then the parent directory to
        make the rename durable).  That ran once per event, inline on the SSE
        delivery path: a tool-heavy 40-iteration turn paid hundreds of them and
        stalled token delivery on a busy disk.

        Buffering rather than dropping keeps ``event_seq`` an exact count of
        every delivered event; the deltas are folded back in by
        :meth:`_apply_deferred` on the next read and made durable by the next
        :meth:`save`.  A crash before that write loses the counter, never the
        status — which is what resume and approval recovery read.
        """
        run_id = self._validate_run_id(run_id)
        with self._lock:
            count, _ = self._deferred.get(run_id, (0, None))
            self._deferred[run_id] = (count + 1, _bounded_text(event_type))

    def _apply_deferred(self, state: RunState) -> None:
        """Fold buffered progress deltas into a freshly read state.

        Applied on read rather than on write so the buffered events land
        *before* whatever the current caller is about to record, keeping
        ``last_event_type`` in stream order.  Not popped here: a read that
        never reaches ``save`` (``validate_resume``) must not drop them, and
        re-applying to another fresh read is idempotent.
        """
        buffered = self._deferred.get(state.run_id)
        if buffered is None:
            return
        count, last_event_type = buffered
        state.event_seq += count
        if last_event_type is not None:
            state.last_event_type = last_event_type

    def save(self, state: RunState) -> None:
        path = self._path(state.run_id)
        # ``state`` already carries the buffered deltas (applied by ``get``);
        # this write makes them durable, so the buffer has done its job.
        self._deferred.pop(state.run_id, None)
        payload = json.dumps(
            state.to_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        temp_path = self.root / f".{state.run_id}.{uuid4().hex}.tmp"
        try:
            fd = os.open(
                temp_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                PRIVATE_FILE_MODE,
            )
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, path)
            path.chmod(PRIVATE_FILE_MODE)
            _fsync_directory(self.root)
        except OSError as exc:
            temp_path.unlink(missing_ok=True)
            raise RunStateError(f"Unable to save run state for {state.run_id!r}") from exc

    def transition(
        self,
        run_id: str,
        status: RunStatus | str,
        *,
        event_type: str | None = None,
        reason: str | None = None,
        error: str | None = None,
        error_details: dict[str, object] | None = None,
    ) -> RunState:
        with self._lock:
            state = self._require(run_id)
            if event_type is not None:
                state.record_event(event_type)
            state.transition(
                status,
                reason=reason,
                error=error,
                error_details=error_details,
            )
            self.save(state)
            return state

    def record_event(
        self,
        run_id: str,
        event_type: str,
        *,
        current_skill: str | None = None,
        current_tool: str | None = None,
        tool_call_id: str | None = None,
        remove_tool_id: str | None = None,
        clear_skill: bool = False,
        clear_tool: bool = False,
    ) -> RunState:
        with self._lock:
            state = self._require(run_id)
            state.record_event(
                event_type,
                current_skill=current_skill,
                current_tool=current_tool,
                tool_call_id=tool_call_id,
                remove_tool_id=remove_tool_id,
                clear_skill=clear_skill,
                clear_tool=clear_tool,
            )
            self.save(state)
            return state

    def _require(self, run_id: str) -> RunState:
        state = self.get(run_id)
        if state is None:
            raise RunStateError(f"Run state not found for {run_id!r}")
        return state


def project_execution_event(
    store: RunStateStore | None,
    run_id: str,
    event: ExecutionEvent,
) -> None:
    """Project an execution event into durable runtime-control state.

    This belongs to the execution control plane rather than observability:
    the state determines whether a run can be resumed or needs approval.  It
    is deliberately best-effort so a corrupt state file never interrupts an
    otherwise valid run.
    """
    if store is None:
        return
    if event.type in _HIGH_FREQUENCY_STREAM_EVENTS:
        return
    try:
        event_type = event.type.value
        if event.type in _DEFERRED_STATE_EVENTS:
            store.defer_event(run_id, event_type)
            return
        if event.type is EventType.RUN_STARTED:
            store.transition(run_id, RunStatus.RUNNING, event_type=event_type)
            return
        if event.type is EventType.RUN_FINISHED:
            status = RunStatus(str(event.data.get("status", RunStatus.FAILED.value)))
            reason = event.data.get("reason")
            store.transition(
                run_id,
                status,
                event_type=event_type,
                reason=str(reason) if reason is not None else None,
                error=str(reason) if status is RunStatus.FAILED and reason is not None else None,
                error_details=(
                    _bounded_error_details(event.data.get("error"))
                    if status is RunStatus.FAILED
                    else None
                ),
            )
            return

        kwargs: dict[str, object] = {}
        if event.type is EventType.SKILL_START:
            kwargs["current_skill"] = event.data.get("skill")
        elif event.type is EventType.SKILL_END:
            kwargs["clear_skill"] = True
        elif event.type is EventType.TOOL_CALL_START:
            kwargs["current_tool"] = event.data.get("name")
            if event.data.get("id") is not None:
                kwargs["tool_call_id"] = event.data.get("id")
        elif event.type is EventType.TOOL_CALL_RESULT:
            if event.data.get("approval_required"):
                store.request_approval(
                    run_id,
                    approval_id=str(event.data.get("approval_id") or ""),
                    tool_name=str(event.data.get("tool") or "tool"),
                    level=str(event.data.get("level") or "execute"),
                    reason=str(event.data.get("reason") or "Approval required"),
                )
                return
            approval_outcome = str(event.data.get("approval_outcome") or "")
            if approval_outcome == "granted":
                store.resolve_approval_if_waiting(
                    run_id,
                    str(event.data.get("approval_id") or ""),
                    approved=True,
                    event_type=event_type,
                    reason="approval_granted",
                )
                # resolve_approval_if_waiting records the event and clears the
                # pending approval atomically, so returning here keeps one source
                # TOOL_CALL_RESULT at exactly one event_seq increment.  No
                # clear_tool is needed on this path: request_approval already
                # cleared current_tool when the approval was raised, and no
                # TOOL_CALL_START is re-emitted for the resumed call.
                return
            elif approval_outcome in {"denied", "timed_out"}:
                store.resolve_approval_if_waiting(
                    run_id,
                    str(event.data.get("approval_id") or ""),
                    approved=False,
                    event_type=event_type,
                    reason=f"approval_{approval_outcome}",
                )
                return
            if event.data.get("id") is not None:
                kwargs["remove_tool_id"] = event.data.get("id")
            else:
                kwargs["clear_tool"] = True
        store.record_event(run_id, event_type, **kwargs)
    except (RunStateError, ValueError, TypeError):
        # Run control state must not take down an otherwise valid execution.
        import logging

        logging.getLogger(__name__).warning(
            "failed to project run state event (run=%s, event=%s)",
            run_id,
            event.type.value,
            exc_info=True,
        )
