from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from common import config as common_config
from engine.execution import RuntimeContext, RuntimeServices, validate_execution_assets
from engine.identity import IdentityCatalog, load_identity_catalog
from engine.llm.model_config import LLMUsage, build_llm_client, resolve_llm_config
from engine.llm.factory import normalize_provider_name
from engine.llm.port import LLMPort
from engine.observability import RunObservation
from engine.safety.tool_guard import ToolGuard
from engine.skill.registry import SkillRegistry
from engine.tool.registry import CORE_EAGER_TOOL_NAMES, ToolRegistry
from engine.mcp.session_pool import MCPClientSessionPool


def _config_fingerprint(config: dict[str, Any]) -> str:
    """Stable cache key for a fully resolved LLM route."""
    return json.dumps(_normalize_llm_config(config), sort_keys=True, separators=(",", ":"), default=str)


def _normalize_llm_config(config: dict[str, Any]) -> dict[str, Any]:
    """Normalize equivalent LLM configs before cache lookup."""
    normalized = dict(config)
    # Display metadata must never affect client reuse or provider requests.
    normalized.pop("vendor", None)
    normalized["provider"] = normalize_provider_name(normalized.get("provider", ""))
    return normalized


def _recording_path(usage: LLMUsage | None) -> Path | None:
    """Resolve one route's JSONL recording target, or ``None`` when off (opt-in).

    Set ``AGENT_SMITH_RECORD_LLM=/path/to/case.jsonl`` and every model turn of
    every subsequent run appends there, ready to replay via
    :mod:`engine.llm.replay`.
    Only the *responses* are written, never the prompt — so a recording cannot
    leak conversation content, and replay does not need it (turns are served in
    recorded order rather than matched against messages).

    Each non-interactive route writes its own ``<stem>.<usage>.jsonl`` file.
    ``ReplayLLM`` serves turns by position, so a gate verdict — or the memory
    compilation that runs after the turn ends — landing between two chat turns
    would be fed back to the main loop as if it were the loop's own next turn:
    a shape error, or worse a plausible wrong answer.  The interactive route
    keeps the bare env-var path so recordings made before the split, and the
    tooling that points at them, still replay unchanged.
    """
    target = os.environ.get("AGENT_SMITH_RECORD_LLM", "").strip()
    if not target:
        return None
    path = Path(target).expanduser()
    if usage is not None and usage is not LLMUsage.INTERACTIVE:
        path = path.with_name(f"{path.stem}.{usage.value}{path.suffix}")
    return path


def _maybe_record(client: LLMPort, path: Path | None) -> LLMPort:
    """Wrap the client so real runs land in the recording ``path`` selects."""
    if path is None:
        return client
    from engine.llm.replay import RecordingLLM

    path.parent.mkdir(parents=True, exist_ok=True)
    return RecordingLLM(client, path)


@dataclass
class LLMClientManager:
    """Factory/cache for process-scoped LLM clients."""

    _clients: dict[str, LLMPort] = field(default_factory=dict)
    _lock: threading.RLock = field(default_factory=threading.RLock)

    def get(self, usage: LLMUsage) -> LLMPort:
        config = resolve_llm_config(usage=usage)
        return self.get_for_config(config, usage=usage)

    def get_for_config(
        self, config: dict[str, Any], *, usage: LLMUsage | None = None
    ) -> LLMPort:
        recording_path = _recording_path(usage)
        fingerprint = _config_fingerprint(config)
        if recording_path is not None:
            # Routes that resolve to an identical config share one cached
            # client, which would put their turns back into one file and undo
            # the per-route split.  While recording, the target is part of the
            # identity of the client being cached.
            fingerprint = f"{fingerprint}|record={recording_path}"
        with self._lock:
            client = self._clients.get(fingerprint)
            if client is None:
                client = _maybe_record(build_llm_client(config), recording_path)
                self._clients[fingerprint] = client
            return client

    async def close(self) -> None:
        with self._lock:
            clients = list({id(client): client for client in self._clients.values()}.values())
            self._clients.clear()
        for client in clients:
            await client.close()


_llm_client_manager = LLMClientManager()
_mcp_client_session_pool = MCPClientSessionPool()


def _single_line_runtime_value(value: object) -> str:
    """Return a small display-safe runtime fact without widening config exposure."""
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:200]


