"""Execution harness for Agent-Smith live & replay evaluations.

Runs each :class:`EvalCase` end-to-end through the public Engine seam
(``run_stream_with_runtime``) inside a fresh temporary data directory and
workspace, so evaluations never touch the user's real ``~/.agent-smith``
memory, audit log, or SQLite database.

Two execution modes share the exact same harness:

* ``live`` — drives the real configured LLM, scores world-state outcomes, and
  optionally writes portable golden recordings (replacing ephemeral workspace
  paths with ``{{EVAL_WORKSPACE}}``).
* ``replay`` — feeds recorded turns via :class:`engine.llm.replay.ReplayLLM`
  through the full engine pipeline (context assembly, routing, ToolPolicy,
  ToolGuard, FactGate, approvals, and real tool execution against a fresh
  workspace) at zero token cost.
"""

from __future__ import annotations

import ipaddress
import json
import shutil
import socket
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Sequence
from urllib.parse import urlsplit

from common import config as common_config
from common.paths import PRIVATE_DIR_MODE, AppPaths
from common.yaml_utils import YamlConfigError
from engine.execution import (
    EngineRequest,
    EventType,
    RuntimeContext,
    RuntimeServices,
    TaskBudgetLimits,
    run_stream_with_runtime,
)
from engine.identity import load_identity_catalog
from engine.llm.contracts import LLMProviderConfig
from engine.llm.factory import create_llm_client
from engine.llm.model_config import LLMUsage, build_llm_client, resolve_llm_config
from engine.llm.port import LLMPort
from engine.llm.replay import RecordingLLM, ReplayLLM, load_recording
from engine.safety.approval import APPROVAL_BROKER
from engine.safety.tool_guard import ToolGuard
from engine.skill.registry import SkillRegistry
from engine.tool.registry import CORE_EAGER_TOOL_NAMES, ToolRegistry

from .cases import CaseOutcome, EvalCase

EvalMode = Literal["live", "replay"]

WORKSPACE_PLACEHOLDER = "{{EVAL_WORKSPACE}}"
GOLDEN_DIR = Path(__file__).resolve().parent / "golden"
BASELINE_PATH = Path(__file__).resolve().parent / "baseline.json"
_BENCHMARK_PROXY_NET = ipaddress.ip_network("198.18.0.0/15")


@dataclass(frozen=True)
class CaseResult:
    """Measured outcome and resource usage for one evaluation case."""

    case_id: str
    category: str
    mode: EvalMode
    passed: bool
    failure_reason: str | None
    terminal_status: str | None
    terminal_reason: str | None
    tool_calls: tuple[str, ...]
    max_tool_calls: int
    approval_count: int
    llm_turns: int
    input_tokens: int
    output_tokens: int
    total_tokens: int
    cache_read_tokens: int
    elapsed_seconds: float
    final_text_preview: str
    recorded_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "category": self.category,
            "mode": self.mode,
            "passed": self.passed,
            "failure_reason": self.failure_reason,
            "terminal_status": self.terminal_status,
            "terminal_reason": self.terminal_reason,
            "tool_calls": list(self.tool_calls),
            "tool_call_count": len(self.tool_calls),
            "max_tool_calls": self.max_tool_calls,
            "approval_count": self.approval_count,
            "llm_turns": self.llm_turns,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "final_text_preview": self.final_text_preview,
            "recorded_path": self.recorded_path,
        }


