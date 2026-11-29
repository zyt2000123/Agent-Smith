"""Tool contract, registry, and schema generation.

The tool layer deliberately does not import :mod:`engine.safety`; see the
note above ``_VALID_PERMISSION_LEVELS`` in :mod:`engine.tool.registry`.
"""

from .interface import ToolCall, ToolDefinition, ToolResult
from .ledger import ToolExecutionLedger
from .registry import CORE_EAGER_TOOL_NAMES, ToolRegistry
from .snapshot import (
    FileSnapshot,
    current_snapshot_context,
    get_snapshot,
    record_pre_write_snapshot,
    use_snapshot_context,
)

__all__ = (
    "CORE_EAGER_TOOL_NAMES",
    "ToolCall",
    "ToolDefinition",
    "ToolExecutionLedger",
    "ToolRegistry",
    "ToolResult",
    "FileSnapshot",
    "current_snapshot_context",
    "get_snapshot",
    "record_pre_write_snapshot",
    "use_snapshot_context",
)
