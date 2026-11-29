"""Append-only hash-chained audit logging and session whitelist for ToolGuard."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from common.hash_chain import ChainVerification, HashChainLog, verify_chain
from engine.safety.approval import (
    _SECRET_FLAG_RE,
    _is_secret_value,
    _is_sensitive_argument_name,
    _redact_secret_text,
)

if TYPE_CHECKING:
    from engine.safety.tool_guard import GuardResult

logger = logging.getLogger(__name__)


# ── Audit log (req #6: every tool call logged) ──────────────

# One chain object per audit file for the whole process.  ``AuditLog`` is built
# per ``ToolGuard`` — i.e. per engine request (``build_engine_runtime``) — while
# every instance appends to the same install-wide ``audit.jsonl``.  Each
# ``HashChainLog`` caches seq/prev_hash in memory behind a *per-instance* lock,
# so two concurrent runs each assigned the same seq from the same prev_hash and
# forked the chain: ``verify()`` then reported a sequence gap on a log nobody
# tampered with.  Sharing the object makes that lock serialize every writer in
# this process; ``HashChainLog`` separately detects another process's appends.
_AUDIT_CHAINS: dict[Path, HashChainLog] = {}
_AUDIT_CHAINS_GUARD = threading.Lock()


def _shared_audit_chain(path: Path, namespace: str) -> HashChainLog:
    try:
        key = path.resolve()
    except OSError:
        key = Path(os.path.abspath(str(path)))
    with _AUDIT_CHAINS_GUARD:
        chain = _AUDIT_CHAINS.get(key)
        if chain is None:
            chain = HashChainLog(path, namespace=namespace, keep_handle=True)
            _AUDIT_CHAINS[key] = chain
        return chain


def close_audit_chains() -> None:
    """Seal and close every shared audit chain (server shutdown).

    Sealing here rather than per run is deliberate: the log is install-wide and
    concurrent runs interleave in it, so there is no per-run "head" to anchor —
    an anchor written mid-run would be stale the moment another run appended and
    would itself become a false ``anchor mismatch``.  A clean shutdown *is* a
    real boundary, and :meth:`HashChainLog.unseal` clears the anchor when
    appending resumes.
    """
    with _AUDIT_CHAINS_GUARD:
        chains = list(_AUDIT_CHAINS.values())
        _AUDIT_CHAINS.clear()
    for chain in chains:
        try:
            if chain.path.is_file():
                chain.seal()
        except Exception:
            logger.warning("failed to seal audit chain: %s", chain.path, exc_info=True)
        finally:
            chain.close()


class AuditLog:
    """Append-only, tamper-evident JSONL audit sink.

    Every entry is hash-chained (``seq``/``prev_hash``/``hash``) so editing,
    reordering, or deleting a prior entry is detectable via :meth:`verify`.
    The chain head is anchored (``<log>.head``) on :meth:`close` and at server
    shutdown (:func:`close_audit_chains`), so a rollback to a
    shorter-but-consistent chain is also detected.  ``record`` runs synchronously
    from the guard on the event loop; chaining adds only SHA-256 hashing, not
    extra fsync, on top of the existing per-append flush.

    The chain itself is shared per log path across every instance in the process
    (see :data:`_AUDIT_CHAINS`) — one guard per request must not mean one
    independent view of a shared append-only file.
    """

    _CHAIN_NAMESPACE = "agent-smith-audit"

    def __init__(self, log_path: Optional[Path] = None):
        if log_path is None:
            try:
                from common.config import DATA_DIR
                log_path = DATA_DIR / "audit.jsonl"
            except Exception:
                log_path = Path.home() / ".agent-smith" / "audit.jsonl"
        self._path = log_path
        self._chain: HashChainLog | None = None

    def _ensure_chain(self) -> HashChainLog:
        """Return the shared chain for the current path."""
        if self._chain is None or self._chain.path != self._path:
            # The previous chain is process-shared and may still be in use by a
            # concurrent request, so it is never closed here.
            self._chain = _shared_audit_chain(self._path, self._CHAIN_NAMESPACE)
        return self._chain

    @property
    def _handle(self):
        """The persistent append handle, opened lazily (test-facing seam)."""
        chain = self._ensure_chain()
        chain.ensure_handle()
        return chain.file_handle

    def record(
        self, tool_name: str, arguments: dict, result: "GuardResult", **extra: object
    ) -> None:
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "tool": tool_name,
            "args_summary": _summarize_args(arguments),
            "allowed": result.allowed,
            "level": result.level.value,
            "risk": result.risk.value,
            "reason": result.reason or None,
            **_summarize_args(extra),
        }
        try:
            # No per-run sealing: the log is install-wide and concurrent runs
            # interleave in it, so a run boundary is not a chain head.  An anchor
            # written there is stale as soon as another run appends, and would
            # itself read as an ``anchor mismatch``.  Sealing happens on
            # :meth:`close` and at shutdown (``close_audit_chains``), which are
            # the only boundaries where the head is well defined.
            self._ensure_chain().append(entry)
        except Exception:
            logger.warning("failed to append tool safety audit", exc_info=True)

    def verify(self) -> ChainVerification:
        """Walk the chain and report the first integrity failure."""
        anchor = None
        anchor_path = self._path.with_name(self._path.name + ".head")
        if anchor_path.is_file():
            try:
                anchor = json.loads(anchor_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                anchor = None
        return verify_chain(
            self._path,
            namespace=self._CHAIN_NAMESPACE,
            anchor=anchor if isinstance(anchor, dict) else None,
        )

    def seal(self) -> None:
        """Anchor the chain head at the current path."""
        self._ensure_chain().seal()

    def flush(self) -> None:
        chain = self._ensure_chain()
        if chain.file_handle is not None:
            chain.file_handle.flush()

    def close(self) -> None:
        if self._chain is not None:
            try:
                if self._path.is_file():
                    self._chain.seal()
            finally:
                self._chain.close()
                self._chain = None


def _summarize_sequence(values: list | tuple, max_len: int) -> list[object]:
    """Summarize a sequence, redacting flag-value pairs and secret-shaped items.

    Mirrors ``approval._summarize_list`` so the audit trail stays as clean as
    the approval card: a positional ``["--token", "sk-..."]`` pair would
    otherwise round-trip the credential verbatim into the log.
    """
    redacted: list[object] = []
    redact_next = False
    for item in values:
        if redact_next:
            redacted.append("***")
            redact_next = False
            continue
        if isinstance(item, str):
            match = _SECRET_FLAG_RE.match(item)
            if match:
                if "=" in item:
                    redacted.append(item.split("=", 1)[0] + "=***")
                else:
                    redacted.append(item)
                    redact_next = True
                continue
            if _is_secret_value(item):
                redacted.append("***")
                continue
        redacted.append(_summarize_value(item, max_len))
    return redacted


def _summarize_value(value: object, max_len: int) -> object:
    if isinstance(value, dict):
        return _summarize_args(value, max_len=max_len)
    if isinstance(value, (list, tuple)):
        return _summarize_sequence(value, max_len)
    if isinstance(value, str):
        # Mirror approval._summarize_value: a credential embedded in an
        # otherwise-innocuous string (a shell command carrying a bearer token,
        # a URL with userinfo) must be redacted before it lands in the
        # persistent audit trail.  Whole-string credentials are hidden
        # entirely by _redact_secret_text.
        safe = _redact_secret_text(value)
        if len(safe) > max_len:
            return safe[:max_len] + f"...({len(value)} chars)"
        return safe
    return value


def _summarize_args(args: dict, max_len: int = 200) -> dict:
    """Recursively redact credential-bearing argument fields for audit storage."""
    redacted = {}
    for k, v in args.items():
        if _is_sensitive_argument_name(k):
            redacted[k] = "***"
        else:
            redacted[k] = _summarize_value(v, max_len)
    return redacted


# ── Session whitelist (req #5: session-scoped overrides) ────

class SessionWhitelist:
    def __init__(self) -> None:
        self._allowed_tools: set[str] = set()
        self._allowed_paths: set[str] = set()
        self._allowed_files: set[str] = set()

    def allow_tool(self, tool_name: str) -> None:
        self._allowed_tools.add(tool_name)

    def allow_path(self, path: str) -> None:
        self._allowed_paths.add(str(Path(path).resolve()))

    def allow_file(self, path: str) -> None:
        self._allowed_files.add(str(Path(path).resolve()))

    def is_tool_allowed(self, tool_name: str) -> bool:
        return tool_name in self._allowed_tools

    def is_path_allowed(self, path: str) -> bool:
        try:
            resolved = Path(path).resolve()
        except (ValueError, OSError):
            return False
        if str(resolved) in self._allowed_files:
            return True
        for p in self._allowed_paths:
            base = Path(p)
            try:
                if resolved == base or resolved.is_relative_to(base):
                    return True
            except ValueError:
                continue
        return False

    def clear(self) -> None:
        self._allowed_tools.clear()
        self._allowed_paths.clear()
        self._allowed_files.clear()