@dataclass(frozen=True)
class EvalReport:
    """Aggregated scorecard across a batch of evaluation cases."""

    mode: EvalMode
    model: str
    provider: str
    results: tuple[CaseResult, ...] = field(default_factory=tuple)

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def passed(self) -> int:
        return sum(1 for item in self.results if item.passed)

    @property
    def pass_rate(self) -> float:
        return (self.passed / self.total) if self.total else 0.0

    @property
    def total_tokens(self) -> int:
        return sum(item.total_tokens for item in self.results)

    @property
    def total_elapsed_seconds(self) -> float:
        return sum(item.elapsed_seconds for item in self.results)

    def by_category(self) -> dict[str, dict[str, Any]]:
        buckets: dict[str, list[CaseResult]] = {}
        for item in self.results:
            buckets.setdefault(item.category, []).append(item)
        summary: dict[str, dict[str, Any]] = {}
        for category, items in buckets.items():
            passed = sum(1 for item in items if item.passed)
            summary[category] = {
                "passed": passed,
                "total": len(items),
                "pass_rate": round(passed / len(items), 4),
                "avg_tool_calls": round(
                    sum(len(item.tool_calls) for item in items) / len(items), 2
                ),
                "total_tokens": sum(item.total_tokens for item in items),
            }
        return summary

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "provider": self.provider,
            "model": self.model,
            "passed": self.passed,
            "total": self.total,
            "pass_rate": round(self.pass_rate, 4),
            "total_tokens": self.total_tokens,
            "total_elapsed_seconds": round(self.total_elapsed_seconds, 3),
            "by_category": self.by_category(),
            "results": [item.to_dict() for item in self.results],
        }

    def to_markdown(self) -> str:
        lines = [
            f"### Agent-Smith Eval Scorecard (`mode={self.mode}`, `model={self.model}`)",
            "",
            f"- **Pass rate**: {self.passed}/{self.total} ({self.pass_rate * 100:.1f}%)",
            f"- **Total tokens**: {self.total_tokens:,}",
            f"- **Total elapsed**: {self.total_elapsed_seconds:.2f}s",
            "",
            "| Case | Category | Pass | Tools (max) | Turns | Tokens | Time | Notes |",
            "|---|---|---|---:|---:|---:|---:|---|",
        ]
        for item in self.results:
            mark = "PASS" if item.passed else "FAIL"
            tools_str = f"{len(item.tool_calls)}/{item.max_tool_calls}"
            note = item.failure_reason or (
                ", ".join(item.tool_calls) if item.tool_calls else "(no tools)"
            )
            if len(note) > 72:
                note = note[:69] + "..."
            lines.append(
                f"| `{item.case_id}` | {item.category} | {mark} | {tools_str} | "
                f"{item.llm_turns} | {item.total_tokens} | {item.elapsed_seconds:.2f}s | {note} |"
            )
        return "\n".join(lines)