def _interactive_model_metadata(config: dict[str, Any]) -> dict[str, str]:
    """Expose only the active chat route's non-secret identity to the engine."""
    metadata: dict[str, str] = {}
    vendor = _single_line_runtime_value(config.get("vendor"))
    provider = _single_line_runtime_value(config.get("provider"))
    model = _single_line_runtime_value(config.get("model"))
    if vendor:
        metadata["current_vendor"] = vendor
    if provider:
        metadata["current_provider"] = normalize_provider_name(provider)
    if model:
        metadata["current_model"] = model
    return metadata


def load_runtime_identity_catalog(*, force: bool = False) -> IdentityCatalog:
    """Load the one catalog and validate its declared assets for every entry point."""
    paths = common_config.PATHS
    catalog = load_identity_catalog(paths.builtin_identities_dir, force=force)
    skill_registry = SkillRegistry()
    tool_registry = ToolRegistry()
    paths.ensure_base_dirs()
    skill_registry.load_builtin(paths.builtin_skills_dir)
    skill_registry.load_agent_skills(paths.agent_dir / "skills")
    tool_registry.load_builtin_providers(paths.builtin_tools_dir)
    validate_execution_assets(
        catalog,
        agents_dir=paths.project_root / "agents",
        skill_names=(summary["name"] for summary in skill_registry.list_summaries()),
        tool_names=tool_registry.list_tool_names(),
    )
    return catalog


def build_engine_runtime(
    agent_id: str,
    agent_name: str,
    *,
    session_id: str | None = None,
    model_profile: str | None = None,
    llm_client_manager: LLMClientManager | None = None,
) -> tuple[RuntimeContext, RuntimeServices]:
    """Build the engine runtime for the FastAPI product layer."""
    manager = llm_client_manager or _llm_client_manager
    paths = common_config.PATHS
    interactive_kwargs: dict[str, Any] = {"usage": LLMUsage.INTERACTIVE}
    if model_profile:
        interactive_kwargs["model_profile"] = model_profile
    interactive_config = resolve_llm_config(**interactive_kwargs)
    gate_config = resolve_llm_config(usage=LLMUsage.GATE)
    background_config = resolve_llm_config(usage=LLMUsage.BACKGROUND)
    runtime = RuntimeContext(
        agent_id=agent_id,
        agent_name=agent_name,
        profile_dir=paths.agent_dir,
        agents_dir=paths.project_root / "agents",
        session_id=session_id,
        metadata=_interactive_model_metadata(interactive_config),
        identity_catalog=load_runtime_identity_catalog(),
    )
    skill_registry = SkillRegistry()
    skill_registry.load_builtin(paths.builtin_skills_dir)
    services = RuntimeServices(
        llm=manager.get_for_config(interactive_config, usage=LLMUsage.INTERACTIVE),
        gate_llm=manager.get_for_config(gate_config, usage=LLMUsage.GATE),
        background_llm=manager.get_for_config(background_config, usage=LLMUsage.BACKGROUND),
        tool_registry=ToolRegistry(
            lazy_tool_schemas=True,
            eager_tool_names=CORE_EAGER_TOOL_NAMES,
        ),
        skill_registry=skill_registry,
        tool_guard=ToolGuard(paths.safety_rules_path),
        mcp_session_pool=_mcp_client_session_pool,
        owns_mcp_clients=False,
        observation_factory=RunObservation.start,
        owns_llm_clients=False,
    )
    return runtime, services


def build_memory_maintenance_services() -> RuntimeServices:
    """Build scheduler-safe services backed by process-scoped LLM clients."""
    gate_config = resolve_llm_config(usage=LLMUsage.GATE)
    background_config = resolve_llm_config(usage=LLMUsage.BACKGROUND)
    background_llm = _llm_client_manager.get_for_config(
        background_config, usage=LLMUsage.BACKGROUND
    )
    return RuntimeServices(
        llm=background_llm,
        gate_llm=_llm_client_manager.get_for_config(gate_config, usage=LLMUsage.GATE),
        background_llm=background_llm,
        tool_registry=ToolRegistry(),
        skill_registry=SkillRegistry(),
        owns_llm_clients=False,
    )


async def close_shared_llm_clients() -> None:
    """Close process-scoped MCP and LLM clients during server shutdown."""
    await _mcp_client_session_pool.close()
    await _llm_client_manager.close()


async def close_session_mcp_clients(session_id: str) -> None:
    """Release MCP resources when their owning conversation is deleted."""
    await _mcp_client_session_pool.release(session_id)
