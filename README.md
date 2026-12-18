# flow

A minimal agent graph engine: workflows of headless Claude Code sessions as a graph of blocks, with conditional routes, fan-out and fan-in, reviewers, retries and approval gates. One Python file, no server, no database.

- **Block**: a reusable step in `blocks/<name>/`. `block.yaml` holds the answer format (JSON Schema), allowed tools,
  an optional check script, an optional reviewer rubric (`review:`, may `{{include}}` files; `review_when:` limits
  the review to answers matching an expression over `out`), and `once: true` for steps with real-world effects.
  `prompt.md` holds the instructions; `{{include path}}` splices in a file (path relative to the flows home).
- **Workflow**: `workflows/<name>.yaml` wires blocks into a graph. Routes are checked top to bottom; the first match
  wins. A step may set `model:` to pin the model for that step. `when:` is a small safe expression over the step's answer (`out`) and the item's data (`data`). `each:` fans
  out, one new item per element. `gate: true` waits for a human.
- **Item**: one unit of work moving through a workflow, with its own state file and work folder.

```yaml
start: draft
steps:
  draft:
    block: draft-reply
    gate: true
    routes:
      - when: out.intent == "decline"
        to: archive
      - to: send
  send:    {block: send, routes: [{to: end}]}
  archive: {block: archive, routes: [{to: end}]}
```

An **external** block (`external: chrome`, `external: human`) is done by someone outside the engine: the item waits
in status `external` until `flow done ITEM JSON` or `flow fail ITEM REASON` brings the result, which then goes
through the same format check, check script and reviewer as a worker's answer. This is how a step that needs a
logged-in browser or a person plugs into an otherwise headless workflow.

A **review view** (`review_view: view.py` in block.yaml) picks what the reviewer sees: it gets the answer and the
item data on stdin and prints `{item, answer}`, or nothing to skip the review. In a batch, it lets the reviewer read only
the risky part (say, the decisions that delete something) with full context, instead of rereading the whole batch.

A **driver** (`driver: connect.py` in block.yaml) is a script that does the step for zero tokens: the item's data
in on stdin, the answer out as JSON, then the same format check, check script, reviewer and record as any
answer. Exit 3 means "I can't handle this one" and the item falls back to the block's `external` owner (an agent
or a person), so the pattern is: let the agent do it once or twice, distill the script into the block folder, keep
the agent as the fallback. One script per block; the block boundary is the script boundary.

A check script exits 0 to pass, 1 to fail with a reason the worker can fix (printed on stdout), or 2 to fail for a
reason no retry can change, such as a do-not-contact rule: the item stops at once.

A **record** script (`record: record.py` in block.yaml) runs after a step passes and before it routes on. It gets
the answer and the item's data on stdin and writes whatever the workflow must never forget (a message sent, a
verdict) to the workflow's own store, such as a database. If it fails, the item stops: nothing moves on unrecorded.

**Parallelism** is not in the workflow files. The engine runs up to `FLOW_PARALLEL` ready items at once (default: two per CPU core, at most 32; 0 = no cap) 
once, oldest first; each still gets its own session, checks, reviewer and record. A block with `lane: <name>` runs
one item at a time in that lane, for a resource that cannot be shared (a logged-in browser, a printer); the name is
the workflow's own. With `lane_key: <expr>` (a `when`-style expression over the item's data, e.g. `data.input.device`)
each value is its own lane, `NAME=value`: one lane per phone or login, so a fleet grows by data, not by new blocks; an
item with no value falls back to the shared `NAME` lane. A route whose `to` is a list forks the item, one child per branch, each carrying the data so far.

**Batching** is the opposite: one step handles many things in one go (one search that finds twenty people, one
inbox read that answers ten mails) and answers with a list. The record script sees the whole list once; an `each:`
route then makes one item per element for the steps that follow, where parallelism and lanes take over. Each child
gets its element as `data.input` and the batch's own input as `data.batch`, so a preset set on the batch is visible
downstream (`when: data.batch.channel == "email"`).

**Fan-in** closes a fan-out. A step with `join: true` and no block gathers the children of one `each:` fan-out
(or one fork). Each child's result is written into ONE merged item the moment it arrives, so finished work is on
disk at once: `data.<join step>` = `{parts, items, missing}` (arrived children's data, their ids, siblings that got
stuck). With `gate: true` you can approve the merge any time, with whatever has arrived; without a gate it moves on
once no sibling can still arrive. Nobody is too late: a child arriving after its merge was approved or moved on
opens the next round (`ID.STEP-2`, `-3`, ...), so you can stop whenever and continue from what is already done.

