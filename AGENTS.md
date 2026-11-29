# AGENTS.md

This file is the working brief for Codex or any coding agent operating in this repository.

**Trust code over docs.** Authoritative design docs live under `docs/` (see
`docs/README.md`), but when this file or `docs/` and the code disagree, the code
wins — and fix the docs. Count things by the consumer's criterion, never by
directory listing: `engine/tool/registry.py` accepts a tool only if it defines
`TOOL_META` + `execute`; a skill counts only if its directory holds a top-level
`SKILL.md`.

## 1. What This Project Is

Agent-Smith is a local-first personal assistant Agent workbench that runs in the terminal.

- Smith is the single, always-on Agent
- Smith uses the skill system to switch workflows per task type
- No multi-agent routing — one Agent, one conversation, accumulating memory over time
- Smith can delegate scoped work to **ephemeral sub-agents** (§6b) that run in
  isolation and return only a summary. They are a context-budget tool, not a
  second resident agent: they hold no memory, no session, and no profile record.
  (`sub_agent` is implemented and wired, but disabled by default in
  `agents/smith/config.yaml` — opt-in via `~/.agent-smith/agent/config.yaml`.)

One-line:

> Agent-Smith is a local-first Agent workbench. Smith is your single resident
> assistant — it keeps context, accumulates memory, and switches workflows via skills.

## 2. Current Priority

The current priority is the terminal workbench experience:

1. Ink shell (`shell/`) is the sole entry point and provides the rich terminal UI
2. Skill-based workflow switching works for different task types
3. Memory accumulation across sessions

## 3. Agent Architecture

```
User ──▶ Ink shell ──HTTP + SSE──▶ server ──▶ engine
                                                │
        identity_catalog (agents/identities/smith.yaml · coding.yaml)
        keyword/example match (lexical only, no LLM) ──▶ RouteDecision
                                                │
                        ┌───────────────────────┴──────────────────┐
                        ▼                                          ▼
                 route: no pipeline                          route: pipeline
                 direct ReAct loop                  (agents/pipelines/*.yaml)
                                                                   │
   requirements-research:  grilling → research → ecc-plan
       gates: grilling_complete / research_brief / plan_confirmed
   tdd-development:  diagnosing-bugs* → tdd-workflow → verification-loop
       gates: red_loop / tdd_evidence / tdd_verification
       * runs only when `coding_bugfix_needs_diagnosis` holds
   code-review:  code-review → verification-loop
       gates: review_report / review_verification
                                                                   │
        gate fails ──▶ node retries with gate feedback (CTX_RETRY_HINT)
```

Declared routes: `agents/identities/coding.yaml` holds the three chain routes —
`requirements-research` (priority 30), `tdd-development` (20), `code-review`
(10); `agents/identities/smith.yaml` holds only `git` (no pipeline). Ordinary
coding, bugfix, and refactor requests are deliberately **not** hijacked by
keywords — they stay in generic ReAct. A pipeline node falls back to generic
ReAct when no matching `SKILL.md` is installed; the gate still runs, so the
intermediate contract stays observable.

Prompt assembly (`engine/context/assembler.py`) stacks 16 trust-tagged layers:
Agent Role / Style / Workflow, Tool Usage Policy, Available Tools, Available
Skills, Learned User Context, Global Instructions, Project Instructions,
Identity Guidance, Evaluation Safety Guidance (conditional), Output Style,
Memory Governance, Durable Memory, Runtime Context, Engine Runtime Control.
Dynamic context fitting (`engine/context/fitting.py`) records write/external
actions that slide out of the window in an in-memory `DroppedActionLedger`
(`engine/context/action_ledger.py`), while `TaskBudget`
(`engine/execution/task_budget.py`) enforces unified per-turn token, wall-clock,
and USD cost ceilings across main and delegated calls.

