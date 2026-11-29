from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import logging
import os
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any

from engine.safety.approval import ApprovalScope
from engine.safety.risk import RiskTier
from engine.sandbox import ExecutionEnvironment, LocalExecutionEnvironment

from .interface import ToolCall, ToolDefinition, ToolResult
from .truncation import truncate_output

if TYPE_CHECKING:
    from engine.safety.tool_guard import ToolGuard

    from .ledger import ToolExecutionLedger

_TOOL_ALIASES = {
    "websearch": "web_search",
    "webfetch": "web_fetch",
}
# Values mirror engine.safety.tool_guard.PermissionLevel; kept as literals so
# the tool layer does not import the safety layer (which imports tool).
_VALID_PERMISSION_LEVELS = frozenset({"read", "write", "execute", "destructive"})
_VALID_APPROVAL_POLICIES = frozenset({"never", "policy", "always"})
_VALID_SIDE_EFFECTS = frozenset({"none", "write", "external", "destructive"})
_VALID_CONCURRENCY = frozenset({"safe", "serial"})
_VALID_EXECUTION_ENVIRONMENTS = frozenset({"host", "sandbox", "either"})
# Tool providers are executable server-side code.  Runtime setup may import
# only these shipped modules; the generic ``load_providers`` API intentionally
# remains available for explicit extension/test hosts.
_BUILTIN_PROVIDER_FILENAMES = frozenset(
    {
        "edit_file.py",
        "get_current_time.py",
        "git_ops.py",
        "glob_files.py",
        "grep.py",
        "list_dir.py",
        "memory_ops.py",
        "read_file.py",
        "read_pdf.py",
        "render_pdf_page.py",
        "render_ui.py",
        "shell.py",
        "skill_load.py",
        "skill_manage.py",
        "sub_agent.py",
        "todo.py",
        "web_crawl.py",
        "web_fetch.py",
        "web_search.py",
        "write_file.py",
    }
)
log = logging.getLogger(__name__)


def _meta_str_tuple(meta: dict, key: str, source: Path) -> tuple[str, ...]:
    """Read an optional list-of-strings field from TOOL_META, validating it."""
    value = meta.get(key, ())
    if isinstance(value, (list, tuple)) and all(
        isinstance(item, str) and item for item in value
    ):
        return tuple(value)
    raise ValueError(f"{source} TOOL_META.{key} must be a list of non-empty strings")


def _canonical_tool_name(name: str) -> str:
    return _TOOL_ALIASES.get(name, name)


def _is_async_callable(func: Callable) -> bool:
    return inspect.iscoroutinefunction(func) or inspect.iscoroutinefunction(
        getattr(func, "__call__", None)
    )


def _accepts_environment(func: Callable) -> bool:
    try:
        parameters = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    return "environment" in parameters


