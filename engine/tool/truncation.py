"""Tool output truncation — save full output to file, return preview."""

from __future__ import annotations

import os
import re
import time
import uuid
from pathlib import Path

MAX_LINES = 2000
MAX_BYTES = 50 * 1024  # 50KB
_HEAD_RATIO = 0.60
_TAIL_RATIO = 0.35

_OUTPUT_DIR: Path | None = None


def _get_output_dir() -> Path:
    global _OUTPUT_DIR
    if _OUTPUT_DIR is None:
        try:
            from common.config import DATA_DIR
            _OUTPUT_DIR = DATA_DIR / "tool-output"
        except Exception:
            _OUTPUT_DIR = Path.home() / ".agent-smith" / "tool-output"
    _OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    return _OUTPUT_DIR


def truncate_output(text: str, tool_name: str = "") -> str:
    """If text exceeds MAX_LINES or MAX_BYTES, truncate and save full content to file.

    Returns a head+tail preview with a hint pointing to the full output file so
    both opening context and trailing stack traces / test summaries remain visible.
    If text is within limits, returns it unchanged.
    """
    lines = text.split("\n")
    total_bytes = len(text.encode("utf-8"))

    if len(lines) <= MAX_LINES and total_bytes <= MAX_BYTES:
        return text

    head_line_budget = max(1, int(MAX_LINES * _HEAD_RATIO))
    tail_line_budget = max(1, int(MAX_LINES * _TAIL_RATIO))
    head_byte_budget = max(1, int(MAX_BYTES * _HEAD_RATIO))
    tail_byte_budget = max(1, int(MAX_BYTES * _TAIL_RATIO))

    head_out: list[str] = []
    head_bytes = 0
    hit_bytes = False
    for i, line in enumerate(lines):
        if len(head_out) >= head_line_budget:
            break
        line_bytes = len(line.encode("utf-8")) + (1 if i > 0 else 0)
        if head_bytes + line_bytes > head_byte_budget:
            hit_bytes = True
            break
        head_out.append(line)
        head_bytes += line_bytes

    tail_out: list[str] = []
    tail_bytes = 0
    remaining_lines = lines[len(head_out):]
    for line in reversed(remaining_lines):
        if len(tail_out) >= tail_line_budget:
            break
        line_bytes = len(line.encode("utf-8")) + (1 if tail_out else 0)
        if tail_bytes + line_bytes > tail_byte_budget:
            hit_bytes = True
            break
        tail_out.append(line)
        tail_bytes += line_bytes
    tail_out.reverse()

    kept_lines = len(head_out) + len(tail_out)
    kept_bytes = head_bytes + tail_bytes
    removed = max(0, total_bytes - kept_bytes) if hit_bytes else max(0, len(lines) - kept_lines)
    unit = "bytes" if hit_bytes else "lines"

    output_dir = _get_output_dir()
    # Sanitize the tool name so an unvalidated provider/registry name cannot
    # smuggle separators or ``..`` and escape the output directory.
    safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", tool_name)
    filename = f"tool_{safe_name}_{int(time.time())}_{os.getpid()}_{uuid.uuid4().hex[:12]}.txt"
    filepath = output_dir / filename

    try:
        # The full output file is a persistent disk sink the model may later
        # read back via read_file, so it must carry the same embedded-secret
        # redaction as the audit trail — a grep/read of a credential file
        # must not round-trip the token onto disk verbatim.
        from engine.safety.approval import _redact_secret_text

        filepath.write_text(_redact_secret_text(text), encoding="utf-8")
        filepath.chmod(0o600)
        hint = f"Full output saved to: {filepath}\nUse read_file with offset/limit to view specific sections."
    except Exception:
        hint = "(Failed to save full output to file)"

    head_preview = "\n".join(head_out)
    tail_preview = "\n".join(tail_out)
    if tail_preview:
        return (
            f"{head_preview}\n\n...{removed} {unit} truncated...\n\n"
            f"{tail_preview}\n\n{hint}"
        )
    return f"{head_preview}\n\n...{removed} {unit} truncated...\n\n{hint}"
