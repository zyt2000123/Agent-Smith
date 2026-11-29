"""Sub-agent orchestration: isolated delegated runs that return a summary."""

from .catalog import (
    DEFAULT_ISOLATION,
    SUB_AGENT_TOOL_NAME,
    SUBAGENT_ISOLATION_MODES,
    SUBAGENT_SCHEMA,
    SubAgentCatalog,
    SubAgentCatalogError,
    SubAgentSpec,
)
from .runner import (
    DEFAULT_BATCH_TOKEN_BUDGET,
    DEFAULT_MAX_PARALLEL,
    MAX_TASKS_PER_CALL,
    SubAgentOutcome,
    SubAgentProgressCallback,
    SubAgentTask,
    run_sub_agents,
    use_subagent_progress_callback,
)

__all__ = (
    "DEFAULT_BATCH_TOKEN_BUDGET",
    "DEFAULT_ISOLATION",
    "DEFAULT_MAX_PARALLEL",
    "MAX_TASKS_PER_CALL",
    "SUBAGENT_ISOLATION_MODES",
    "SUBAGENT_SCHEMA",
    "SUB_AGENT_TOOL_NAME",
    "SubAgentCatalog",
    "SubAgentCatalogError",
    "SubAgentOutcome",
    "SubAgentProgressCallback",
    "SubAgentSpec",
    "SubAgentTask",
    "run_sub_agents",
    "use_subagent_progress_callback",
)