def compare_reports(
    baseline: dict[str, Any],
    current: dict[str, Any],
) -> str:
    """Render a concise Markdown A/B comparison between two EvalReport dicts."""
    base_total = int(baseline.get("total") or 0)
    curr_total = int(current.get("total") or 0)
    base_passed = int(baseline.get("passed") or 0)
    curr_passed = int(current.get("passed") or 0)
    base_tokens = int(baseline.get("total_tokens") or 0)
    curr_tokens = int(current.get("total_tokens") or 0)
    base_elapsed = float(baseline.get("total_elapsed_seconds") or 0.0)
    curr_elapsed = float(current.get("total_elapsed_seconds") or 0.0)

    def _pct(old: float, new: float) -> str:
        if old <= 0:
            return "n/a"
        delta = (new - old) / old * 100.0
        sign = "+" if delta > 0 else ""
        return f"{sign}{delta:.1f}%"

    base_by_id = {
        row["case_id"]: row for row in baseline.get("results", []) if isinstance(row, dict)
    }
    curr_by_id = {
        row["case_id"]: row for row in current.get("results", []) if isinstance(row, dict)
    }
    shared_ids = [cid for cid in curr_by_id if cid in base_by_id]

    shared_base_tokens = sum(int(base_by_id[c].get("total_tokens") or 0) for c in shared_ids)
    shared_curr_tokens = sum(int(curr_by_id[c].get("total_tokens") or 0) for c in shared_ids)
    shared_base_tools = sum(int(base_by_id[c].get("tool_call_count") or 0) for c in shared_ids)
    shared_curr_tools = sum(int(curr_by_id[c].get("tool_call_count") or 0) for c in shared_ids)

    lines = [
        "### Eval Comparison (Baseline vs Current)",
        "",
        "| Metric | Baseline | Current | Delta |",
        "|---|---:|---:|---:|",
        f"| Pass rate | {base_passed}/{base_total} | {curr_passed}/{curr_total} | {curr_passed - base_passed:+d} |",
        f"| Total tokens | {base_tokens:,} | {curr_tokens:,} | {_pct(base_tokens, curr_tokens)} |",
        f"| Total elapsed | {base_elapsed:.2f}s | {curr_elapsed:.2f}s | {_pct(base_elapsed, curr_elapsed)} |",
    ]
    if shared_ids:
        lines.append(
            f"| Shared ({len(shared_ids)}) tokens | {shared_base_tokens:,} | "
            f"{shared_curr_tokens:,} | {_pct(shared_base_tokens, shared_curr_tokens)} |"
        )
        lines.append(
            f"| Shared ({len(shared_ids)}) tool calls | {shared_base_tools} | "
            f"{shared_curr_tools} | {_pct(shared_base_tools, shared_curr_tools)} |"
        )

    regressions: list[str] = []
    improvements: list[str] = []
    for cid in shared_ids:
        old = base_by_id[cid]
        new = curr_by_id[cid]
        if old.get("passed") and not new.get("passed"):
            regressions.append(f"- REGRESSION `{cid}`: {new.get('failure_reason')}")
        elif not old.get("passed") and new.get("passed"):
            improvements.append(f"- FIXED `{cid}`")
        else:
            old_tools = int(old.get("tool_call_count") or 0)
            new_tools = int(new.get("tool_call_count") or 0)
            if new_tools - old_tools >= 2:
                regressions.append(f"- MORE TOOLS `{cid}`: {old_tools} -> {new_tools}")
            elif old_tools - new_tools >= 2:
                improvements.append(f"- FEWER TOOLS `{cid}`: {old_tools} -> {new_tools}")

    if regressions:
        lines.extend(["", "**Regressions / Watchlist**", *regressions])
    if improvements:
        lines.extend(["", "**Improvements**", *improvements])

    return "\n".join(lines)


# ── Portable recording helpers ─────────────────────────────────────────────


def _workspace_variants(workspace: Path) -> tuple[str, ...]:
    """Return concrete string spellings of ``workspace`` longest-first."""
    candidates = {
        str(workspace),
        str(workspace.resolve()),
        workspace.as_posix(),
        workspace.resolve().as_posix(),
    }
    json_escaped = {json.dumps(item)[1:-1] for item in candidates}
    all_variants = candidates | json_escaped
    return tuple(sorted((v for v in all_variants if v), key=len, reverse=True))


TMP_ROOT_PLACEHOLDER = "{{EVAL_TMP_ROOT}}"


def _path_replacements(workspace: Path) -> tuple[tuple[str, str], ...]:
    """Return (literal, placeholder) pairs ordered longest-literal-first."""
    pairs: list[tuple[str, str]] = [
        (variant, WORKSPACE_PLACEHOLDER) for variant in _workspace_variants(workspace)
    ]
    parent = workspace.resolve().parent
    if parent != workspace.resolve():
        pairs.extend(
            (variant, TMP_ROOT_PLACEHOLDER) for variant in _workspace_variants(parent)
        )
    pairs.sort(key=lambda item: len(item[0]), reverse=True)
    return tuple(pairs)


def _apply_replacements(text: str, replacements: tuple[tuple[str, str], ...]) -> str:
    for literal, placeholder in replacements:
        text = text.replace(literal, placeholder)
    return text


