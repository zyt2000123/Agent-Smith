"""Edit file tool — precise string replacement without full rewrite."""
# 只接受可验证的精确替换，避免整文件重写造成无关内容丢失。

import asyncio
import difflib
import logging
import os
import stat
import tempfile
from collections.abc import Callable

log = logging.getLogger(__name__)

TOOL_META = {
    "name": "edit_file",
    "description": (
        "Replace a specific string in a file. The old_string must appear exactly once "
        "in the file (unless replace_all is true). Use read_file first to see the exact content. "
        "For new files or full rewrites, use write_file instead."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Path to the file to edit"},
            "old_string": {"type": "string", "description": "Exact text to find and replace"},
            "new_string": {"type": "string", "description": "Replacement text"},
            "replace_all": {
                "type": "boolean",
                "description": "Replace all occurrences instead of requiring uniqueness",
                "default": False,
            },
        },
        "required": ["path", "old_string", "new_string"],
    },
    "path_args": ["path"],
    "is_write_tool": True,
    "permission_level": "write",
    "approval_policy": "policy",
    "side_effect": "write",
    "concurrency": "serial",
    "execution_environment": "host",
}


MAX_EDIT_BYTES = 8 * 1024 * 1024  # 8MB file / result cap
_MAX_HINT_LINES = 5000
_MAX_HINT_LINE_CHARS = 160
_MAX_HINT_COMPARE_CHARS = 400


def _closest_match_hint(content: str, old_string: str) -> str:
    """Return a concise closest-line hint when old_string is not found."""
    needle = ""
    for raw_line in old_string.splitlines():
        stripped = raw_line.strip()
        if stripped:
            needle = stripped
            break
    if not needle:
        return ""
    needle = needle[:_MAX_HINT_COMPARE_CHARS]
    scored: list[tuple[float, int, str]] = []
    for idx, line in enumerate(content.splitlines()[:_MAX_HINT_LINES], start=1):
        stripped = line.strip()
        if not stripped:
            continue
        matcher = difflib.SequenceMatcher(None, needle, stripped[:_MAX_HINT_COMPARE_CHARS])
        if matcher.real_quick_ratio() < 0.45 or matcher.quick_ratio() < 0.45:
            continue
        ratio = matcher.ratio()
        if ratio >= 0.45:
            snippet = line.rstrip("\r\n")
            if len(snippet) > _MAX_HINT_LINE_CHARS:
                snippet = snippet[:_MAX_HINT_LINE_CHARS] + "…"
            scored.append((ratio, idx, snippet))
    if not scored:
        return ""
    scored.sort(key=lambda item: (-item[0], item[1]))
    top = scored[:2]
    lines = "\n".join(f"  L{lineno}: {snippet}" for _, lineno, snippet in top)
    return f"\nClosest matching line(s):\n{lines}"


def _write_in_place(target: str, text: str) -> None:
    with open(target, "w", encoding="utf-8", newline="") as f:
        f.write(text)