```yaml
classify: {block: classify, routes: [{to: merge}]}     # many children, in parallel
merge:    {join: true, gate: true, routes: [{to: apply}]}   # one item, one approval
```

**Schedules** are a property, not something flow runs: `schedule: "52 6 * * *"` (5-field cron) in the workflow file
says when it should run, and `flow catalog` reports it. The host's scheduler (on the box, the jobs tool) reads it and
calls `flow run WORKFLOW`, which adds a run keyed by the minute and ticks it. Flow never touches the crontab.

## How a step runs

worker turn → answer matches the format? → check script → fresh reviewer → pass: follow the routes, or wait at the
gate. Fail: retry in the same session with the reason. After `max_attempts` (default 3) the item is `stuck`.

Every item-step pair keeps its own Claude session, so its conversation history is its own. The item's state file
holds the session pointers; retry, loop back, reject and jump all resume the target step's session. The reviewer is
always a fresh session.

### Proof travels with the claim (Reza 2026-12-04)

A worker hands its check script exactly what the check needs: each fact with the place it came from (a number with
its row id; a computed number with its inputs). The check only verifies that proof, looking where it points; it
never searches for where a claim might come from. Missing or wrong proof fails the answer, which is retried.

## Step profiles (first slice, built)

A block may name `use: <profile>`; the engine reads `profiles/<profile>.yaml` and the keys written in `block.yaml`
override it, each key replaced whole. A missing key means off, so a block without `use:` runs exactly as before.
Paths are relative to the workflow repo (the flows home). Three keys work so far:

- `output`: the answer's JSON Schema, passed as `--json-schema`; the answer is read from `structured_output`.
- `context: {prompt: file, dirs: [...]}`: `--append-system-prompt-file` and one `--add-dir` per folder. Missing files are config errors.
- `done: <command>`: runs after the answer passes its format and check, before the reviewer, in the workflow repo,
  with `{out, data, work}` on stdin and `FLOW_WORK` set to the item's work folder. Nonzero = not done: its output goes back to the worker and the step retries.

## Planned: step profiles on the Claude Code surface