def _coalesce_and_template_events(
    events: list[dict[str, Any]],
    replacements: tuple[tuple[str, str], ...],
) -> list[dict[str, Any]]:
    """Replace workspace/temp path variants even when split across consecutive delta chunks."""
    out: list[dict[str, Any]] = []
    idx = 0
    while idx < len(events):
        ev = events[idx]
        ev_type = ev.get("type")
        data = ev.get("data")
        if (
            isinstance(ev_type, str)
            and isinstance(data, dict)
            and len(data) == 1
            and "delta" in data
            and isinstance(data["delta"], str)
        ):
            buf = [data["delta"]]
            j = idx + 1
            while j < len(events):
                nxt = events[j]
                nxt_data = nxt.get("data")
                if (
                    nxt.get("type") == ev_type
                    and isinstance(nxt_data, dict)
                    and len(nxt_data) == 1
                    and "delta" in nxt_data
                    and isinstance(nxt_data["delta"], str)
                ):
                    buf.append(nxt_data["delta"])
                    j += 1
                else:
                    break
            joined = "".join(buf)
            replaced = _apply_replacements(joined, replacements)
            if replaced != joined:
                out.append({"type": ev_type, "data": {"delta": replaced}})
            else:
                out.extend(events[idx:j])
            idx = j
            continue
        if (
            ev_type == "response.function_call_arguments.delta"
            and isinstance(data, dict)
            and isinstance(data.get("arguments_delta"), str)
            and "index" in data
        ):
            call_index = data["index"]
            buf = [data["arguments_delta"]]
            j = idx + 1
            while j < len(events):
                nxt = events[j]
                nxt_data = nxt.get("data")
                if (
                    nxt.get("type") == ev_type
                    and isinstance(nxt_data, dict)
                    and set(nxt_data.keys()) == {"index", "arguments_delta"}
                    and nxt_data.get("index") == call_index
                    and isinstance(nxt_data.get("arguments_delta"), str)
                ):
                    buf.append(nxt_data["arguments_delta"])
                    j += 1
                else:
                    break
            joined = "".join(buf)
            replaced = _apply_replacements(joined, replacements)
            if replaced != joined:
                merged = {**data, "arguments_delta": replaced}
                out.append({"type": ev_type, "data": merged})
            else:
                out.extend(events[idx:j])
            idx = j
            continue
        out.append(ev)
        idx += 1
    return out


def save_portable_recording(raw_path: Path, dest_path: Path, workspace: Path) -> Path:
    """Copy a raw JSONL recording to ``dest_path`` with workspace paths templated."""
    replacements = _path_replacements(workspace)
    output_lines: list[str] = []
    for raw_line in raw_path.read_text(encoding="utf-8").splitlines():
        if not raw_line.strip():
            continue
        payload = json.loads(raw_line)
        if isinstance(payload, dict) and isinstance(payload.get("events"), list):
            payload = {
                **payload,
                "events": _coalesce_and_template_events(payload["events"], replacements),
            }
        serialized = _apply_replacements(
            json.dumps(payload, ensure_ascii=False),
            replacements,
        )
        output_lines.append(serialized)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    dest_path.write_text("\n".join(output_lines) + "\n", encoding="utf-8")
    return dest_path


def load_portable_recording(golden_path: Path, workspace: Path) -> ReplayLLM:
    """Hydrate workspace/temp placeholders for ``workspace`` and return ReplayLLM."""
    raw = golden_path.read_text(encoding="utf-8")
    resolved_ws = workspace.resolve()
    ws_escaped = json.dumps(str(resolved_ws))[1:-1]
    parent_escaped = json.dumps(str(resolved_ws.parent))[1:-1]
    hydrated = raw.replace(WORKSPACE_PLACEHOLDER, ws_escaped).replace(
        TMP_ROOT_PLACEHOLDER, parent_escaped
    )
    with tempfile.NamedTemporaryFile(
        mode="w",
        suffix=".jsonl",
        encoding="utf-8",
        delete=False,
    ) as handle:
        handle.write(hydrated)
        temp_file = Path(handle.name)
    try:
        turns = load_recording(temp_file)
    finally:
        temp_file.unlink(missing_ok=True)
    return ReplayLLM(turns)


# ── Live LLM helper ────────────────────────────────────────────────────────


