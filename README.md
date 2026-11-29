# openSmith

> A local-first, terminal-native agent workbench.

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=for-the-badge&logo=python&logoColor=white)
![TypeScript](https://img.shields.io/badge/TypeScript-3178C6?style=for-the-badge&logo=typescript&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?style=for-the-badge&logo=fastapi&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-003B57?style=for-the-badge&logo=sqlite&logoColor=white)
![React](https://img.shields.io/badge/React-61DAFB?style=for-the-badge&logo=react&logoColor=black)
![Anthropic](https://img.shields.io/badge/Claude-191919?style=for-the-badge&logo=anthropic&logoColor=white)
![OpenAI](https://img.shields.io/badge/OpenAI-412991?style=for-the-badge&logo=openai&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green?style=for-the-badge)

Smith is a single, always-on agent that runs on your machine. It keeps
conversation context, accumulates memory across sessions, and switches workflows
through skills. One resident agent, one main conversation — no multi-agent
routing layer to reason about (with optional ephemeral read-only `/side` chats
and opt-in isolated sub-agent delegation).

Everything runs locally: the shell, the API server, the execution engine, and
the SQLite database. The only outbound traffic goes to the LLM provider you
configure.

---

## Why One Agent

Multi-agent frameworks spend their complexity budget on orchestration —
delegation, hand-off protocols, shared scratchpads, and the failure modes each of
those introduces. openSmith spends it on the single agent instead:

| Concern | How openSmith handles it |
|---|---|
| Different task types | **Skills** — a task-specific workflow loaded into the prompt, not a separate agent |
| Multi-step work | **Skill chains** — declared pipelines with gates between stages |
| Long-lived context | **Memory** — compiled from evidence, not appended transcripts |
| Dangerous operations | **Tool guard + fact gate + OS sandbox** — non-bypassable boundary, challenge layer, Seatbelt (macOS) / Bubblewrap (Linux), and session taint tracking |
| Correctness of intermediate steps | **Gates** — a stage must produce its contract before the next one runs |

---

## What It Does

- **Interactive terminal** — a single rich Ink shell (`smith` + `smith doctor`), launched from any project directory, with mid-turn steering and parallel read-only `/side` chat
- **Skill-based workflows** — debug, plan, review, or reply directly, chosen per task
- **Skill chains** — requirements research, TDD development, and code review run as gated pipelines
- **Real tools & OS sandbox** — file I/O, sandboxed shell (macOS Seatbelt / Linux `bwrap`), Git, web search, local credential Vault (`{{vault:NAME}}`), and MCP servers, each behind permission levels and unified turn budgets
- **Persistent memory** — sessions, agent memory, and project context survive restarts
- **Multi-provider LLM** — OpenAI-compatible and Anthropic, routed by use case (interactive / gate / background)
- **Auditable by construction** — tamper-evident hash chains over audit logs and run traces, plus structured execution events and diagnostics (`/runs`, `/trace`, `/doctor`)

---

## Quick Start

### Prerequisites

- Python 3.11+
- [uv](https://docs.astral.sh/uv/)
- Node.js 22+

### Install

```bash
# Backend
cd server && uv sync

# Terminal shell — build, then link `smith` onto your PATH
cd ../shell && npm ci && npm run build && npm link
```

If an older release left a `smith` from `uv tool install`, remove it first — it
points at the deleted Python CLI and shadows the shell entry point:

```bash
uv tool uninstall agent-smith-server
```

`npm link` symlinks the global `smith` to this working copy rather than copying
it, so `smith` works from any directory and finds `server/` through its own
install path. The trade-off: it breaks if the repository moves, and it picks up
source edits only after `npm run build`. Verify with:

```bash
ls -l "$(which smith)"   # → .../lib/node_modules/smith-shell/bin/smith.js
```

### Configure

Set your LLM provider through environment variables:

```bash
export AGENTSMITH_LLM_PROVIDER=openai          # openai / anthropic
export AGENTSMITH_LLM_API_KEY="sk-..."
export AGENTSMITH_LLM_BASE_URL="https://api.openai.com/v1"
export AGENTSMITH_LLM_MODEL="your-model"
```

Or write `~/.agent-smith/config.yaml`:

```yaml
llm:
  provider: openai
  api_key: sk-...
  base_url: https://api.openai.com/v1
  model: your-model
```

### Run

```bash
# From any project directory — the backend starts automatically
smith
```

### Context Files

`~/.agent-smith/SMITH.md` is your user-wide instruction file: it applies to every
run. A repository's own `.smith/SMITH.md` holds rules that belong to that project
only. Both are read while a run is assembled, so edits take effect on the next
request without restarting the backend.

Inside the shell, `/reload` starts a fresh session while keeping the previous one
in history, so the next task begins with the current context.

---

## Architecture

```mermaid
graph LR
    U[User] --> S[Shell · Ink / React]
    S -->|HTTP + SSE| V[Server · FastAPI]
    V --> E[Engine · execution runtime]
    E --> A[Agents · identity / skills / tools]
    E --> C[Common · paths / YAML / SQLite]
    E --> L[LLM provider]
    E --> M[MCP servers]
    L --> R[Execution events]
    M --> R
    R --> V
    V --> S
    S --> O[Response]
```

Dependencies flow one way — `server → engine → common`. The engine never imports
FastAPI, and `agents/` imports nothing from the other layers: it is loaded at
runtime, so its contract is file shape, not Python types.

| Layer | Directory | Responsibility |
|---|---|---|
| Infrastructure | `common/` | Paths, YAML config, SQLite connection, audit hash chain, Vault credential store, sensitive rules SSoT. No business logic. |
| Execution | `engine/` | Agent framework: LLM, ReAct loop, pipelines, sub-agents, memory, skills, tools, safety, OS sandbox, observability. No platform knowledge. |
| Content | `agents/` | Smith's identity seed, pipelines, gates, conditions, sub-agent types, tools, skills, hooks, safety rules. Pure content. |
| Platform | `server/` | FastAPI app: orchestration, session/side-session/agent/auto-task lifecycle, HTTP/SSE endpoints. |
| Terminal UI | `shell/` | Ink shell (`smith`, `smith doctor`). Talks to the server over local HTTP/SSE, auto-starts the backend. |

---

## Repository Layout

```
openSmith/
├── agents/                     # Content layer — loaded at runtime, never imported
│   ├── conditions/             #   Predicates deciding whether a pipeline node runs
│   ├── gates/                  #   Stage contracts: what a node must produce to advance
│   ├── identities/             #   Identity and route declarations (smith.yaml, coding.yaml)
│   ├── pipelines/              #   Skill-chain definitions
│   ├── safety/                 #   Declarative safety rules
│   ├── skills/                 #   Built-in skills, one directory per SKILL.md
│   ├── smith/                  #   Smith's identity seed: role, style, workflow, hooks
│   ├── subagents/              #   Ephemeral sub-agent type specs (explorer, implementer, reviewer)
│   ├── tools/                  #   Tool providers (TOOL_META + execute)
│   ├── output_style.md         #   Response style layer injected into the prompt
│   └── README.md
│
├── common/                     # Infrastructure layer — zero business logic
│   ├── config.py               #   Lazy path configuration export
│   ├── database.py             #   SQLite connection management (shared + dedicated)
│   ├── hash_chain.py           #   Tamper-evident audit & trace log hash chain
│   ├── paths.py                #   Single source of truth for the data root (~/.agent-smith)
│   ├── sensitive_rules.py      #   Sensitive path/credential rules SSoT
│   ├── vault.py                #   Local credential store ({{vault:NAME}}) and redactor
│   ├── yaml_utils.py           #   Safe YAML read/write
│   └── pyproject.toml
│
├── engine/                     # Execution layer — the agent framework
│   ├── context/                #   Prompt assembly, fitting, compression, DroppedActionLedger
│   ├── execution/              #   Run lifecycle and control flow
│   │   ├── hooks/              #     Pre/Post/Stop tool-lifecycle & extension hook frameworks
│   │   ├── orchestration/      #     Run lifecycle, runtime preparation, agent dispatch
│   │   ├── pipeline/           #     Pipeline and skill-chain execution
│   │   ├── react/              #     ReAct loop + parallel read-only tool batching
│   │   ├── routing/            #     Lexical intent routing
│   │   ├── subagent/           #     Ephemeral sub-agent catalog and isolated runner
│   │   ├── steering.py         #     Mid-turn steering broker and inbox
│   │   └── task_budget.py      #     Unified token / wall-clock / USD turn budgets
│   ├── identity/               #   Identity catalog and route resolution
│   ├── llm/                    #   Provider adapters, model configuration, replay
│   ├── mcp/                    #   MCP client (stdio / streamable HTTP) and session pool
│   ├── memory/                 #   Evidence log, changeset compiler, guards, Dream, git snapshots
│   ├── observability/          #   Hash-chained traces, summaries, incidents, diagnosis
│   ├── safety/                 #   ToolGuard, FactGate, declarative rules, session taint, approval
│   ├── sandbox/                #   OS isolation (macOS Seatbelt, Linux bwrap), preflight, doctor
│   ├── skill/                  #   Skill discovery, loading, and execution
│   ├── tool/                   #   Tool registry, idempotency ledger, snapshots, truncation
│   ├── tests/                  #   Engine test suite
│   └── pyproject.toml
│
├── server/                     # Platform layer — FastAPI
│   ├── app/
│   │   ├── infrastructure/     #     Auth token, SQLite schema, repositories, profile seeding
│   │   ├── routers/            #     Thin HTTP/SSE endpoints (agent, config, vault)
│   │   ├── schemas/            #     Request and response models
│   │   ├── services/           #     Orchestration: runtime, sessions, side-chat, auto-tasks, vault
│   │   ├── utils/              #     5-field cron parser
│   │   └── main.py             #     ASGI entry point
│   ├── docs/
│   ├── tests/
│   └── pyproject.toml
│
├── shell/                      # Terminal UI — Ink / React
│   ├── bin/smith.js            #   CLI entry point (smith, smith doctor)
│   ├── src/                    #   Components, transcript rendering, dual-channel store, API bridge
│   ├── scripts/                #   Test runner
│   ├── biome.json              #   Lint and format configuration
│   └── package.json
│
├── docs/                       # Documentation (start at docs/README.md)
│   ├── guide/                  #   01-02: Product positioning & quick start
│   ├── architecture/           #   10-12: System architecture, end-to-end map, glossary
│   ├── subsystems/             #   20-30: Cross-cutting subsystem manuals
│   ├── layers/                 #   40-44: Layer-by-layer code manuals
│   ├── project/                #   50-52: Conventions, roadmap, comparisons
│   ├── archive/                #   Superseded drafts (not current fact)
│   ├── adr/ analysis/ capabilities/ reference/ research/ superpowers/
│   └── check-links.py          #   Relative-link verifier
│
├── .githooks/                  # Repository git hooks
├── AGENTS.md                   # Brief for coding agents working in this repo
├── CLAUDE.md                   # Working brief: architecture, boundaries, verification
└── CONTEXT.md                  # Security & approval glossary
```

---

## Documentation

**Start with [`docs/README.md`](docs/README.md)** — the reading map. Every topic
has exactly one authoritative document, all of it written against the source:

| Where | What |
| --- | --- |
| [`docs/guide/`](docs/guide) | What Smith is, and getting it running |
| [`docs/architecture/`](docs/architecture) | Layers, one request end to end, glossary |
| [`docs/subsystems/`](docs/subsystems) | How each subsystem runs — loop, memory, context, tools & safety, sub-agents, LLM, MCP, observability, routing, skills, sandbox |
| [`docs/layers/`](docs/layers) | What each code layer is responsible for |
| [`docs/project/`](docs/project) | Conventions, roadmap, external comparisons |

Superseded drafts live in [`docs/archive/`](docs/archive) and are **not current
fact** — each carries a banner naming the document that replaced it and why.
Writing and diagram conventions are in
[`docs/00`](docs/00-文档阅读指南与表达规范.md). When documentation and code
disagree, the code wins.

---

## Development

```bash
cd engine && uv run --extra test pytest tests   # Engine tests
cd server && uv run --extra dev  pytest tests   # Server tests
cd shell  && npm test && npm run check          # Shell tests + typecheck
```

Run the backend in the foreground when you need it directly:

```bash
cd server && uv run uvicorn app.main:app --port 8000
```

Note for non-macOS contributors: a number of engine tests exercise the macOS
Seatbelt sandbox and are skipped elsewhere. A Seatbelt test that *fails* rather
than skips on Linux is missing its platform marker.

---

## Contributing

New capability? Add a **skill**, not an agent. The architecture boundaries in
[`CLAUDE.md`](CLAUDE.md) are enforced by the import graph and by tests — keep
`engine/` free of HTTP concepts, and keep `agents/` importing nothing.

---

## License

MIT
