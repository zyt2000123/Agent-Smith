"""Tool-side file snapshots for backup, per-run checkpoints, and rewind."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .interface import ToolCall, ToolDefinition

# ponytail: track() runs on every write_file/edit_file, so without a cap the
# per-file version list (and backup files on disk) grow unbounded per session.
_MAX_VERSIONS_PER_FILE = 20
_MAX_CHECKPOINTS_PER_SESSION = 30
_MAX_ACTIVE_SNAPSHOTS = 64
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_SNAPSHOT_CONTEXT: ContextVar[tuple[str, str] | None] = ContextVar(
    "agent_smith_snapshot_context",
    default=None,
)


def _safe_session_id(session_id: str) -> str:
    if not _SESSION_ID_RE.fullmatch(session_id):
        raise ValueError("session_id must contain only letters, digits, underscores, or hyphens")
    return session_id


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class FileCheckpointEntry:
    """State of one file immediately before a run first modified it."""

    path: str
    backup_name: str  # "" marks a file that did not exist prior to the run
    existed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "backup_name": self.backup_name,
            "existed": self.existed,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FileCheckpointEntry":
        return cls(
            path=str(data["path"]),
            backup_name=str(data.get("backup_name", "")),
            existed=bool(data.get("existed", False)),
        )


@dataclass
class RunCheckpoint:
    """All pre-modification file snapshots captured during one run."""

    run_id: str
    created_at: str
    files: dict[str, FileCheckpointEntry]

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "created_at": self.created_at,
            "files": [entry.to_dict() for entry in self.files.values()],
        }

    def to_summary(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "created_at": self.created_at,
            "file_count": len(self.files),
            "files": [
                {"path": entry.path, "existed": entry.existed}
                for entry in self.files.values()
            ],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RunCheckpoint":
        entries: dict[str, FileCheckpointEntry] = {}
        for item in data.get("files", ()):
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                entry = FileCheckpointEntry.from_dict(item)
                entries[entry.path] = entry
        return cls(
            run_id=str(data["run_id"]),
            created_at=str(data.get("created_at") or _now_iso()),
            files=entries,
        )


class FileSnapshot:
    """Track and backup files before they are modified by Agent tools.

    Usage:
        snap = FileSnapshot(session_id)
        snap.track(path)                     # call BEFORE write_file/edit_file
        snap.rewind(path)                    # restore one file to pre-modification state
        snap.track(path, run_id=run_id)      # group into a per-run checkpoint
        snap.rewind_run(run_id)              # restore/delete all files touched by a run
    """

    def __init__(self, session_id: str = "default"):
        session_id = _safe_session_id(session_id)
        self.session_id = session_id
        try:
            from common.config import DATA_DIR
            self._backup_dir = DATA_DIR / "snapshots" / session_id
        except Exception:
            self._backup_dir = Path.home() / ".agent-smith" / "snapshots" / session_id
        self._backup_dir.mkdir(parents=True, exist_ok=True)
        # Sibling manifest file (kept outside ``_backup_dir`` so backup-dir
        # file counts remain strictly equal to backup artifacts).
        self._manifest_path = self._backup_dir.parent / f"{session_id}.manifest.json"
        self._tracked: dict[str, list[str]] = {}
        # Monotonic per-file version counter. Never derived from
        # len(versions): pruning shrinks the list, and reusing a version
        # number would overwrite a backup file that is still referenced.
        self._version_seq: dict[str, int] = {}
        self._checkpoints: list[RunCheckpoint] = []
        self._load_manifest()

    def _load_manifest(self) -> None:
        if not self._manifest_path.is_file():
            return
        try:
            payload = json.loads(self._manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(payload, dict):
            return
        raw_checkpoints = payload.get("checkpoints")
        if isinstance(raw_checkpoints, list):
            for item in raw_checkpoints:
                if isinstance(item, dict) and isinstance(item.get("run_id"), str):
                    self._checkpoints.append(RunCheckpoint.from_dict(item))
        version_seq = payload.get("version_seq")
        if isinstance(version_seq, dict):
            for key, value in version_seq.items():
                if isinstance(key, str) and isinstance(value, int) and value >= 0:
                    self._version_seq[key] = value

    def _save_manifest(self) -> None:
        payload = {
            "session_id": self.session_id,
            "version_seq": self._version_seq,
            "checkpoints": [cp.to_dict() for cp in self._checkpoints],
        }
        tmp_path = self._manifest_path.with_suffix(".manifest.tmp")
        try:
            tmp_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp_path, self._manifest_path)
        except OSError:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _backup_name(self, filepath: str, version: int) -> str:
        h = hashlib.sha256(filepath.encode()).hexdigest()[:16]
        return f"{h}_v{version}"

    def _gc_unreferenced_backups(self, candidates: set[str]) -> None:
        if not candidates:
            return
        pinned = self._referenced_backups()
        removable = {name for name in candidates if name and name not in pinned}
        if not removable:
            return
        for resolved, versions in list(self._tracked.items()):
            filtered = [name for name in versions if name not in removable]
            if filtered:
                self._tracked[resolved] = filtered
            else:
                self._tracked.pop(resolved, None)
        for name in removable:
            try:
                (self._backup_dir / name).unlink(missing_ok=True)
            except OSError:
                pass

    def _record_run_entry(self, run_id: str, resolved: str, backup_name: str, existed: bool) -> None:
        cp = next((item for item in self._checkpoints if item.run_id == run_id), None)
        evicted_backups: set[str] = set()
        if cp is None:
            cp = RunCheckpoint(run_id=run_id, created_at=_now_iso(), files={})
            self._checkpoints.append(cp)
            while len(self._checkpoints) > _MAX_CHECKPOINTS_PER_SESSION:
                evicted = self._checkpoints.pop(0)
                for entry in evicted.files.values():
                    if entry.backup_name:
                        evicted_backups.add(entry.backup_name)
        # Keep the FIRST pre-modification snapshot within a run so rewinding
        # restores the state before the run started even across multiple edits.
        if resolved not in cp.files:
            cp.files[resolved] = FileCheckpointEntry(
                path=resolved,
                backup_name=backup_name,
                existed=existed,
            )
            self._save_manifest()
        if evicted_backups:
            self._gc_unreferenced_backups(evicted_backups)

    def track(self, filepath: str, *, run_id: str | None = None) -> bool:
        """Backup a file before it gets modified. Returns True if backup was created."""
        resolved = os.path.realpath(filepath)
        if not os.path.isfile(resolved):
            self._tracked.setdefault(resolved, []).append("")
            self._prune(resolved)
            if run_id:
                self._record_run_entry(run_id, resolved, "", existed=False)
            return True

        version = self._version_seq.get(resolved, 0) + 1
        backup_name = self._backup_name(resolved, version)
        backup_path = self._backup_dir / backup_name

        try:
            shutil.copy2(resolved, backup_path)
        except Exception:
            return False
        self._version_seq[resolved] = version
        self._tracked.setdefault(resolved, []).append(backup_name)
        self._prune(resolved)
        if run_id:
            self._record_run_entry(run_id, resolved, backup_name, existed=True)
        return True

    def _referenced_backups(self) -> set[str]:
        return {
            entry.backup_name
            for cp in self._checkpoints
            for entry in cp.files.values()
            if entry.backup_name
        }

    def _prune(self, resolved: str) -> None:
        # ponytail: keep only the newest _MAX_VERSIONS_PER_FILE backups per
        # file; delete the pruned backup files from disk as well (unless still
        # pinned by an active run checkpoint).
        versions = self._tracked.get(resolved)
        if not versions:
            return
        pinned = self._referenced_backups()
        while len(versions) > _MAX_VERSIONS_PER_FILE:
            oldest = versions.pop(0)
            if not oldest or oldest in pinned:
                continue  # "" marks "file did not exist" — nothing on disk
            try:
                (self._backup_dir / oldest).unlink(missing_ok=True)
            except OSError:
                pass

    def rewind(self, filepath: str) -> bool:
        """Restore a file to its state before the last modification."""
        resolved = os.path.realpath(filepath)
        versions = self._tracked.get(resolved, [])
        if not versions:
            return False

        backup_name = versions[-1]
        if not backup_name:
            if os.path.exists(resolved):
                os.remove(resolved)
            return True

        backup_path = self._backup_dir / backup_name
        if not backup_path.is_file():
            return False

        try:
            os.makedirs(os.path.dirname(resolved), exist_ok=True)
            shutil.copy2(str(backup_path), resolved)
            return True
        except Exception:
            return False

    def list_checkpoints(self) -> list[dict[str, Any]]:
        """Return run checkpoints newest-first."""
        return [cp.to_summary() for cp in reversed(self._checkpoints)]

    def rewind_run(self, run_id: str | None = None) -> dict[str, Any]:
        """Restore or delete all files touched by ``run_id`` (or the latest run)."""
        if not self._checkpoints:
            return {
                "rewound": False,
                "run_id": run_id,
                "restored_files": [],
                "deleted_files": [],
                "failed_files": [],
                "reason": "no_checkpoints",
            }
        target_index: int | None = None
        if run_id is None:
            target_index = len(self._checkpoints) - 1
        else:
            for idx, cp in enumerate(self._checkpoints):
                if cp.run_id == run_id:
                    target_index = idx
                    break
        if target_index is None:
            return {
                "rewound": False,
                "run_id": run_id,
                "restored_files": [],
                "deleted_files": [],
                "failed_files": [],
                "reason": "checkpoint_not_found",
            }

        cp = self._checkpoints[target_index]
        restored: list[str] = []
        deleted: list[str] = []
        failed: list[str] = []

        for entry in cp.files.values():
            if not entry.existed or not entry.backup_name:
                try:
                    if os.path.exists(entry.path):
                        os.remove(entry.path)
                    deleted.append(entry.path)
                except OSError:
                    failed.append(entry.path)
                continue

            backup_path = self._backup_dir / entry.backup_name
            if not backup_path.is_file():
                failed.append(entry.path)
                continue
            try:
                os.makedirs(os.path.dirname(entry.path), exist_ok=True)
                shutil.copy2(str(backup_path), entry.path)
                restored.append(entry.path)
            except OSError:
                failed.append(entry.path)

        if not failed:
            rewound_cp = self._checkpoints.pop(target_index)
            self._save_manifest()
            self._gc_unreferenced_backups(
                {entry.backup_name for entry in rewound_cp.files.values() if entry.backup_name}
            )

        return {
            "rewound": not failed and bool(restored or deleted),
            "run_id": cp.run_id,
            "restored_files": restored,
            "deleted_files": deleted,
            "failed_files": failed,
        }


_active_snapshots: OrderedDict[str, FileSnapshot] = OrderedDict()


def get_snapshot(session_id: str = "default") -> FileSnapshot:
    session_id = _safe_session_id(session_id)
    existing = _active_snapshots.get(session_id)
    if existing is not None:
        if isinstance(_active_snapshots, OrderedDict):
            _active_snapshots.move_to_end(session_id)
        return existing
    snap = FileSnapshot(session_id)
    _active_snapshots[session_id] = snap
    while len(_active_snapshots) > _MAX_ACTIVE_SNAPSHOTS:
        if isinstance(_active_snapshots, OrderedDict):
            _active_snapshots.popitem(last=False)
        else:
            del _active_snapshots[next(iter(_active_snapshots))]
    return snap


def current_snapshot_context() -> tuple[str, str] | None:
    """Return active ``(session_id, run_id)`` snapshot binding, if any."""
    return _SNAPSHOT_CONTEXT.get()


@contextmanager
def use_snapshot_context(
    session_id: str | None,
    run_id: str | None,
) -> Iterator[None]:
    """Bind a session + run id for automatic pre-write file checkpointing."""
    if not session_id or not run_id:
        yield
        return
    token = _SNAPSHOT_CONTEXT.set((session_id, run_id))
    try:
        yield
    finally:
        _SNAPSHOT_CONTEXT.reset(token)


def record_pre_write_snapshot(call: "ToolCall", defn: "ToolDefinition") -> None:
    """Best-effort pre-write backup for file-mutating tools during a bound run."""
    ctx = _SNAPSHOT_CONTEXT.get()
    if ctx is None or not defn.is_write_tool or not defn.path_args:
        return
    session_id, run_id = ctx
    try:
        snap = get_snapshot(session_id)
    except ValueError:
        return
    for arg in defn.path_args:
        raw_path = call.arguments.get(arg)
        if isinstance(raw_path, str) and raw_path.strip():
            snap.track(raw_path, run_id=run_id)