def _atomic_write_utf8(target: str, text: str) -> None:
    """Write UTF-8 text preserving exact line endings and file permissions.

    Uses temp-file + ``os.replace`` so a crash never leaves a half-written
    file.  Falls back to an in-place write when atomic replacement would
    change semantics: a hard-linked file (replace would split the link so the
    other names keep the old bytes) or a directory that refuses a temp file
    while the file itself is writable.
    """
    write_target = os.path.realpath(target)
    parent = os.path.dirname(write_target) or "."
    try:
        st = os.stat(write_target)
        mode = stat.S_IMODE(st.st_mode)
        if st.st_nlink > 1:
            _write_in_place(write_target, text)
            return
    except OSError:
        mode = None
    tmp_path: str | None = None
    try:
        try:
            tmp = tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="",
                dir=parent,
                prefix=".edit_file_",
                delete=False,
            )
        except OSError:
            _write_in_place(write_target, text)
            return
        with tmp:
            tmp_path = tmp.name
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
        if mode is not None:
            try:
                os.chmod(tmp_path, mode)
            except OSError:
                pass
        os.replace(tmp_path, write_target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _execute_sync(
    *, path: str, old_string: str, new_string: str, replace_all: bool = False,
    _snapshot_tracker: Callable[[str], object] | None = None,
) -> str:
    if not isinstance(old_string, str) or not isinstance(new_string, str):
        return "Error: old_string and new_string must be strings"
    if not old_string:
        # str.replace("", x) splices x between every character; replace_all on an
        # empty needle silently mangles the whole file.
        return "Error: old_string must not be empty"
    if old_string == new_string:
        return "Error: new_string must differ from old_string"

    # The directory boundary lives in engine/safety/tool_guard.py, which runs
    # before this provider and is the only layer that knows about approvals — a
    # user may approve an edit outside the workspace, and a provider-level block
    # would silently defeat that.  A second check here also read its root from
    # the same model-supplied argument dict it was meant to constrain, so it
    # could never have been authoritative.
    resolved = os.path.realpath(path) if os.path.isabs(path) else os.path.abspath(path)

    if not os.path.isfile(resolved):
        return f"Error: file not found: {resolved}"

    try:
        if os.path.getsize(resolved) > MAX_EDIT_BYTES:
            return (
                f"Error: file exceeds the {MAX_EDIT_BYTES // (1024 * 1024)} MB "
                "edit limit"
            )
    except OSError:
        return f"Error: cannot inspect file: {resolved}"

    try:
        # Strict decoding, never errors="replace": a lossy read followed by a
        # plain write silently corrupts the bytes that failed to decode.
        # newline="" preserves original CRLF vs LF line endings verbatim.
        with open(resolved, "r", encoding="utf-8", newline="") as f:
            content = f.read()
    except UnicodeDecodeError:
        return (
            f"Error: {resolved} is not valid UTF-8 text; edit_file only supports "
            "UTF-8 text files"
        )
    except PermissionError:
        return f"Error: permission denied: {resolved}"

    effective_old = old_string
    effective_new = new_string
    count = content.count(effective_old)
    if (
        count == 0
        and "\r\n" in content
        and "\n" in old_string
        and "\r\n" not in old_string
    ):
        # read_file normalizes line separators to LF when displaying lines;
        # transparently map LF-only old/new strings to CRLF when editing a
        # CRLF file so line endings remain intact instead of failing.
        crlf_old = old_string.replace("\n", "\r\n")
        crlf_count = content.count(crlf_old)
        if crlf_count > 0:
            effective_old = crlf_old
            effective_new = new_string.replace("\r\n", "\n").replace("\n", "\r\n")
            count = crlf_count

    if count == 0:
        hint = _closest_match_hint(content, old_string)
        return (
            f"Error: old_string not found in {resolved}. "
            "Make sure you copied the exact text including whitespace and indentation."
            f"{hint}"
        )

    if count > 1 and not replace_all:
        return (
            f"Error: old_string appears {count} times in {resolved}. "
            "Provide more surrounding context to make it unique, or set replace_all=true."
        )

    # A failed pre-edit snapshot means undo is gone.  The edit still proceeds —
    # the caller asked for it and the engine owns undo policy — but swallowing
    # the failure reported plain success while the original content became
    # unrecoverable, with no trace in the result or in any log.
    snapshot_warning = ""
    if _snapshot_tracker is not None:
        try:
            if _snapshot_tracker(resolved) is False:
                snapshot_warning = " [warning] no undo snapshot was recorded"
        except Exception as e:
            log.warning("snapshot failed for %s: %s", resolved, e, exc_info=True)
            snapshot_warning = (
                f" [warning] no undo snapshot was recorded ({type(e).__name__})"
            )

    updated = (
        content.replace(effective_old, effective_new)
        if replace_all
        else content.replace(effective_old, effective_new, 1)
    )
    if len(updated.encode("utf-8")) > MAX_EDIT_BYTES:
        return (
            f"Error: edited content exceeds the {MAX_EDIT_BYTES // (1024 * 1024)} MB "
            "edit limit"
        )

    try:
        _atomic_write_utf8(resolved, updated)
    except PermissionError:
        return f"Error: permission denied writing: {resolved}"

    replacements = count if replace_all else 1
    return (
        f"OK: edited {resolved} "
        f"({replacements} replacement{'s' if replacements > 1 else ''}){snapshot_warning}"
    )


async def execute(
    *, path: str, old_string: str, new_string: str, replace_all: bool = False,
    _snapshot_tracker: Callable[[str], object] | None = None,
) -> str:
    return await asyncio.to_thread(
        _execute_sync,
        path=path,
        old_string=old_string,
        new_string=new_string,
        replace_all=replace_all,
        _snapshot_tracker=_snapshot_tracker,
    )