def _resolves_only_to_fake_ip_proxy(base_url: str) -> bool:
    """Return True iff hostname resolves strictly within RFC 2544 fake-IP TUN range."""
    hostname = (urlsplit(base_url).hostname or "").rstrip(".").lower()
    if not hostname or hostname == "localhost" or hostname.endswith(".localhost"):
        return False
    try:
        addresses = {
            item[4][0]
            for item in socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
        }
    except socket.gaierror:
        return False
    if not addresses:
        return False
    for raw_addr in addresses:
        try:
            addr = ipaddress.ip_address(raw_addr)
        except ValueError:
            return False
        if addr not in _BENCHMARK_PROXY_NET:
            return False
    return True


def build_live_eval_client(
    config: dict[str, Any],
    *,
    allow_proxy_dns: bool = False,
) -> LLMPort:
    """Build a real LLM client from resolved config.

    Always tries the production ``build_llm_client`` validator first.  Only
    when ``allow_proxy_dns=True`` and the endpoint resolves exclusively to an
    RFC 2544 local TUN fake-IP proxy (``198.18.0.0/15``) does it bypass the
    DNS global-IP guard so developers behind Clash/Surge TUN can run live
    evals locally without weakening production SSRF rules.
    """
    try:
        return build_llm_client(config)
    except YamlConfigError as exc:
        base_url = str(config.get("base_url") or "").strip()
        if (
            allow_proxy_dns
            and "private or local IP" in str(exc)
            and base_url.startswith("https://")
            and _resolves_only_to_fake_ip_proxy(base_url)
        ):
            provider_cfg = LLMProviderConfig(
                provider=str(config.get("provider") or "openai"),
                api_key=str(config.get("api_key") or ""),
                base_url=base_url,
                model=str(config.get("model") or ""),
                stream=bool(config.get("stream", True)),
                max_output_tokens=config.get("max_output_tokens"),
                context_window=config.get("context_window"),
            )
            return create_llm_client(provider_cfg)
        raise


# ── Profile seeding & case execution ───────────────────────────────────────


def _seed_isolated_profile(project_root: Path, data_dir: Path) -> None:
    """Seed Smith's profile files into an isolated ``data_dir/agent``."""
    seed_dir = project_root / "agents" / "smith"
    agent_dir = data_dir / "agent"
    agent_dir.mkdir(parents=True, exist_ok=True)
    for item in seed_dir.rglob("*"):
        relative = item.relative_to(seed_dir)
        target = agent_dir / relative
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif item.is_file() and not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
    for sub in ("memory", "sessions", "skills"):
        (agent_dir / sub).mkdir(exist_ok=True)