Decided 2026-11-28: Flow builds on plain Claude Code (`claude -p`, Reza's subscription) plus the Agent SDK, not a third-party framework. Each workflow step gets a **profile**: one file that picks exactly which parts of the surface below that step runs with. Claude may propose profile edits; they merge only with Reza's approval (bin/work).

What Claude Code exposes, and how a step selects it:

| Piece | Per-step switch |
|---|---|
| AGENTS.md / standing context | working dir, `--append-system-prompt(-file)`, `--system-prompt` |
| settings.json (model, env, defaults) | `--settings <file-or-json>`, `--model` |
| Permissions (allow/deny, modes) | `--allowedTools`, `--disallowedTools`, `--permission-mode`, `--permission-prompts none` |
| Hooks (SessionStart, UserPromptSubmit, Pre/PostToolUse, PermissionRequest, Stop, SubagentStop, PreCompact, SessionEnd) | inside `--settings` |
| Skills, slash commands | working dir or `--add-dir` |
| Subagents | `--agents <file-or-json>` |
| MCP servers | `--mcp-config` (+ strict) |
| Plugins | `--plugin-dir` |
| Output styles | settings / `/output-style` |
| Structured output | `--output-format json --json-schema` (result in `structured_output`) |
| Streaming | `--output-format stream-json --include-partial-messages` |
| Sessions | `--resume <id>`, `--continue` |
| Sandbox (Bash files + network limits, Linux OK) | sandbox keys in `--settings` |
| Budget / length | `--max-turns`, `--max-budget-usd` |
| Agent SDK (Python/TS) | same options as a library; warm session, callbacks (`canUseTool`), streaming |

Not `--bare`: it needs an API key, so it is off the subscription. Pass every piece explicitly instead.

Most useful for Flow, to build first:
1. `--json-schema` for every step's output, so gates read fields, never prose.
2. Hooks: SessionStart injects the step's context; PreToolUse guards; Stop runs the step's done check.
3. Approvals: outward/irreversible acts go to Reza as a text he answers "approve"/"approved" (one pending, 10-minute expiry), via a PermissionRequest hook or `--permission-prompt-tool`.
4. Per-step permissions + sandbox, so a step can only touch what it needs.
5. `--resume` for steps that continue one conversation; `--max-budget-usd` / `--max-turns` as hard caps.
6. Agent SDK where a step needs a warm, streaming session (the G2 glasses client first).

### Profile format (approved by Reza 2026-11-28)

Universal: nothing in a profile is tied to the box or to one repo; paths are relative to the workflow's repo. A profile extends `blocks/<name>/block.yaml`. A block may name an optional shared profile, `profiles/<name>.yaml`, with `use:`; keys written in the block override the profile. A missing key means off, so existing workflows run unchanged.

```yaml
use: voice              # optional shared profile (profiles/voice.yaml)
output: {...}           # exists -> --json-schema
tools: [Read, Bash]     # exists
mcp: {...}              # exists
model: haiku            # exists
context:                # new -> --append-system-prompt-file, --add-dir
  prompt: context.md
  dirs: [~/box]
hooks:                  # new -> generated --settings file
  start: bin/inject-context     # SessionStart
  before_tool: bin/guard        # PreToolUse
  done: bin/done-check          # Stop
permissions:            # new
  allow: ["Bash(git status *)"]
  deny:  ["Bash(rm *)"]
  approve_by_text: [mail, spend, push]  # PermissionRequest -> text Reza; he replies "approve"/"approved"; one pending, 10 min expiry
sandbox:                # new -> sandbox keys in --settings
  write: [./]
  network: [api.github.com]
agents: agents.json     # new -> --agents
limits: {turns: 20, budget_usd: 0.50, seconds: 600}   # --max-turns, --max-budget-usd, timeout
```

## Safety

Sessions run as a locked-down user (`setup.sh`) that cannot read your home folder or write anything except the item's
work folder. Checks, prompts and state belong to the runner, so a session cannot tamper with how it is judged. Each
block gets only its listed tools. A `once` step cut off mid-run is never retried blind.

## Use

```
sudo bash setup.sh          # once: sandbox user, Claude token, the `flow` command, a 15-minute schedule
flow new block NAME [--external WHO] [--check] [--record]   # scaffold a block; flow new workflow NAME BLOCK... chains blocks
flow validate               # check every workflow and its blocks
flow add WORKFLOW '{"name": "Sam"}' --key sam
flow add WORKFLOW @preset --key sam    # a named input from flavors.yaml ({workflow: {preset: input}}): one graph, many presets
flow tick                   # run ready items (cron does this)
flow status | flow show ITEM
flow report [WORKFLOW] [--since DATE]   # items, Claude calls, cost, tokens (in, cached, out), retries, wall time, and per-step waits, from the events log
flow approve ITEM | flow reject ITEM NOTE | flow jump ITEM STEP [NOTE]
flow done ITEM '{"sent": true}' | flow fail ITEM REASON     # results of external steps
```

Every command prints JSON, so an agent can operate it.

## Tests

Three layers, so the fake can never drift from the real thing:

- `tests/test_flow.py`: every behavior and failure case, against `tests/fake_claude.py`, a fake that behaves like the
  real CLI where the runner depends on it: the same reply fields, real session files, and the same errors for a
  missing session, a reused or malformed session ID, and an unknown flag.
- `tests/test_contract.py`: real replies captured from Claude Code (`tests/fixtures/`) parse correctly, the fake fails
  exactly like the real CLI, and every flag the runner passes exists in the installed `claude` (runs wherever one is
  installed; no login needed).
- `tests/test_live.py`: the same core behaviors against real Claude (structured output, resume memory, tool limits,
  sandbox escape attempts). Opt in with `FLOW_LIVE=1`; add `FLOW_RECORD=tests/fixtures/recorded` to keep the raw
  replies, which the contract tests then check too.

```
python3 -m unittest discover -s tests                     # fake + contract
FLOW_LIVE=1 FLOW_LIVE_SANDBOX=1 FLOW_CLAUDE="sudo -n -u flowagent /usr/local/bin/flow-claude" \
  FLOW_RECORD=tests/fixtures/recorded python3 -m unittest tests.test_live
```

## Design decisions (Reza, Oct 2026)

- Named Flow on 2026-10-19 (formerly local-agent-orchestrator): an engine, not a runtime. Dokima was the runtime.
- Workflows are found like `.git`: each repo carries its own `flows/` folder; listing every active workflow is a
  directory search, never a central registry. Workflows run on the box and on his PC (WSL); GitHub is the one source
  of truth and every copy syncs to it.
- Logging is structural, never left to a model. Steps are "fat" where mass parallel work fits, workflows "slim"
  (find, apply, outreach stay separate, never one monolith).
- Fan-in publishes each chunk's result to disk as it arrives, with no cap on late arrivals, so a run can stop any
  time and continue from what is done.
- Idea (2026-10-27): a test-first coding workflow: agree tests, write them, review them, then a worker codes until green.
- Idea (2026-11-23): one MCP server on the box that runs Flow workflows headlessly as tools for his agents, with
  guardrails, security, evals and scope locking designed in.
