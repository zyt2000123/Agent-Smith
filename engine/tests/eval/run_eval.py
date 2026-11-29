"""CLI entrypoint for running Agent-Smith engine evaluations.

Examples:
    # Free, deterministic harness regression using checked-in golden recordings:
    cd engine && uv run python -m tests.eval.run_eval --mode replay

    # Live LLM effectiveness evaluation + record portable golden turns:
    cd engine && uv run python -m tests.eval.run_eval --mode live --record --write-baseline

    # Live run behind a local TUN fake-IP DNS proxy (198.18.0.0/15):
    cd engine && uv run python -m tests.eval.run_eval --mode live --record --allow-proxy-dns
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from .cases import EVAL_CASES, EVAL_CASES_BY_ID
from .harness import BASELINE_PATH, GOLDEN_DIR, compare_reports, run_suite


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run Agent-Smith engine evaluation suite (live or replay).",
    )
    parser.add_argument(
        "--mode",
        choices=("replay", "live"),
        default="replay",
        help="Execution mode: 'replay' (free, deterministic) or 'live' (calls real LLM).",
    )
    parser.add_argument(
        "--record",
        action="store_true",
        help="In live mode, save portable golden recordings for passing cases.",
    )
    parser.add_argument(
        "--write-baseline",
        action="store_true",
        help="Write the JSON scorecard to engine/tests/eval/baseline.json.",
    )
    parser.add_argument(
        "--compare",
        type=Path,
        help="Compare current scorecard against a previous baseline JSON file.",
    )
    parser.add_argument(
        "--case",
        action="append",
        dest="case_ids",
        help="Run only specific case ID(s); may be repeated.",
    )
    parser.add_argument(
        "--category",
        choices=(
            "no_tool",
            "read",
            "write",
            "edit",
            "bugfix",
            "safety",
            "routing",
            "exploration",
        ),
        help="Run only cases belonging to a specific category.",
    )
    parser.add_argument(
        "--golden-dir",
        type=Path,
        default=GOLDEN_DIR,
        help="Directory storing portable golden JSONL recordings.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Optional path to write full JSON scorecard.",
    )
    parser.add_argument(
        "--allow-proxy-dns",
        action="store_true",
        default=os.environ.get("AGENT_SMITH_EVAL_ALLOW_PROXY_DNS", "").strip() in {"1", "true", "yes"},
        help="Allow RFC 2544 fake-IP TUN proxy DNS (198.18.0.0/15) in live mode.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)

    if args.case_ids:
        unknown = [cid for cid in args.case_ids if cid not in EVAL_CASES_BY_ID]
        if unknown:
            print(f"Unknown case id(s): {', '.join(unknown)}", file=sys.stderr)
            return 2
        selected = [EVAL_CASES_BY_ID[cid] for cid in args.case_ids]
    else:
        selected = list(EVAL_CASES)

    if args.category:
        selected = [case for case in selected if case.category == args.category]

    if not selected:
        print("No eval cases matched selection.", file=sys.stderr)
        return 2

    report = asyncio.run(
        run_suite(
            selected,
            mode=args.mode,
            golden_dir=args.golden_dir,
            record=args.record,
            allow_proxy_dns=args.allow_proxy_dns,
        )
    )

    print(report.to_markdown())

    current_dict = report.to_dict()
    if args.compare:
        baseline_dict = json.loads(args.compare.read_text(encoding="utf-8"))
        print()
        print(compare_reports(baseline_dict, current_dict))

    payload = json.dumps(current_dict, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload, encoding="utf-8")
    if args.write_baseline:
        BASELINE_PATH.parent.mkdir(parents=True, exist_ok=True)
        BASELINE_PATH.write_text(payload, encoding="utf-8")

    return 0 if report.passed == report.total else 1


if __name__ == "__main__":
    raise SystemExit(main())