Within a ReAct turn, statically pure read-only tool calls batch concurrently up
to 8 (`engine/execution/react/tool_batch.py`) while write/serial/network/private
calls act as strict barriers. Active runs accept mid-turn user steering via
`STEERING_BROKER` (`engine/execution/steering.py`, `/steer`), and users can open
an ephemeral read-only `/side` chat (`Ctrl+\`, `/promote`) anchored to a
redacted parent snapshot without mutating the main session.

Memory is two rendered views and nothing else: `context.md` (user collaboration)
and `memory/durable.md` (project). Both are budget-capped by
`engine/memory/MEMORY_POLICY.md` and injected **whole** — there is no query-time
retrieval, no FTS index, no embeddings, and no episodes. Evidence accumulates in
`memory/recent.jsonl`; `compile_durable()` / `compile_context()` emit changesets
(`_changeset.py`) checked by three deterministic guards (`_guards.py`) and an
LLM reviewer (`_review.py`), commit accepted writes to a whitelist-only git
snapshot repo (`_snapshot.py`), and advance per-view cursors (`.compile_offset`
/ `.compile_offset_context`). Dream (`dream.py`) sanitizes rendered views,
reclaims consumed evidence older than 7 days up to the trailing cursor, and
compacts snapshots.

## 4. Product Language

Use: "Smith", "Agent", "skill", "session", "memory", "tool", "template",
"sub-agent" (an ephemeral, memoryless delegate — never a second resident Agent)

Avoid: "employee", "digital employee", "hire"

## 5. Architecture Boundaries

Four layers, one-way dependencies (verified by import graph, not by convention):

```
server/ → engine/ → common/
          ↑
        agents/   (loaded at runtime, never imported)
```

Plus `shell/` as the terminal frontend (Ink/React, calls server over HTTP).

| Layer | Directory | Source lines (non-test) | Responsibility |
|---|---|---|---|
| Infrastructure | `common/` | 2.1k | Paths, SQLite connection, YAML read/write, hash chain, Vault credential store, sensitive rules SSoT. Zero business logic. |
| Execution | `engine/` | 39.4k | Agent framework: LLM (Anthropic prompt caching + OpenAI-compatible), pipeline + ReAct (active-turn compaction + read-only batching), sub-agents (`worktree` isolation + live progress), memory, skills, tools (eager core schemas + `FileSnapshot` checkpoints), safety (guard/audit/taint/rules), OS sandbox (Seatbelt/bwrap/doctor + live stdout/stderr streaming), observability. Zero platform knowledge. |
| Content | `agents/` | 11.1k | Smith identity seed, pipelines, gates, conditions, tools, skills, subagents, hooks, safety rules. Pure content. |
| Platform | `server/` | 7.6k | FastAPI. Orchestration, session/side-session/checkpoint-rewind/agent/auto-task lifecycle, 48 HTTP/SSE endpoints (47 router endpoints across `agent`/`config`/`vault` + `/api/health`). |
| Terminal UI | `shell/` | 12.8k TS | Ink shell (`smith`, `smith doctor`). Dual-channel TUI (`/side`), `/undo` checkpoint rewind, live tool/sub-agent progress, steering, approval cards, auto-starts the backend. |

Rules:

- `engine/` must not know FastAPI, HTTP, or agent instance management
- `engine/sandbox/` must not import `engine/safety/` or `server/`; shared
  sensitive-path rules live in `common/sensitive_rules.py`
- `agents/` gates, conditions, and tools import nothing from other layers — the
  tool registry loads its `.py` files via `exec_module`, so the contract is
  `TOOL_META` + `execute`, not types, and a path constant cannot be shared into
  them (sensitive-path rules are injected at runtime as plain data via
  `common/sensitive_rules.py::export_tool_rule_bundle()`). The one sanctioned
  exception is `agents/smith/hooks/`: hooks implement the
  `engine.execution.hooks` ABCs and may read `common` for the data root. Both
  boundaries are test-enforced (`engine/tests/architecture/test_architecture_boundaries.py`,
  `engine/tests/skill/test_skill_chain.py`).
- `server/app/routers/` stays thin — extract params, call service, return result
- `server/app/` is the FastAPI application package; keep this conventional layout
- `agents/smith/` is where Smith's built-in identity seed lives
- New capabilities → add skills, not new agents
- `engine/observability/` and `engine/execution/orchestration/run_state.py`
  share `~/.agent-smith/runs/`: observability retention prunes both (plus
  per-run entries in `ToolExecutionLedger` via `ToolExecutionLedger.prune_run()`)
  through `RunStateStore.prune()`, so `AGENT_SMITH_OBSERVABILITY_*` also bounds
  how long a finished run stays resumable.

`common/paths.py` is the single source of truth for the runtime data root
(`~/.agent-smith`, created `0o700`/`0o600`; a pre-existing directory keeps the
mode the user gave it). `engine/safety/tool_guard.py` anchors its non-bypassable
platform-write protection on it.

## 6. Files That Matter

| Area | Key Files |
|---|---|
| Terminal entry | `shell/bin/smith.js` → `shell/src/index.tsx`, `shell/src/doctor.ts` |
| Backend spawn | `shell/src/dev-server.ts` (runs `uv run uvicorn app.main:app`) |
| Engine assembly | `server/app/services/engine_runtime.py` |
| Agent lifecycle | `server/app/services/agent_profile_service.py` |
| Chat + execution | `server/app/services/session_service.py` (main + `/side` + `/steer` + `/undo`) |
| Vault & sandbox API | `server/app/routers/vault.py`, `server/app/routers/config.py` |
| Run lifecycle | `engine/execution/orchestration/lifecycle.py` |
| Agent dispatch | `engine/execution/orchestration/agent_loop.py` |
| ReAct + concurrency | `engine/execution/react/react_loop.py`, `.../react/react_helpers.py`, `.../react/tool_batch.py` |
| Steering + budget | `engine/execution/steering.py`, `engine/execution/task_budget.py` |
| Task routing | `engine/execution/routing/task_router.py`, `engine/identity/catalog.py` |
| Pipeline + skill chain | `engine/execution/pipeline/pipeline.py`, `.../skill_chain.py` |
| Context + ledger | `engine/context/assembler.py`, `.../fitting.py`, `.../action_ledger.py` |
| Tool policy + safety | `engine/safety/tool_policy.py`, `tool_guard.py`, `audit_log.py`, `rules.py`, `taint.py`, `approval.py`, `fact_gate.py` |
| Tool snapshots + ledger | `engine/tool/registry.py`, `engine/tool/snapshot.py`, `engine/tool/ledger.py` |
| OS Sandbox + doctor | `engine/sandbox/{config,factory,host,macos_seatbelt,linux_bwrap,preflight,doctor}.py` |
| Hook system | `engine/execution/hooks/` (framework), `agents/smith/hooks/` (built-in hooks) |
| Sub-agents | `engine/execution/subagent/` (framework), `agents/subagents/*.yaml` (types), `agents/tools/sub_agent.py` (provider) |
| Eval harness | `engine/tests/eval/{cases,harness,run_eval}.py`, `engine/tests/eval/baseline.json` |
| Data root & Vault | `common/paths.py`, `common/vault.py`, `common/sensitive_rules.py`, `common/hash_chain.py` |
| Smith profile seed | `agents/smith/` |
| End-to-end map | `docs/architecture/11-全链路白盒地图.md` |

### 6a. Hook System

Three-layer pluggable tool-lifecycle hooks (`PreToolHook` → `PostToolHook` →
`StopHook`) loaded from `agents/smith/hooks.yaml` + `~/.agent-smith/hooks.yaml`:
`config-protection` (Pre), `console-warn` (Post), `quality-gate` (Post, async),
`cost-tracker` (Stop, async). `FactGate` (`engine/safety/fact_gate.py`) is not a
pluggable hook — it is wired per request in `lifecycle.py`, always active,
challenge-only, and tracks read evidence per path/directory to avoid false
challenges after the target file has already been read.

### 6b. Sub-Agent System

Smith can delegate scoped work to isolated ephemeral sub-agents
(`agents/subagents/{explorer,reviewer,implementer}.yaml`) via `sub_agent`:
- **Current status (implemented, opt-in / disabled by default):** `sub_agent` is
  registered in `_BUILTIN_PROVIDER_FILENAMES` and wired by `bind_sub_agent_tool()`
  (not `hidden`), but intentionally omitted from `agents/smith/config.yaml`
  (`tools.enabled`) and `agents/identities/coding.yaml`. Add `sub_agent` to
  `~/.agent-smith/agent/config.yaml` `tools.enabled` to enable it.
- **Isolation & invariants:** Fresh isolated ReAct conversation per task (does
  not inherit parent prompt/history/memory), optional detached `git worktree`
  write isolation (`isolation: worktree`, with automatic diff capture & cleanup),
  live `SUBAGENT_PROGRESS` streaming to parent UI, no recursion (`sub_agent`
  stripped twice), `ScopedToolRegistry` intersecting parent tools, forked
  `ToolGuard` (with isolated `FileGuard`) + `SessionTaintStore` (taint merges
  monotonically back to parent), per-subagent `FactGate`,
  `without_approval_context()`, `without_steering_inbox()`, engine ceilings
  (10 tasks/call, 8 parallel, 40 iters, 400k tokens/agent, 600k/batch,
  600s/task) nested under parent `TaskBudget`, and a 40 KB byte-budgeted report.
  Full details in `docs/subsystems/24-子Agent委派.md` and `CLAUDE.md` §6b.

## 7. Smith Profile System

Only one built-in Smith identity exists. Its source files live in `agents/smith/`
(`role.md`, `style.md`, `workflow.md`, `context.md`, `toolbox.md`, `config.yaml`).
The legacy `personal-assistant` id remains only as a compatibility role/template
id (`SMITH_TEMPLATE_ID` in `engine/llm/model_config.py`, `role:` in
`agents/smith/config.yaml`) for existing API and data paths. Legacy multi-agent
templates have been removed; optional skills can still be installed into Smith's
runtime profile.

Skills that ship with Smith are mirrored into `~/.agent-smith/builtin/skills/`,
discovered by scanning `agents/skills/` for directories holding a `SKILL.md`
(currently 16 loadable skills; 8 reference-only directories without `SKILL.md`
are intentionally skipped). A wheel install ships them through
`[tool.setuptools.data-files]` in `common/pyproject.toml`, which needs one entry
per skill — a test asserts that declaration stays in sync.

Profile seeding is copy-once: `init_smith_profile_files` skips any file that
already exists in `~/.agent-smith/`, so additions to the repo seed reach fresh
installs only. Existing installs configure features by editing
`~/.agent-smith/config.yaml` or `~/.agent-smith/agent/config.yaml` directly.

## 8. Implementation Guidance

- Inspect current code first; prefer existing patterns
- Keep changes local; preserve compatibility unless asked to break it
- New task workflows → `SKILL.md` files, not new agents
- Smith identity changes belong in `agents/smith/`; capabilities belong in skills
- Safety changes: `tool_guard.py` is the non-bypassable boundary, `fact_gate.py`
  only challenges and can be retried. Keep the guard first — a test enforces it.

### Working Rhythm

Intent routing decides between direct ReAct and one of the three shipped skill
chains (§3). Explicit entry points:

| Intent | Entry |
|---|---|
| Turn a vague ask into a decided plan | `grill me` → `grilling` → `research` → `ecc-plan` |
| Requirements research | keywords (`需求调研`, `调研`, `研究一下`, …) → `requirements-research` chain |
| TDD feature/bugfix | keywords (`tdd`, `测试驱动`, `先写测试`, …) → `tdd-development` chain |
| Review a diff before it lands | keywords (`code review`, `代码评审`, `评审一下`, …) → `code-review` chain |
| Everything else | stays in generic direct ReAct |

Routing is **lexical only** — `IdentityCatalog` keyword/example matching with
priority via `route_task()` (no LLM fallback classifier). `grill me` stops at
shared understanding — it does not hand off or implement.

## 9. Testing And Verification

```bash
cd server && uv run --with pytest --with pytest-asyncio pytest
cd engine && uv run --with pytest --with pytest-asyncio pytest
cd engine && uv run python -m tests.eval.run_eval --mode replay
cd shell && npm run build && npm test
python3 docs/check-links.py
cd server && uv run uvicorn app.main:app --port 8000
```

Current test inventory: engine 1,419 tests (including 26-case replay eval suite
across 8 categories and Round 2 hardening suites; 1 Linux `bwrap` test skipped
on macOS), server 280 tests (33 files; 5 skipped), shell 41 test files (326 test
cases). GitHub Actions CI (`.github/workflows/ci.yml`) runs all 4 jobs (`Docs
Links`, `Engine Tests & Replay Eval` with Linux `bwrap`, `Server Tests`, `Shell
Lint, Build & Test`). The engine's Seatbelt skips appear on Linux only
(`@pytest.mark.skipif(sys.platform != "darwin")`).

Environment notes:
- `shell` has 12 auth-dependent tests that fail without
  `~/.agent-smith/auth_token` (`chmod 600`).
- On machines with a fake-IP TUN DNS proxy (e.g. `198.18.0.0/15`), tests that
  exercise `validate_llm_base_url` against `*.example` or `api.anthropic.com`
  fail SSRF global-IP validation.

## 10. Not Implemented Yet

Product intent recorded here so it is not mistaken for existing behavior:

- **Knowledge injection.** Earlier drafts described injecting domain expertise
  docs on demand. No such mechanism exists. `agent_profiles.knowledge` is a
  `list[str]` column that the prompt assembler does not read.

## 11. Default Decision Rule

If a choice is unclear, prefer the option that:

- makes the single-Agent terminal experience more usable
- reuses existing skill infrastructure
- avoids introducing multi-agent *routing* complexity (delegation via §6b
  sub-agents is fine; a second resident Agent is not)
- keeps changes minimal and reversible