def _call_fingerprint(call: ToolCall) -> str:
    return json.dumps(
        {
            "id": call.id,
            "name": call.name,
            "arguments": call.arguments,
            "idempotency_key": call.idempotency_key,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


CORE_EAGER_TOOL_NAMES: frozenset[str] = frozenset({
    "read_file",
    "write_file",
    "edit_file",
    "list_dir",
    "glob_files",
    "grep",
    "shell",
})


class ToolRegistry:
    def __init__(
        self,
        *,
        lazy_tool_schemas: bool = False,
        eager_tool_names: Iterable[str] | None = None,
    ) -> None:
        # The product runtime enables lazy_tool_schemas to keep rarely used and
        # MCP schemas out of the first provider request, while eager_tool_names
        # keeps core everyday tools immediately callable without extra
        # get_tool_schema round-trips or prompt-cache invalidation.
        self.lazy_tool_schemas = lazy_tool_schemas
        self.eager_tool_names: frozenset[str] = frozenset(
            _canonical_tool_name(name)
            for name in (eager_tool_names or ())
            if isinstance(name, str) and name.strip()
        )
        self._tools: dict[str, tuple[ToolDefinition, Callable]] = {}
        self._enabled: set[str] | None = None
        self._execution_ledger: ToolExecutionLedger | None = None
        self._working_dir: Path | None = None
        self._active_working_dir: ContextVar[Path | None] = ContextVar(
            f"agent_smith_active_working_dir_{id(self)}",
            default=None,
        )
        self._host_environment: ExecutionEnvironment = LocalExecutionEnvironment()
        self._sandbox_environment: ExecutionEnvironment | None = None
        self._wants_environment: set[str] = set()
        self._serial_locks: dict[str, asyncio.Lock] = {}
        self._tool_guard: ToolGuard | None = None
        self._active_tool_guard: ContextVar[ToolGuard | None] = ContextVar(
            f"agent_smith_active_tool_guard_{id(self)}",
            default=None,
        )
        self._vault_store: Any | None = None
        self._authorized_call: ContextVar[
            tuple[str, str | None, ApprovalScope | None] | None
        ] = ContextVar(
            f"agent_smith_authorized_tool_call_{id(self)}",
            default=None,
        )

    def _effective_tool_guard(self) -> ToolGuard | None:
        override = self._active_tool_guard.get()
        return override if override is not None else self._tool_guard

    @contextmanager
    def use_tool_guard(self, guard: ToolGuard | None) -> Iterator[None]:
        """Task-locally override the active ToolGuard (used by ScopedToolRegistry/subagents)."""
        if guard is None:
            yield
            return
        token = self._active_tool_guard.set(guard)
        try:
            yield
        finally:
            self._active_tool_guard.reset(token)

    def bind_vault_store(self, vault_store: Any | None) -> None:
        """Bind a VaultStore for boundary-only placeholder resolution & redaction."""
        self._vault_store = vault_store

    def register(
        self,
        name: str,
        description: str,
        parameters: dict,
        func: Callable,
        *,
        hidden: bool = False,
        opaque_command: bool = False,
        network_access: bool = False,
        reads_private_data: bool = False,
        egress: bool = False,
        egress_target_arg: str = "",
        accepts_vault_placeholders: bool = False,
        path_args: Sequence[str] = (),
        list_path_args: Sequence[str] = (),
        is_write_tool: bool = False,
        permission_level: str = "",
        approval_policy: str = "never",
        read_actions: Iterable[str] = (),
        timeout_seconds: float | None = None,
        retryable: bool = False,
        side_effect: str | None = None,
        idempotent: bool = False,
        concurrency: str = "safe",
        execution_environment: str = "host",
    ) -> None:
        if name in self._tools:
            raise ValueError(f"Duplicate tool registered: {name}")
        if not isinstance(hidden, bool):
            raise ValueError(f"Tool {name} hidden must be a boolean")
        if not isinstance(opaque_command, bool):
            raise ValueError(f"Tool {name} opaque_command must be a boolean")
        if not isinstance(network_access, bool):
            raise ValueError(f"Tool {name} network_access must be a boolean")
        if not isinstance(reads_private_data, bool):
            raise ValueError(f"Tool {name} reads_private_data must be a boolean")
        if not isinstance(egress, bool):
            raise ValueError(f"Tool {name} egress must be a boolean")
        if not isinstance(egress_target_arg, str):
            raise ValueError(f"Tool {name} egress_target_arg must be a string")
        if not isinstance(accepts_vault_placeholders, bool):
            raise ValueError(f"Tool {name} accepts_vault_placeholders must be a boolean")
        if permission_level and permission_level not in _VALID_PERMISSION_LEVELS:
            raise ValueError(
                f"Tool {name} has invalid permission_level: {permission_level!r} "
                f"(expected one of {sorted(_VALID_PERMISSION_LEVELS)})"
            )
        if approval_policy not in _VALID_APPROVAL_POLICIES:
            raise ValueError(
                f"Tool {name} has invalid approval_policy: {approval_policy!r} "
                f"(expected one of {sorted(_VALID_APPROVAL_POLICIES)})"
            )
        if timeout_seconds is not None:
            if (
                isinstance(timeout_seconds, bool)
                or not isinstance(timeout_seconds, (int, float))
                or timeout_seconds <= 0
            ):
                raise ValueError(f"Tool {name} timeout_seconds must be a positive number")
            timeout_seconds = float(timeout_seconds)
        if not isinstance(retryable, bool):
            raise ValueError(f"Tool {name} retryable must be a boolean")
        resolved_side_effect = side_effect or ("write" if is_write_tool else "none")
        if resolved_side_effect not in _VALID_SIDE_EFFECTS:
            raise ValueError(
                f"Tool {name} side_effect must be one of {sorted(_VALID_SIDE_EFFECTS)}"
            )
        if (
            timeout_seconds is not None
            and resolved_side_effect != "none"
            and not _is_async_callable(func)
        ):
            raise ValueError(
                f"Tool {name} uses a synchronous side-effecting handler and cannot "
                "declare timeout_seconds; use an async handler with cooperative "
                "cancellation or omit the timeout"
            )
        if concurrency not in _VALID_CONCURRENCY:
            raise ValueError(
                f"Tool {name} concurrency must be one of {sorted(_VALID_CONCURRENCY)}"
            )
        if execution_environment not in _VALID_EXECUTION_ENVIRONMENTS:
            raise ValueError(
                f"Tool {name} execution_environment must be one of "
                f"{sorted(_VALID_EXECUTION_ENVIRONMENTS)}"
            )
        accepts_environment = _accepts_environment(func)
        if execution_environment != "host" and not accepts_environment:
            raise ValueError(
                f"Tool {name} declares execution_environment={execution_environment!r} "
                "and must accept an 'environment' parameter"
            )
        defn = ToolDefinition(
            name=name,
            description=description,
            parameters=parameters,
            hidden=hidden,
            opaque_command=opaque_command,
            network_access=network_access,
            reads_private_data=reads_private_data,
            # Force egress=True whenever network_access=True so future tools
            # cannot silently omit egress declaration.
            egress=bool(egress or network_access),
            egress_target_arg=egress_target_arg,
            accepts_vault_placeholders=accepts_vault_placeholders,
            path_args=tuple(path_args),
            list_path_args=tuple(list_path_args),
            is_write_tool=bool(is_write_tool or resolved_side_effect != "none"),
            permission_level=permission_level,
            approval_policy=approval_policy,
            read_actions=frozenset(read_actions),
            timeout_seconds=timeout_seconds,
            retryable=retryable,
            side_effect=resolved_side_effect,
            idempotent=bool(idempotent),
            concurrency=concurrency,
            execution_environment=execution_environment,
        )
        self._tools[name] = (defn, func)
        if accepts_environment:
            self._wants_environment.add(name)
        if self._tool_guard is not None:
            self._tool_guard.bind_definitions(self.definitions())

    def load_providers(
        self,
        tools_dir: Path,
        *,
        allowed_filenames: frozenset[str] | None = None,
    ) -> None:
        """Auto-discover tool providers from a directory of .py files.

        Each file should define a TOOL_META dict and an execute function.
        TOOL_META keys: name, description, parameters (JSON Schema dict).
        Optional metadata keys: hidden, opaque_command, network_access, path_args, list_path_args,
        is_write_tool, permission_level, approval_policy, read_actions — propagated onto the
        ToolDefinition so safety modules can use them instead of hardcoded
        lookup tables.
        """
        if not tools_dir.is_dir():
            return
        if allowed_filenames is None:
            provider_files = sorted(tools_dir.glob("*.py"))
        else:
            provider_files = [
                tools_dir / filename
                for filename in sorted(allowed_filenames)
                if (tools_dir / filename).is_file()
            ]
        for py_file in provider_files:
            if py_file.name.startswith("_"):
                continue
            try:
                spec = importlib.util.spec_from_file_location(py_file.stem, py_file)
                if spec is None or spec.loader is None:
                    continue
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)  # type: ignore[union-attr]
                meta: dict[str, Any] = getattr(mod, "TOOL_META", {})
                execute_fn: Callable | None = getattr(mod, "execute", None)
                if meta and execute_fn:
                    name = meta.get("name")
                    if not isinstance(name, str) or not name:
                        raise ValueError(f"{py_file} has invalid TOOL_META.name")
                    if not callable(execute_fn):
                        raise ValueError(f"{py_file} execute is not callable")
                    parameters = meta.get("parameters", {})
                    if parameters and not isinstance(parameters, dict):
                        raise ValueError(f"{py_file} TOOL_META.parameters must be a dict")
                    permission_level = meta.get("permission_level", "")
                    if not isinstance(permission_level, str):
                        raise ValueError(f"{py_file} TOOL_META.permission_level must be a string")
                    self.register(
                        name=name,
                        description=meta.get("description", ""),
                        parameters=parameters,
                        func=execute_fn,
                        hidden=meta.get("hidden", False),
                        opaque_command=meta.get("opaque_command", False),
                        network_access=meta.get("network_access", False),
                        reads_private_data=meta.get("reads_private_data", False),
                        egress=meta.get("egress", False),
                        egress_target_arg=meta.get("egress_target_arg", ""),
                        accepts_vault_placeholders=meta.get("accepts_vault_placeholders", False),
                        path_args=_meta_str_tuple(meta, "path_args", py_file),
                        list_path_args=_meta_str_tuple(meta, "list_path_args", py_file),
                        is_write_tool=bool(meta.get("is_write_tool", False)),
                        permission_level=permission_level,
                        approval_policy=meta.get("approval_policy", "never"),
                        read_actions=frozenset(_meta_str_tuple(meta, "read_actions", py_file)),
                        timeout_seconds=meta.get("timeout_seconds"),
                        retryable=meta.get("retryable", False),
                        side_effect=meta.get("side_effect"),
                        idempotent=meta.get("idempotent", False),
                        concurrency=meta.get("concurrency", "safe"),
                        execution_environment=meta.get("execution_environment", "host"),
                    )
            except ValueError as exc:
                # A contract violation — malformed TOOL_META, or a name already
                # taken by an earlier file — means this tool is simply absent from
                # the registry: the model never sees it and gets no error, and on a
                # duplicate the name silently stays with whichever file sorted
                # first.  Say so at ERROR with the consequence spelled out, rather
                # than burying it in a traceback among genuine import failures.
                log.error("Tool provider rejected, tool unavailable: %s (%s)", py_file.name, exc)
            except Exception:
                log.exception("Failed to load tool provider: %s", py_file)

    def load_builtin_providers(self, tools_dir: Path) -> None:
        """Load only shipped runtime provider modules from ``tools_dir``.

        A runtime directory is mutable project data in some deployments, so
        discovering every ``*.py`` file here would execute model-writable code
        in the server process on the next request.
        """
        self.load_providers(
            tools_dir,
            allowed_filenames=_BUILTIN_PROVIDER_FILENAMES,
        )

    def get_schemas(
        self,
        enabled: list[str] | None = None,
        *,
        include_hidden: bool = False,
    ) -> list[dict]:
        """Return OpenAI-compatible tool schemas.

        Hidden tools are metadata-only (registry helpers the model must not
        call directly).  They are excluded here — not just by the callers — so
        a scoped or explicitly-enabled view can never widen a model-facing
        schema list into the hidden set.

        ``enabled`` narrows the profile/identity allowlist; it never replaces
        it.  Asking for a single name by hand — as the lazy-schema loader does
        for whatever tool the model names — must not hand back the contract of
        a capability configuration disabled.
        """
        active = self._enabled
        if enabled is not None:
            requested = set(enabled)
            active = requested if active is None else active & requested
        result: list[dict] = []
        for name, (defn, _) in self._tools.items():
            if active is not None and name not in active:
                continue
            if defn.hidden and not include_hidden:
                continue
            result.append({
                "type": "function",
                "function": {
                    "name": defn.name,
                    "description": defn.description,
                    "parameters": defn.parameters,
                },
        })
        return result

    def scoped_to(self, names: Iterable[str]) -> "ScopedToolRegistry":
        """Return a non-mutating, per-workflow capability view.

        The identity-wide allowlist remains the outer limit.  A pipeline node
        can only narrow it; it can never re-enable a tool that identity or
        profile configuration has disabled.
        """
        return ScopedToolRegistry(self, names)

    def unavailable_tool_message(self, name: str) -> str:
        """Explain why a tool absent from this registry view cannot run."""
        canonical = _canonical_tool_name(name)
        if canonical not in self._tools:
            return f"Unknown tool: {name}"
        return f"Tool disabled: {canonical}"

    def set_enabled(self, enabled: list[str] | None) -> list[str]:
        """Restrict visible/executable tools.

        Returns configured names that are not registered. Unknown names are
        intentionally not kept in the active set, so stale config cannot expose
        phantom tools to prompts or execution.
        """
        if enabled is None:
            self._enabled = None
            return []

        requested = [
            (name, _canonical_tool_name(name))
            for name in enabled
            if isinstance(name, str) and name
        ]
        known = set(self._tools)
        self._enabled = {canonical for _, canonical in requested if canonical in known}
        return [name for name, canonical in requested if canonical not in known]

    def list_tool_names(self, *, include_disabled: bool = False) -> list[str]:
        names = sorted(self._tools)
        if include_disabled or self._enabled is None:
            return names
        return [name for name in names if name in self._enabled]

    def list_visible_tool_names(
        self,
        *,
        include_disabled: bool = False,
        include_hidden: bool = False,
    ) -> list[str]:
        """List tool names visible to a model-facing default configuration."""
        names = self.list_tool_names(include_disabled=include_disabled)
        if include_hidden:
            return names
        return [name for name in names if not self._tools[name][0].hidden]

    def get(self, name: str) -> ToolDefinition | None:
        """Return a tool's public contract for policy enforcement."""
        entry = self._tools.get(_canonical_tool_name(name))
        return entry[0] if entry is not None else None

    def wrap_tool(self, name: str, wrapper: Callable[[Callable], Callable]) -> bool:
        """Replace a tool handler while preserving its public definition."""
        tool_name = _canonical_tool_name(name)
        entry = self._tools.get(tool_name)
        if entry is None:
            return False
        defn, func = entry
        self._tools[tool_name] = (defn, wrapper(func))
        return True

    def bind_execution_ledger(self, ledger: ToolExecutionLedger | None) -> None:
        """Bind a per-run ledger used to protect side-effecting tools."""
        self._execution_ledger = ledger

    def bind_tool_guard(self, guard: ToolGuard | None) -> None:
        """Install the runtime hard-safety backstop for direct executions."""
        self._tool_guard = guard
        if guard is not None:
            guard.bind_definitions(self.definitions())

    @contextmanager
    def authorize_execution(
        self,
        call: ToolCall,
        *,
        approval_id: str | None = None,
        approval_scope: ApprovalScope | None = None,
    ) -> Iterator[None]:
        """Seal one normalized call after the runtime policy has approved it.

        The ReAct loop owns policy evaluation and any user-approval wait.  This
        short-lived permit lets :meth:`execute` distinguish that path from
        internal callers that accidentally invoke the registry directly.
        Approval-gated calls additionally require the broker-issued approval
        identifier; a matching call fingerprint alone is insufficient.
        """

        normalized = self.normalize_call(call)
        token = self._authorized_call.set(
            (_call_fingerprint(normalized), approval_id, approval_scope)
        )
        try:
            yield
        finally:
            self._authorized_call.reset(token)

    def bind_execution_environment(self, environment: ExecutionEnvironment | None) -> None:
        """Bind an execution backend without replacing the host backend.

        Tool definitions declare ``host``, ``sandbox``, or ``either``.  A
        sandbox binding augments the always-present host backend; it must
        never silently redirect host-only tools into the sandbox or vice versa.
        """
        if environment is None:
            self._sandbox_environment = None
        elif environment.name == "host":
            self._host_environment = environment
        elif environment.name == "sandbox":
            self._sandbox_environment = environment
        else:
            raise ValueError(f"Unsupported execution environment: {environment.name!r}")

    def _environment_for(
        self, required_environment: str
    ) -> ExecutionEnvironment | None:
        if required_environment == "host":
            return self._host_environment
        if required_environment == "sandbox":
            return self._sandbox_environment
        return self._sandbox_environment or self._host_environment

    def bind_working_directory(self, working_dir: str | Path | None) -> None:
        """Bind the root used for relative paths during one agent run."""
        self._working_dir = Path(working_dir).expanduser().resolve() if working_dir else None

    @contextmanager
    def use_working_directory(self, working_dir: str | Path | None) -> Iterator[None]:
        """Task-locally override the active working directory (e.g. sub-agent worktree)."""
        if working_dir is None:
            yield
            return
        resolved = Path(working_dir).expanduser().resolve()
        token = self._active_working_dir.set(resolved)
        try:
            yield
        finally:
            self._active_working_dir.reset(token)

    @property
    def working_directory(self) -> Path | None:
        """Resolved workspace bound for the current request (or task-local override)."""
        override = self._active_working_dir.get()
        return override if override is not None else self._working_dir

    def normalize_call(self, call: ToolCall) -> ToolCall:
        """Resolve declared paths against the bound project directory.

        This is deliberately performed before policy checks so the safety guard
        and the provider operate on the same canonical paths.  Optional path
        arguments whose schema default is a non-empty path (for example ``.``)
        are materialized before resolving: otherwise an omitted argument lets a
        provider silently fall back to the process working directory.
        """
        tool_name = _canonical_tool_name(call.name)
        working_dir = self.working_directory
        if working_dir is None:
            if tool_name == call.name:
                return call
            return ToolCall(
                id=call.id,
                name=tool_name,
                arguments=dict(call.arguments),
                idempotency_key=call.idempotency_key,
                declared_paths=dict(call.declared_paths),
            )

        entry = self._tools.get(tool_name)
        if entry is None:
            return call

        definition, _ = entry
        arguments = dict(call.arguments)
        # ``setdefault`` below keeps this idempotent: ``execute`` re-normalizes as
        # a backstop, and re-deriving the declared view from an already-resolved
        # argument would collapse it back onto the resolved path — silently making
        # the second (execution-time) guard check weaker than the first.
        declared_paths = dict(call.declared_paths)
        properties = (
            definition.parameters.get("properties")
            if isinstance(definition.parameters, dict)
            else None
        )
        if isinstance(properties, dict) and "cwd" in properties and not arguments.get("cwd"):
            arguments["cwd"] = str(working_dir)

        for argument_name in definition.path_args:
            value = arguments.get(argument_name)
            if not isinstance(value, str) or not value:
                parameter = properties.get(argument_name) if isinstance(properties, dict) else None
                default = parameter.get("default") if isinstance(parameter, dict) else None
                if not isinstance(default, str) or not default:
                    continue
                value = default
            candidate = Path(value).expanduser()
            if not candidate.is_absolute():
                candidate = working_dir / candidate
            # Absolutize without following symlinks, so the guard still sees the
            # component names the caller actually wrote.
            declared_paths.setdefault(argument_name, os.path.abspath(str(candidate)))
            arguments[argument_name] = str(candidate.resolve())

        return ToolCall(
            id=call.id,
            name=tool_name,
            arguments=arguments,
            idempotency_key=call.idempotency_key,
            declared_paths=declared_paths,
        )

    async def _invoke(
        self,
        func: Callable,
        arguments: dict,
        timeout_seconds: float | None,
    ) -> Any:
        async def invoke() -> Any:
            if _is_async_callable(func):
                result = func(**arguments)
            else:
                result = await asyncio.to_thread(func, **arguments)
            return await result if inspect.isawaitable(result) else result

        operation = invoke()
        if timeout_seconds is None:
            return await operation
        return await asyncio.wait_for(operation, timeout_seconds)

    @staticmethod
    def _finalize_result(result: ToolResult, tool_name: str) -> ToolResult:
        return ToolResult(
            call_id=result.call_id,
            content=truncate_output(result.content, tool_name=tool_name),
            is_error=result.is_error,
            error_kind=result.error_kind,
            retryable=result.retryable,
            timed_out=result.timed_out,
            side_effect_status=result.side_effect_status,
            metadata=dict(result.metadata),
        )

    async def _execute_registered(
        self,
        call: ToolCall,
        tool_name: str,
        defn: ToolDefinition,
        func: Callable,
        environment: ExecutionEnvironment,
    ) -> ToolResult:
        arguments: dict[str, Any] = dict(call.arguments)
        resolved_secrets: list[tuple[str, str]] = []
        active_guard = self._effective_tool_guard()
        vault_store = self._vault_store
        if vault_store is None and active_guard is not None:
            vault_store = getattr(active_guard, "vault_store", None)

        all_vault_entries = None
        if vault_store is not None:
            from common.vault import extract_vault_placeholders

            all_vault_entries = vault_store.all_entries()
            if extract_vault_placeholders(arguments):
                target_domain: str | None = None
                url_val = arguments.get("url")
                if isinstance(url_val, str) and url_val.strip():
                    import urllib.parse

                    parsed_url = urllib.parse.urlparse(url_val.strip())
                    if parsed_url.hostname:
                        target_domain = parsed_url.hostname.lower().rstrip(".")
                try:
                    arguments, resolved_secrets = vault_store.resolve_arguments(
                        tool_name,
                        arguments,
                        target_domain=target_domain,
                    )
                except Exception as exc:
                    result = ToolResult(
                        call_id=call.id,
                        content=f"[BLOCKED] {exc}",
                        is_error=True,
                        error_kind="policy_blocked",
                    )
                    return self._finalize_result(result, tool_name)

        ledger = self._execution_ledger if defn.side_effect != "none" else None
        idempotency_key = call.idempotency_key or (
            ledger.idempotency_key_for(
                call_id=call.id,
                tool_name=tool_name,
                arguments=call.arguments,
            )
            if ledger is not None
            else call.id
        )
        claimed = False
        if ledger is not None:
            decision = ledger.begin(
                call_id=call.id,
                tool_name=tool_name,
                idempotency_key=idempotency_key,
                idempotent=defn.idempotent,
            )
            if decision.result is not None:
                return decision.result
            claimed = decision.claimed

        # When the session is tainted and calling web_fetch/web_crawl on an
        # allowlisted host, pass the allowed host patterns so 3xx redirects are
        # re-validated at every hop (blocking open-redirect exfiltration).
        if (
            active_guard is not None
            and tool_name in {"web_fetch", "web_crawl"}
            and getattr(active_guard, "taint_store", None) is not None
            and active_guard.taint_store.is_tainted
            and active_guard.safety_config.taint.enabled
        ):
            allowed_hosts = (
                active_guard.safety_config.taint.allowlist.allowed_http_host_patterns()
            )
            if allowed_hosts:
                arguments["_allowed_egress_hosts"] = allowed_hosts

        if tool_name in self._wants_environment:
            # Injected last so a model-supplied "environment" argument can
            # never smuggle a fake environment past the binding.
            arguments["environment"] = environment

        def _redact_text(raw_text: str) -> tuple[str, list[str]]:
            if not resolved_secrets and not all_vault_entries:
                return raw_text, []
            from common.vault import VaultRedactor

            return VaultRedactor.redact(
                raw_text,
                resolved_secrets=resolved_secrets,
                all_entries=all_vault_entries,
            )

        redacted_keys: list[str] = []
        finished = False
        result: ToolResult | None = None
        try:
            try:
                if defn.is_write_tool and defn.path_args:
                    from .snapshot import record_pre_write_snapshot

                    record_pre_write_snapshot(call, defn)
                content = await self._invoke(func, arguments, defn.timeout_seconds)
                content_text, redacted_keys = _redact_text(str(content))
                is_error = _looks_like_tool_error(content_text)
                result = ToolResult(
                    call_id=call.id,
                    content=content_text,
                    is_error=is_error,
                    error_kind="provider_error" if is_error else None,
                    retryable=defn.retryable if is_error else False,
                    side_effect_status=(
                        "unknown" if is_error and defn.side_effect != "none"
                        else "completed" if defn.side_effect != "none"
                        else "none"
                    ),
                )
                last_cmd_result = getattr(environment, "last_result", None)
                if defn.opaque_command:
                    result.metadata["sandbox_backend"] = (
                        getattr(last_cmd_result, "sandbox_backend", None)
                        or getattr(environment, "backend_id", environment.name)
                    )
                    result.metadata["network_used"] = bool(
                        getattr(last_cmd_result, "network_used", False)
                        if last_cmd_result is not None
                        else call.arguments.get("network") is True
                    )
            except asyncio.TimeoutError:
                result = ToolResult(
                    call_id=call.id,
                    content=f"Tool timed out after {defn.timeout_seconds:g}s",
                    is_error=True,
                    error_kind="timeout",
                    retryable=defn.retryable,
                    timed_out=True,
                    side_effect_status="unknown" if defn.side_effect != "none" else "none",
                )
            except Exception as exc:
                err_text, redacted_keys = _redact_text(str(exc))
                result = ToolResult(
                    call_id=call.id,
                    content=err_text,
                    is_error=True,
                    error_kind="exception",
                    retryable=defn.retryable,
                    side_effect_status="unknown" if defn.side_effect != "none" else "none",
                )
            finally:
                # Drop resolved secret references promptly after invocation
                arguments = {}

            if resolved_secrets:
                result.metadata["vault_keys_used"] = [k for k, _ in resolved_secrets]
            if redacted_keys:
                result.metadata["vault_redacted"] = True
                result.metadata["vault_redacted_keys"] = redacted_keys

            # Plain string truncation: a thread hop costs more than the work.
            result = self._finalize_result(result, tool_name)
            if ledger is not None and claimed:
                ledger.finish(
                    call_id=call.id,
                    idempotency_key=idempotency_key,
                    result=result,
                )
                finished = True
            return result
        finally:
            if ledger is not None and claimed and not finished:
                # Guarantee a claimed row never remains wedged in 'running' on
                # cancellation or unexpected BaseException.
                fallback_result = result or ToolResult(
                    call_id=call.id,
                    content="Tool execution cancelled before completion",
                    is_error=True,
                    error_kind="cancelled",
                    retryable=defn.retryable,
                    side_effect_status="unknown" if defn.side_effect != "none" else "none",
                )
                try:
                    ledger.finish(
                        call_id=call.id,
                        idempotency_key=idempotency_key,
                        result=fallback_result,
                    )
                except Exception:
                    logger.warning(
                        "Failed to finalize ledger row for %s (%s)",
                        tool_name,
                        call.id,
                        exc_info=True,
                    )

    async def execute(self, call: ToolCall) -> ToolResult:
        # ``execute`` is also used by a few internal integrations and tests
        # directly.  Normalize here as a backstop so those callers cannot skip
        # the path binding enforced by the ReAct loop.
        call = self.normalize_call(call)
        tool_name = _canonical_tool_name(call.name)

        entry = self._tools.get(tool_name)
        if entry is None:
            return ToolResult(
                call_id=call.id,
                content=f"Unknown tool: {call.name}",
                is_error=True,
                error_kind="unknown_tool",
            )

        if self._enabled is not None and tool_name not in self._enabled:
            return ToolResult(
                call_id=call.id,
                content=f"Tool disabled: {tool_name}",
                is_error=True,
                error_kind="tool_disabled",
            )

        defn, func = entry
        approval_granted = False
        approval_scope: ApprovalScope | None = None
        active_guard = self._effective_tool_guard()
        if active_guard is not None:
            # The ReAct loop already evaluated and audited this call; this is a
            # backstop for internal callers, so it must not log a second time.
            decision = active_guard.check(call, audit=False)
            authorization = self._authorized_call.get()
            authorized = (
                authorization is not None
                and authorization[0] == _call_fingerprint(call)
            )
            approval_granted = (
                authorized
                and bool(authorization[1])
                and authorization[2] == decision.approval_scope
            )
            approval_scope = decision.approval_scope

            if (
                approval_granted
                and approval_scope is not None
                and approval_scope.kind == "path"
                and decision.risk is RiskTier.ELEVATED
            ):
                from pathlib import Path
                try:
                    target_path = Path(approval_scope.target).expanduser().resolve()
                    inside_allowed = active_guard.file_guard.is_inside_allowed_dirs(target_path)
                    if inside_allowed and (target_path.is_file() or not target_path.exists()):
                        active_guard.whitelist.allow_path(str(target_path.parent))
                    else:
                        active_guard.whitelist.allow_file(str(target_path))
                except (ValueError, OSError):
                    pass
            # A project-boundary result is intentionally ``allowed=False``
            # until the approval broker grants the exact normalized call.  Do
            # not turn a bare approval id into a general bypass: the
            # fingerprint check above binds this exception to one call only.
            blocked_by_policy = not decision.allowed and not (
                decision.approval_required and approval_granted
            )
            approval_required = decision.approval_required and not approval_granted
            if blocked_by_policy or approval_required:
                reason = decision.reason or (
                    f"Approval required for {tool_name}"
                    if approval_required
                    else f"Tool blocked by policy: {tool_name}"
                )
                return ToolResult(
                    call_id=call.id,
                    content=f"[BLOCKED] {reason}",
                    is_error=True,
                    error_kind=(
                        "policy_blocked" if blocked_by_policy else "approval_required"
                    ),
                    metadata={
                        "blocked": True,
                        "approval_required": approval_required,
                        "level": decision.level.value,
                    },
                )

        required_env = defn.execution_environment
        environment = self._environment_for(required_env)
        if environment is None:
            return ToolResult(
                call_id=call.id,
                content=(
                    f"Error: tool '{tool_name}' requires the '{required_env}' execution "
                    "environment, but no matching backend is bound"
                ),
                is_error=True,
                error_kind="environment_unavailable",
            )
        if (
            approval_granted
            and approval_scope is not None
            and approval_scope.grants_sandbox_execution
        ):
            scoped_environment = getattr(environment, "with_approval_scope", None)
            if callable(scoped_environment):
                environment = scoped_environment(approval_scope)
            elif required_env == "sandbox" and (
                approval_scope.grants_host_execution
                or approval_scope.grants_network_execution
            ):
                return ToolResult(
                    call_id=call.id,
                    content=(
                        "Error: the bound sandbox cannot apply the approved "
                        f"{approval_scope.kind} access scope"
                    ),
                    is_error=True,
                    error_kind="environment_unavailable",
                )
        if defn.concurrency == "serial":
            lock = self._serial_locks.setdefault(tool_name, asyncio.Lock())
            async with lock:
                return await self._execute_registered(
                    call,
                    tool_name,
                    defn,
                    func,
                    environment,
                )
        return await self._execute_registered(
            call,
            tool_name,
            defn,
            func,
            environment,
        )

    def list_tools(self) -> list[ToolDefinition]:
        if self._enabled is None:
            return [defn for defn, _ in self._tools.values()]
        return [defn for name, (defn, _) in self._tools.items() if name in self._enabled]

    def definitions(self) -> dict[str, ToolDefinition]:
        """All registered definitions (incl. disabled) keyed by name, for safety guards."""
        return {name: defn for name, (defn, _) in self._tools.items()}


class ScopedToolRegistry:
    """A non-mutating view that narrows one ``ToolRegistry`` for a skill node."""

    def __init__(
        self,
        registry: ToolRegistry,
        names: Iterable[str],
        *,
        tool_guard: ToolGuard | None = None,
        working_directory: Path | None = None,
    ) -> None:
        self._registry = registry
        self._tool_guard_override = tool_guard
        self._working_dir_override = (
            Path(working_directory).expanduser().resolve()
            if working_directory is not None
            else None
        )
        self._allowed = frozenset(
            _canonical_tool_name(name)
            for name in names
            if isinstance(name, str) and name
        )

    def _active_names(self) -> set[str]:
        # ``list_tool_names`` already applies the parent identity/profile
        # allowlist.  Intersecting here prevents a scoped view from widening
        # that outer boundary through ``get_schemas(enabled=...)``.
        #
        # ``set(...)`` is load-bearing: ``self._allowed`` is a frozenset, and
        # ``frozenset.intersection`` returns another frozenset, which
        # ``get_schemas`` then tried to ``intersection_update`` — an
        # AttributeError on the one path that narrows a scoped view by name
        # (the lazy-schema loader's per-tool lookup).
        return set(self._allowed.intersection(self._registry.list_tool_names()))

    @property
    def working_directory(self) -> Path | None:
        return (
            self._working_dir_override
            if self._working_dir_override is not None
            else self._registry.working_directory
        )

    @property
    def lazy_tool_schemas(self) -> bool:
        return self._registry.lazy_tool_schemas

    @property
    def eager_tool_names(self) -> frozenset[str]:
        return self._registry.eager_tool_names

    def get_schemas(
        self,
        enabled: list[str] | None = None,
        *,
        include_hidden: bool = False,
    ) -> list[dict]:
        active = self._active_names()
        if enabled is not None:
            active.intersection_update(
                _canonical_tool_name(name)
                for name in enabled
                if isinstance(name, str) and name
            )
        return self._registry.get_schemas(
            sorted(active),
            include_hidden=include_hidden,
        )

    def list_tools(self) -> list[ToolDefinition]:
        active = self._active_names()
        return [
            tool
            for tool in self._registry.list_tools()
            if tool.name in active
        ]

    def definitions(self) -> dict[str, ToolDefinition]:
        active = self._active_names()
        return {
            name: definition
            for name, definition in self._registry.definitions().items()
            if name in active
        }

    def get(self, name: str) -> ToolDefinition | None:
        canonical = _canonical_tool_name(name)
        if canonical not in self._active_names():
            return None
        return self._registry.get(canonical)

    def unavailable_tool_message(self, name: str) -> str:
        """Keep an out-of-scope call out of policy and approval handling."""
        canonical = _canonical_tool_name(name)
        if canonical not in self._registry.list_tool_names():
            return self._registry.unavailable_tool_message(name)
        return f"Tool disabled for this pipeline node: {canonical}"

    @contextmanager
    def _scoped_context(self) -> Iterator[None]:
        use_wd = (
            self._registry.use_working_directory(self._working_dir_override)
            if self._working_dir_override is not None
            and hasattr(self._registry, "use_working_directory")
            else None
        )
        use_guard = (
            self._registry.use_tool_guard(self._tool_guard_override)
            if self._tool_guard_override is not None
            and hasattr(self._registry, "use_tool_guard")
            else None
        )
        if use_wd is not None and use_guard is not None:
            with use_wd, use_guard:
                yield
        elif use_wd is not None:
            with use_wd:
                yield
        elif use_guard is not None:
            with use_guard:
                yield
        else:
            yield

    def normalize_call(self, call: ToolCall) -> ToolCall:
        with self._scoped_context():
            return self._registry.normalize_call(call)

    @contextmanager
    def authorize_execution(
        self,
        call: ToolCall,
        *,
        approval_id: str | None = None,
        approval_scope: ApprovalScope | None = None,
    ) -> Iterator[None]:
        with self._scoped_context():
            with self._registry.authorize_execution(
                call,
                approval_id=approval_id,
                approval_scope=approval_scope,
            ):
                yield

    async def execute(self, call: ToolCall) -> ToolResult:
        with self._scoped_context():
            call = self._registry.normalize_call(call)
            if _canonical_tool_name(call.name) not in self._active_names():
                return ToolResult(
                    call_id=call.id,
                    content=self.unavailable_tool_message(call.name),
                    is_error=True,
                    error_kind="tool_disabled",
                )
            return await self._registry.execute(call)


_EXIT_CODE_RE = re.compile(r"^\[exit_code=(-?\d+)\]")


def _looks_like_tool_error(content: str) -> bool:
    """Detect provider-level failures returned as text.

    Tool providers historically returned strings instead of ToolResult. Treat
    the common failure prefixes as errors so the ReAct loop can recover.
    """

    stripped = content.lstrip()
    if stripped.startswith((
        "Error:",
        "HTTP Error:",
        "URL Error:",
        "[BLOCKED]",
        "Memory rejected:",
    )):
        return True

    match = _EXIT_CODE_RE.match(stripped)
    return bool(match and int(match.group(1)) != 0)