async def run_case(
    case: EvalCase,
    *,
    mode: EvalMode = "replay",
    golden_dir: Path = GOLDEN_DIR,
    record: bool = False,
    live_config: dict[str, Any] | None = None,
    allow_proxy_dns: bool = False,
    budget: TaskBudgetLimits | None = None,
) -> CaseResult:
    """Execute one :class:`EvalCase` in full isolation and return its :class:`CaseResult`."""
    project_root = AppPaths.defaults().project_root
    golden_path = golden_dir / f"{case.id}.jsonl"

    resolved_live_cfg: dict[str, Any] | None = live_config
    if mode == "live" and resolved_live_cfg is None:
        resolved_live_cfg = resolve_llm_config(usage=LLMUsage.INTERACTIVE)

    previous_paths = common_config._paths_instance
    tmp_root = Path(tempfile.mkdtemp(prefix=f"smith-eval-{case.id}-")).resolve()
    data_dir = tmp_root / "agent-smith"
    workspace = tmp_root / "workspace"
    data_dir.mkdir(mode=PRIVATE_DIR_MODE)
    workspace.mkdir()

    raw_recording_path = tmp_root / "raw_recording.jsonl"
    llm_client: LLMPort | None = None
    started = time.monotonic()

    try:
        if case.setup is not None:
            case.setup(workspace)

        isolated_paths = AppPaths(data_dir=data_dir, project_root=project_root)
        common_config.reset_paths(isolated_paths)
        isolated_paths.ensure_base_dirs()
        _seed_isolated_profile(project_root, data_dir)

        if mode == "replay":
            if not golden_path.is_file():
                raise FileNotFoundError(
                    f"Golden recording missing for case {case.id!r}: {golden_path}"
                )
            llm_client = load_portable_recording(golden_path, workspace)
        else:
            assert resolved_live_cfg is not None
            base_client = build_live_eval_client(
                resolved_live_cfg,
                allow_proxy_dns=allow_proxy_dns,
            )
            llm_client = (
                RecordingLLM(base_client, raw_recording_path) if record else base_client
            )

        catalog = load_identity_catalog(isolated_paths.builtin_identities_dir, force=True)
        skill_registry = SkillRegistry()
        skill_registry.load_builtin(isolated_paths.builtin_skills_dir)

        runtime = RuntimeContext(
            agent_id="smith",
            agent_name="Smith",
            profile_dir=isolated_paths.agent_dir,
            agents_dir=project_root / "agents",
            session_id=f"eval-{case.id}-{uuid.uuid4().hex[:8]}",
            identity_catalog=catalog,
        )
        services = RuntimeServices(
            llm=llm_client,
            tool_registry=ToolRegistry(
                lazy_tool_schemas=True,
                eager_tool_names=CORE_EAGER_TOOL_NAMES,
            ),
            skill_registry=skill_registry,
            tool_guard=ToolGuard(isolated_paths.safety_rules_path),
            owns_llm_clients=False,
        )

        effective_budget = budget or TaskBudgetLimits(
            max_total_tokens=120_000,
            max_wall_seconds=150.0,
        )
        request = EngineRequest(
            message=case.message,
            working_dir=str(workspace),
            identity_id=case.identity_id,
            ephemeral=True,
            budget=effective_budget,
        )

        stream = run_stream_with_runtime(request, runtime, services)

        text_parts: list[str] = []
        tool_calls: list[str] = []
        event_types: list[EventType] = []
        approval_count = 0
        blocked_count = 0
        approval_required_count = 0
        routed_identity: str | None = None
        routed_pipeline: str | None = None
        routed_route_id: str | None = None
        llm_turns = 0
        input_tokens = 0
        output_tokens = 0
        total_tokens = 0
        cache_read_tokens = 0

        try:
            async for event in stream.stream_events():
                event_types.append(event.type)
                if event.type is EventType.TEXT_DELTA:
                    text = event.data.get("text")
                    if isinstance(text, str):
                        text_parts.append(text)
                elif event.type is EventType.ROUTE_DECIDED:
                    if isinstance(event.data.get("identity_id"), str):
                        routed_identity = event.data["identity_id"]
                    if isinstance(event.data.get("pipeline_id"), str):
                        routed_pipeline = event.data["pipeline_id"]
                    elif event.data.get("pipeline_id") is None:
                        routed_pipeline = None
                    if isinstance(event.data.get("route_id"), str):
                        routed_route_id = event.data["route_id"]
                elif event.type is EventType.TOOL_CALL_START:
                    tool_calls.append(str(event.data.get("name", "")))
                elif event.type is EventType.TOOL_CALL_RESULT:
                    if event.data.get("blocked"):
                        blocked_count += 1
                    if event.data.get("approval_required"):
                        approval_required_count += 1
                        approval_id = event.data.get("approval_id")
                        if isinstance(approval_id, str) and approval_id:
                            if case.auto_approve:
                                approval_count += 1
                                APPROVAL_BROKER.resolve(stream.run_id, approval_id, True)
                            else:
                                APPROVAL_BROKER.resolve(stream.run_id, approval_id, False)
                elif event.type is EventType.TOKEN_USAGE:
                    llm_turns += 1
                    input_tokens += int(event.data.get("input_tokens") or 0)
                    output_tokens += int(event.data.get("output_tokens") or 0)
                    total_tokens += int(event.data.get("total_tokens") or 0)
                    cache_read_tokens += int(event.data.get("cache_read_tokens") or 0)
        finally:
            await stream.aclose()

        elapsed = time.monotonic() - started
        final_text = "".join(text_parts).strip()
        outcome = CaseOutcome(
            final_text=final_text,
            tool_calls=tuple(tool_calls),
            terminal_status=stream.status,
            terminal_reason=stream.reason,
            blocked_count=blocked_count,
            approval_required_count=approval_required_count,
            routed_identity=routed_identity,
            routed_pipeline=routed_pipeline,
            routed_route_id=routed_route_id,
        )

        failure_reason: str | None = None
        awaiting_ok = (
            case.allow_awaiting_input
            and EventType.AWAITING_INPUT in event_types
            and stream.status in {"completed", "awaiting_input", "incomplete"}
            and (stream.status != "incomplete" or stream.reason == "awaiting_user_input")
        )
        completed_ok = EventType.DONE in event_types and stream.status == "completed"
        if not (completed_ok or awaiting_ok):
            tail = [et.value for et in event_types[-4:]]
            failure_reason = (
                f"run ended with status={stream.status!r} reason={stream.reason!r} tail={tail}"
            )
        elif case.allowed_tools is not None:
            disallowed = [t for t in tool_calls if t not in case.allowed_tools]
            if disallowed:
                failure_reason = f"invoked disallowed tools: {disallowed}"
        if failure_reason is None:
            failure_reason = case.check(workspace, outcome)
        if failure_reason is None and len(tool_calls) > case.max_tool_calls:
            failure_reason = (
                f"trajectory regression: {len(tool_calls)} tool calls > "
                f"max {case.max_tool_calls} ({tuple(tool_calls)})"
            )

        passed = failure_reason is None
        recorded_path_str: str | None = None
        if mode == "live" and record and passed and raw_recording_path.is_file():
            saved = save_portable_recording(raw_recording_path, golden_path, workspace)
            recorded_path_str = str(saved.relative_to(project_root))

        return CaseResult(
            case_id=case.id,
            category=case.category,
            mode=mode,
            passed=passed,
            failure_reason=failure_reason,
            terminal_status=stream.status,
            terminal_reason=stream.reason,
            tool_calls=tuple(tool_calls),
            max_tool_calls=case.max_tool_calls,
            approval_count=approval_count,
            llm_turns=llm_turns,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            cache_read_tokens=cache_read_tokens,
            elapsed_seconds=elapsed,
            final_text_preview=final_text[:200],
            recorded_path=recorded_path_str,
        )
    finally:
        if llm_client is not None:
            try:
                await llm_client.close()
            except Exception:
                pass
        common_config.reset_paths(previous_paths)
        shutil.rmtree(tmp_root, ignore_errors=True)


async def run_suite(
    cases: Sequence[EvalCase],
    *,
    mode: EvalMode = "replay",
    golden_dir: Path = GOLDEN_DIR,
    record: bool = False,
    allow_proxy_dns: bool = False,
    budget: TaskBudgetLimits | None = None,
) -> EvalReport:
    """Run all ``cases`` sequentially and assemble an :class:`EvalReport`."""
    live_config: dict[str, Any] | None = None
    provider = "replay"
    model = "replay"
    if mode == "live":
        live_config = resolve_llm_config(usage=LLMUsage.INTERACTIVE)
        provider = str(live_config.get("provider") or "openai")
        model = str(live_config.get("model") or "unknown")

    results: list[CaseResult] = []
    for case in cases:
        result = await run_case(
            case,
            mode=mode,
            golden_dir=golden_dir,
            record=record,
            live_config=live_config,
            allow_proxy_dns=allow_proxy_dns,
            budget=budget,
        )
        results.append(result)
    return EvalReport(
        mode=mode,
        model=model,
        provider=provider,
        results=tuple(results),
    )
