#!/usr/bin/env python3
"""flow: a tiny local runner for workflows of headless Claude steps.

A BLOCK is a reusable step: blocks/<name>/block.yaml (+ prompt.md, + optional check script).
A WORKFLOW wires blocks into a graph: workflows/<name>.yaml. An ITEM is one unit of work moving through it.
Every item-step pair keeps its own Claude session (its own conversation history); the item's state file holds the
pointers. Retry, loop back and jump are all the same move: point the item at a step, resume that step's session.

  flow add WORKFLOW [JSON|@FLAVOR] [--key K] [--step S]   new item (at the start step, or S); JSON, or a preset from
                                       FLOW_HOME/flavors.yaml ({workflow: {flavor: input}}), becomes data.input; --key dedupes
  flow tick [WORKFLOW]                 run every ready item until it ends, waits at a gate or gets stuck
  flow run WORKFLOW [JSON]             add a run keyed by the minute, then tick that workflow (what a schedule calls)
  (scheduling is not flow's job: the host's job system runs `flow run WORKFLOW`; a workflow never says when)
  flow report [WORKFLOW] [--since DATE]   items, Claude calls, cost, tokens (in, cached, out), retries, wait per step
  flow status [WORKFLOW]               one JSON line per item
  flow show ITEM                       one item's whole state (ITEM may be WORKFLOW/ID when ids collide)
  flow approve ITEM                    pass a gate
  flow reject ITEM NOTE                send a gated item back to its step with your note
  flow jump ITEM STEP [NOTE]           move an item to any step (resumes that step's session if it has one)
  flow cancel ITEM [NOTE]              stop an item for good (e.g. a gate superseded by a newer run); kept for history
  flow done ITEM JSON                  hand an external step its result (checked like a worker's answer)
  flow fail ITEM REASON                report that an external step could not be done
  flow validate [WORKFLOW]             check workflow files and the blocks they use
  flow catalog                         every workflow in every flows home (FLOW_HOMES, or ~/*/flows and ~/*/flow):
                                       one JSON line each: name, home, description, schedule (read-only, from
                                       FLOW_SCHEDULES_CMD: the host's job system), steps, valid, last run
  flow new block NAME [--external WHO] [--check] [--record]   scaffold blocks/NAME (block.yaml, prompt.md, stubs)
  flow new workflow NAME BLOCK [BLOCK...]                      scaffold workflows/NAME.yaml as a straight chain

A block with `review_view: <script>` decides what its reviewer sees ({"out","data"} in, {"item","answer"} out) and
can skip the review when nothing in the answer needs one (empty output): review only the risky part of a batch.
A block with no tools (a pure judge) runs with a bare system prompt, no settings or project memory, in a scratch
folder: nothing but prompt.md and the item reaches the model.
A block with `driver: <script>` is done by that script for zero tokens: item data in on stdin, the answer out as
JSON, then the same checks and record as any answer. Exit 3 = "I can't handle this one": the item falls back to
the block's `external` owner. One script per block; the block boundary is the script boundary.
A block with `external: <who>` (e.g. chrome, human) is not run by a Claude session: the item waits in status
"external" until `flow done` or `flow fail` brings the result. The result goes through the block's format,
check and reviewer like any other answer. `external: worker` is the exception: the engine's own headless worker does it
(the block's prompt, tools and mcp), so a driver that declines falls back to an unattended agent, not a wait.
`mcp_tools: {server: [tool, ...]}` narrows an MCP server to those tools (default: the whole server).
`permission_mode: auto` runs the worker in Claude Code's auto mode instead of dontAsk (for hosts whose managed
settings ignore command-line allow rules: there the host's own policy and classifier decide).
`agent: <id>` names the OpenClaw agent that does the block when it runs on the OpenClaw gateway (required there).

Before add, tick and run, flow syncs the engine's and FLOW_HOME's git repos with GitHub (FLOW_SYNC=0: off).
Env: FLOW_HOME (default: ./flows or . of the folder you run it from, else this folder), FLOW_RUNS (item state, default FLOW_HOME/runs), FLOW_CLAUDE (command that
runs claude, default "claude"; setup.sh points it at the sandboxed wrapper), FLOW_TIMEOUT (seconds per turn),
FLOW_RECORD (folder: save every raw claude reply, to build test fixtures from real runs), FLOW_PARALLEL (items at once; default 2 per CPU core, max 32; 0 = no cap). Each worker turn gets FLOW_RUN
("<workflow>: <step>") so what it calls can say which run asked.
FLOW_ENGINE=openclaw runs every turn on OpenClaw and an OpenAI-compatible judge API instead (see "openclaw engine")
a block with `lane: <name>` runs one item at a time in that lane, oldest first; `lane_key: <expr>` over the
item's data makes one lane per value, e.g. one per device).

A route's `to` may be a list: the item forks, one child per branch, each with its own sessions.
`each:` children get the element as data.input and the batch's input as data.batch.
A step with `join: true` (no block) is the fan-in for the children of one fan-out or fork. Each child's result is
written into ONE merged item the moment it arrives: data.<join step> = {parts: [arrived children's data], items:
[their ids], missing: [siblings that got stuck]}. With `gate: true` the merge waits at the gate from the first
arrival and can be approved any time, with whatever has arrived; without a gate it moves on once no sibling can
still arrive. Nobody is too late: a child arriving after its merge was approved or moved on opens the next round
(ID.STEP-2, -3, ...), so you can stop whenever and continue from what is already done.
"""
import ast, fcntl, json, os, re, shlex, shutil, subprocess, sys, tempfile, threading, time, uuid

import yaml
import jsonschema

def _home():
    """Where the blocks and workflows live: FLOW_HOME if set, else ./flows or . when run from a project, else here."""
    if os.environ.get("FLOW_HOME"): return os.environ["FLOW_HOME"]
    for cand in (os.path.join(os.getcwd(), "flows"), os.getcwd()):
        if os.path.isdir(os.path.join(cand, "workflows")): return cand
    return os.path.dirname(os.path.realpath(__file__))
HOME = _home()
RUNS = os.environ.get("FLOW_RUNS") or os.path.join(HOME, "runs")
CLAUDE = shlex.split(os.environ.get("FLOW_CLAUDE", "claude"))
TIMEOUT = int(os.environ.get("FLOW_TIMEOUT", "1800"))
RECORD = os.environ.get("FLOW_RECORD")
# Items run in parallel. Default: two per CPU core, at most 32: each Claude session is a Node process, and an
# unlimited fan-out (577 items at once, 2026-10-19) drove a WSL box to load 180. FLOW_PARALLEL overrides; 0 = unlimited.
_env = os.environ.get("FLOW_PARALLEL")
PARALLEL = (int(_env) or 10**6) if _env else max(4, min(32, 2 * (os.cpu_count() or 2)))
REVIEW_SCHEMA = {"type": "object", "required": ["pass", "notes"],
                 "properties": {"pass": {"type": "boolean"}, "notes": {"type": "string"}}}
os.umask(0o027)   # state is readable by the sandbox group, writable only by the runner


class FinalFail(str):
    """A check verdict that no retry can change (a hard rule). The item stops at once."""


class ConfigError(Exception):
    """A workflow or block is broken. The item stops with the reason; the runner keeps going."""


# ---------- files ----------
def now(): return time.strftime("%Y-%m-%dT%H:%M:%S%z")

def read_yaml(p):
    with open(p) as f: return yaml.safe_load(f) or {}

def write_json(p, obj):   # atomic: a crash never leaves half a state file
    tmp = p + ".tmp"
    with open(tmp, "w") as f: json.dump(obj, f, indent=1)
    os.replace(tmp, p)

def event(item, ev, **detail):
    os.makedirs(RUNS, exist_ok=True)
    with open(os.path.join(RUNS, "events.jsonl"), "a") as f:
        f.write(json.dumps({"ts": now(), "item": item.get("id"), "workflow": item.get("workflow"),
                            "step": item.get("step"), "event": ev, **detail}) + "\n")

def flavor(wfname, name):
    """A named preset of item input, from FLOW_HOME/flavors.yaml: {workflow: {flavor: {...input}}}."""
    p = os.path.join(HOME, "flavors.yaml")
    if not os.path.exists(p): die("no flavors.yaml in %s" % HOME)
    with open(p) as f: fl = yaml.safe_load(f) or {}
    if name not in (fl.get(wfname) or {}): die("no flavor %r for workflow %s (have: %s)" % (name, wfname, ", ".join(fl.get(wfname) or [])))
    inp = fl[wfname][name]
    if not isinstance(inp, dict): die("flavor %s.%s must be a mapping" % (wfname, name))
    return dict(inp, flavor=name)


def workflow_file(name): return os.path.realpath(os.path.join(HOME, "workflows", name + ".yaml"))

def workflow(name):
    p = os.path.join(HOME, "workflows", name + ".yaml")
    if not os.path.exists(p): raise ConfigError("no workflow %r" % name)
    wf = read_yaml(p)
    wf.setdefault("name", name); wf.setdefault("max_attempts", 3); wf.setdefault("max_steps", 100)
    if not isinstance(wf.get("steps"), dict) or wf.get("start") not in wf["steps"]:
        raise ConfigError("workflow %r needs steps and a start step" % name)
    return wf

def repo_path(p):
    """A path in a profile or block key, relative to the workflow repo (the flows home); ~ is the running user's home."""
    return os.path.normpath(os.path.join(HOME, os.path.expanduser(str(p))))

def profile(name, blk):
    """A shared step profile, profiles/<name>.yaml: the defaults a block names with `use:`."""
    p = os.path.join(HOME, "profiles", str(name) + ".yaml")
    if not os.path.exists(p): raise ConfigError("block %r uses no profile %r (profiles/%s.yaml)" % (blk, name, name))
    prof = read_yaml(p)
    if not isinstance(prof, dict): raise ConfigError("profile %r must be a mapping" % name)
    if "use" in prof: raise ConfigError("profile %r names another profile; a profile cannot use one" % name)
    return prof

def resolve_context(ctx, name):
    """context: {prompt: file, dirs: [...]} -> absolute paths that exist, or a ConfigError."""
    if not isinstance(ctx, dict): raise ConfigError("block %r: context must be a mapping (prompt, dirs)" % name)
    dirs = ctx.get("dirs") or []
    if not isinstance(dirs, list): raise ConfigError("block %r: context.dirs must be a list" % name)
    out = {"prompt": None, "dirs": []}
    if ctx.get("prompt"):
        out["prompt"] = repo_path(ctx["prompt"])
        if not os.path.isfile(out["prompt"]): raise ConfigError("block %r: context prompt %s is missing" % (name, ctx["prompt"]))
    for d in dirs:
        out["dirs"].append(repo_path(d))
        if not os.path.isdir(out["dirs"][-1]): raise ConfigError("block %r: context dir %s is missing" % (name, d))
    return out

def block(name):
    d = os.path.join(HOME, "blocks", str(name))
    if not os.path.exists(os.path.join(d, "block.yaml")): raise ConfigError("no block %r" % name)
    b = read_yaml(os.path.join(d, "block.yaml"))
    if b.get("use"): b = dict(profile(b["use"], name), **b)   # keys written in the block override the profile, whole
    b["dir"] = d
    if b.get("context") is not None: b["context"] = resolve_context(b["context"], name)
    if b.get("done") is not None and not (isinstance(b["done"], str) and b["done"].strip()):
        raise ConfigError("block %r: done must be a command (a string)" % name)
    p = os.path.join(d, b.get("prompt", "prompt.md"))
    if not os.path.exists(p): raise ConfigError("block %r has no prompt file" % name)
    with open(p) as f: b["prompt_text"] = f.read()
    def _inc(m):                       # {{include path}}: splice a file in, path relative to the flows home
        q = os.path.join(HOME, m.group(1).strip())
        if not os.path.exists(q): raise ConfigError("block %r includes a missing file %s" % (name, m.group(1)))
        with open(q) as f: return f.read()
    b["prompt_text"] = re.sub(r"\{\{\s*include\s+([^}]+)\}\}", _inc, b["prompt_text"])
    if b.get("review"): b["review"] = re.sub(r"\{\{\s*include\s+([^}]+)\}\}", _inc, str(b["review"]))
    b.setdefault("output", {"type": "object"}); b.setdefault("tools", []); b.setdefault("external", None)
    try: jsonschema.Draft202012Validator.check_schema(b["output"])
    except jsonschema.SchemaError as e: raise ConfigError("block %r output is not a valid schema: %s" % (name, e.message))
    return b

def item_dir(wf, iid): return os.path.join(RUNS, wf, iid)

def run_items(wfname, root):
    """The run's own item plus every item it fanned out, at any depth: children carry their parent in group.id and keep
    their own ids (a person's slug), so an id prefix misses them (2026-12-07: a stuck fan-out exited 0, no alert)."""
    items = all_items(wfname); ids = {root}; grew = True
    while grew:
        grew = False
        for s in items:
            if s["id"] not in ids and (s["id"].startswith(root) or (s.get("group") or {}).get("id") in ids): ids.add(s["id"]); grew = True
    return [s for s in items if s["id"] in ids]


def all_items(wfname=None, bad=None):
    """Every readable item. Unreadable state files are listed in `bad`, never crash the runner."""
    out = []
    for wf in sorted(os.listdir(RUNS)) if os.path.isdir(RUNS) else []:
        if wfname and wf != wfname: continue
        d = os.path.join(RUNS, wf)
        if not os.path.isdir(d): continue
        for iid in sorted(os.listdir(d)):
            p = os.path.join(d, iid, "state.json")
            if not os.path.exists(p): continue
            try:
                with open(p) as f: out.append(json.load(f))
            except (ValueError, OSError):
                if bad is not None: bad.append("%s/%s" % (wf, iid))
    return out

def load(iid):
    """An item by id, or by WORKFLOW/ID when the same id exists in more than one workflow."""
    wf = None
    if "/" in iid: wf, iid = iid.split("/", 1)
    hits = [st for st in all_items(wf) if st["id"] == iid]
    if not hits: die("no item %s" % (wf + "/" + iid if wf else iid))
    if len(hits) > 1: die("item %s exists in %s; say which: %s" % (iid, ", ".join(h["workflow"] for h in hits),
                                                                  " or ".join("%s/%s" % (h["workflow"], iid) for h in hits)))
    return hits[0]

def save(st): write_json(os.path.join(item_dir(st["workflow"], st["id"]), "state.json"), st)

def die(msg, code=2):
    print(json.dumps({"error": msg})); sys.exit(code)


# ---------- conditions: a safe little expression language over the data ----------
class Missing:
    """What a missing field reads as, however deep: equal to None, false, empty. So `out.a.b == "y"` is just False."""
    def __getattr__(self, k): return self
    def __getitem__(self, k): return self
    def __eq__(self, o): return o is None or isinstance(o, Missing)
    def __ne__(self, o): return not self.__eq__(o)
    def __hash__(self): return 0
    def __bool__(self): return False
    def __len__(self): return 0
    def __iter__(self): return iter(())
    def __contains__(self, x): return False
MISSING = Missing()

class Obj(dict):
    """dict with dot access; a missing field reads as MISSING."""
    def __getattr__(self, k): return wrap(self[k]) if k in self else MISSING
    def __getitem__(self, k): return dict.__getitem__(self, k) if k in self else MISSING

def wrap(v):
    if v is None: return MISSING
    if isinstance(v, dict): return Obj({k: wrap(x) for k, x in v.items()})
    if isinstance(v, list): return [wrap(x) for x in v]
    return v

ALLOWED = (ast.Expression, ast.BoolOp, ast.And, ast.Or, ast.UnaryOp, ast.Not, ast.Compare, ast.Eq, ast.NotEq,
           ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn, ast.Is, ast.IsNot, ast.Name, ast.Load,
           ast.Attribute, ast.Subscript, ast.Constant, ast.List, ast.Tuple, ast.Call)

def parse_cond(expr):
    try: tree = ast.parse(str(expr), mode="eval")
    except SyntaxError as e: raise ValueError("not a valid expression: %s" % e.msg)
    for n in ast.walk(tree):
        if not isinstance(n, ALLOWED): raise ValueError("not allowed in a condition: %s" % type(n).__name__)
        if isinstance(n, ast.Call) and not (isinstance(n.func, ast.Name) and n.func.id == "len"):
            raise ValueError("only len() may be called in a condition")
        if isinstance(n, ast.Attribute) and n.attr.startswith("_"): raise ValueError("no private fields")
        if isinstance(n, ast.Name) and n.id not in ("out", "data", "len", "True", "False", "None"):
            raise ValueError("unknown name %s (use out or data)" % n.id)
    return compile(tree, "<when>", "eval")

def evaluate(expr, out, data):
    return eval(parse_cond(expr), {"__builtins__": {}, "len": len}, {"out": wrap(out), "data": wrap(data)})


# ---------- claude ----------
def record(cmd, p, msg=""):
    if not RECORD: return
    os.makedirs(RECORD, exist_ok=True)
    with open(os.path.join(RECORD, "%d-%s.json" % (time.time() * 1000, uuid.uuid4().hex[:6])), "w") as f:
        json.dump({"argv": cmd[len(CLAUDE):], "returncode": p.returncode, "stdout": p.stdout, "stderr": p.stderr}, f, indent=1)

def parse_reply(stdout, returncode, stderr, schema):
    """Turn claude's raw JSON reply into (output, reason, session_id, cost). Pure, so fixtures can test it."""
    try: d = json.loads(stdout)
    except ValueError: return None, "claude gave no JSON (exit %s): %s" % (returncode, (stderr or stdout or "")[-400:]), None, None
    if not isinstance(d, dict): return None, "claude gave an unexpected reply", None, None
    sid, cost = d.get("session_id"), d.get("total_cost_usd")
    if d.get("is_error") or (d.get("subtype") or "success") != "success":
        return None, "claude error: %s" % (d.get("result") or d.get("subtype")), sid, cost
    out = d.get("structured_output")
    if out is None:
        txt = (d.get("result") or "").strip()
        if txt.startswith("```"): txt = txt.strip("`").split("\n", 1)[-1].strip()
        try: out = json.loads(txt)
        except ValueError: return None, "the answer was not JSON in the required format", sid, cost
    try: jsonschema.validate(out, schema)
    except jsonschema.ValidationError as e: return None, "the answer broke the required format: %s" % e.message, sid, cost
    return out, None, sid, cost

BARE_SYSTEM = "You are a careful judge. Read the instructions and the item, then answer only with JSON that matches the required format."
LAST_SECONDS = 0.0
LAST_TOKENS = {}                      # the last call's usage: in (fresh input), cached (read from cache), out

def usage_of(stdout):
    """Token counts from claude's JSON reply; {} when there are none."""
    try: u = json.loads(stdout).get("usage") or {}
    except (ValueError, AttributeError): return {}
    return {"in": (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0),
            "cached": u.get("cache_read_input_tokens") or 0, "out": u.get("output_tokens") or 0}

def claude(msg, schema, session, resume, tools=(), mcp=None, model=None, cwd=None, mcp_tools=None, mode=None, context=None, run=None, agent=None, workflow=None):
    """One headless turn on the engine FLOW_ENGINE names (claude_cli's contract, documented there). workflow: the name of the
    workflow it is for; a judge call can carry its file's path (FLOW_JUDGE_HEADERS)."""
    if ENGINE == "openclaw":   # same contract, other engine (Reza 2026-12-21: Claude ends Jan 2)
        if not tools and not mcp: return judge_call(msg, schema, session, resume, model, workflow)
        if gateway_serves(tools, mcp): return gateway_turn(msg, schema, session, resume, model, context, run, agent)
        return openclaw_turn(msg, schema, session, resume, tools, mcp, model, cwd, mcp_tools, context, run)
    return claude_cli(msg, schema, session, resume, tools, mcp, model, cwd, mcp_tools, mode, context, run)

def claude_cli(msg, schema, session, resume, tools=(), mcp=None, model=None, cwd=None, mcp_tools=None, mode=None, context=None, run=None):
    """One headless Claude Code turn. run: "<workflow>: <step>", handed to the turn as FLOW_RUN so whatever it calls can name it
    (an approval card's title, Reza 2026-12-18: headless runs otherwise name no one). Returns (output_or_None, reason_or_None, session_id, cost). mcp_tools ({server: [tool, ...]})
    narrows a server to the named tools; a server it does not name is allowed whole. mode: the block's permission_mode
    (default dontAsk: only the allowed tools run); "auto" lets Claude Code's own classifier and the host's managed
    policy decide, for hosts whose managed settings ignore command-line allow rules."""
    # The message goes on stdin, not argv: Linux caps one argument at 128 KB, and an item can be bigger (Reza 2026-12-04)
    cmd = CLAUDE + ["-p", "--output-format", "json", "--json-schema", json.dumps(schema),
                    "--permission-mode", mode or "dontAsk", "--strict-mcp-config", "--tools", ",".join(tools)]
    allowed = list(tools) + [n for s in (mcp or {}) for n in
                             (["mcp__%s__%s" % (s, t) for t in (mcp_tools or {})[s]] if s in (mcp_tools or {}) else ["mcp__%s" % s])]
    if allowed: cmd += ["--allowedTools", ",".join(allowed)]
    if mcp: cmd += ["--mcp-config", json.dumps({"mcpServers": mcp})]
    if model: cmd += ["--model", model]
    if context and context.get("prompt"): cmd += ["--append-system-prompt-file", context["prompt"]]   # profile context
    for d in (context or {}).get("dirs") or (): cmd += ["--add-dir", d]
    if not tools and not mcp:        # a pure judge: no settings, hooks, project memory or tool preamble, and a bare
        cmd += ["--setting-sources", "", "--system-prompt", BARE_SYSTEM]; cwd = tempfile.gettempdir()   # system prompt
    cmd += ["--resume", session] if resume else ["--session-id", session]
    global LAST_SECONDS, LAST_TOKENS; t0 = time.time(); LAST_TOKENS = {}
    try:
        env = dict(os.environ, FLOW_RUN=run) if run else None
        p = subprocess.run(cmd, cwd=cwd, input=msg, capture_output=True, text=True, timeout=TIMEOUT, env=env)
    except subprocess.TimeoutExpired:
        LAST_SECONDS = round(time.time() - t0, 2); return None, "the session timed out after %ss" % TIMEOUT, None, None
    except OSError as e:
        LAST_SECONDS = round(time.time() - t0, 2); return None, "could not start claude: %s" % e, None, None
    LAST_SECONDS = round(time.time() - t0, 2)   # wall time of this call, logged on the work/review event
    LAST_TOKENS = usage_of(p.stdout)
    record(cmd, p, msg)
    return parse_reply(p.stdout, p.returncode, p.stderr, schema)

def session_lost(reason):
    r = (reason or "").lower()
    return "no conversation found" in r or "session not found" in r


# ---------- openclaw engine (FLOW_ENGINE=openclaw) ----------
# The same one-turn contract as claude() on two backends (Reza 2026-12-21, OpenClaw migration Phase 3):
# - a pure judge (no tools, no mcp) is one chat-completions call (OpenAI-compatible, OpenRouter by default) with a
#   json_schema response format. The API is stateless, so flow keeps each judge session's messages itself
#   (RUNS/.judges/<session>.json) and replays them on resume, the standard chat-history pattern.
# - a tool worker is one embedded OpenClaw turn (`openclaw agent --local --session-id`) on its own state home
#   (RUNS/.openclaw/<session>, OPENCLAW_STATE_DIR) and a config pinned for this block (OPENCLAW_CONFIG_PATH): the base
#   config FLOW_OPENCLAW_CONFIG (providers, MCP servers, headers) narrowed to the block's tools and servers. OpenClaw
#   keeps the session there, so a resume is a real resume. No raw shell: a block asking for Bash is refused until a
#   sandboxed runner exists (plan Phase 0).
# - a tool worker that needs no built-in tool and only MCP servers the running gateway serves (FLOW_OPENCLAW_GATEWAY_SERVERS,
#   default box) is one HTTP call to that gateway's OpenAI-compatible endpoint instead (FLOW_OPENCLAW_GATEWAY,
#   OPENCLAW_GATEWAY_TOKEN), as the agent the block names (`agent:`): no process of its own (an embedded turn costs 0.5-0.75 GB; Reza 2026-12-21).
# Env: FLOW_ENGINE, FLOW_OPENCLAW (command), FLOW_OPENCLAW_CONFIG, FLOW_MODELS (JSON: block model name -> provider/model;
# "default" for blocks that name none), FLOW_JUDGE_URL, FLOW_JUDGE_KEY_ENV (env var holding the key, default
# OPENROUTER_API_KEY), FLOW_JUDGE_EXTRA (JSON merged into every judge request, e.g. provider routing), FLOW_JUDGE_HEADERS (JSON
# of HTTP headers sent with every judge request, e.g. the caller's name for a gateway that holds the key; ${FLOW_WORKFLOW} in a
# value becomes the full path of the running workflow's file), FLOW_RETRY_WAITS
# (seconds before each repeat of a temporarily refused call, default 5,15,45,90).
ENGINE = os.environ.get("FLOW_ENGINE", "claude")
OPENCLAW = shlex.split(os.environ.get("FLOW_OPENCLAW", "openclaw"))
JUDGE_URL = os.environ.get("FLOW_JUDGE_URL", "https://openrouter.ai/api/v1/chat/completions")
# Claude Code tool names in block files -> OpenClaw tool ids. Bash maps to nothing on purpose (refused below).
# What OpenClaw's `coding` profile offers besides MCP servers (docs gateway/config-tools/tool-policy, 2026.12.16).
CODING_EXTRAS = ["ls", "read", "write", "edit", "apply_patch", "group:runtime", "group:web", "group:sessions", "group:github",
                 "group:memory", "group:agents", "group:media", "cron", "gateway", "theme"]
TOOL_MAP = {"Read": ["read", "ls"], "Glob": ["ls"], "Grep": ["read", "ls"], "Write": ["write"], "Edit": ["edit"]}

def model_id(model):
    """A block's model name (opus, sonnet, haiku or a full provider/model id) -> provider/model, via FLOW_MODELS."""
    m = json.loads(os.environ.get("FLOW_MODELS") or "{}")
    if model and model not in m and "/" not in model: model = None   # a name the map does not know (an old engine's
    return m.get(model or "default") or model or m.get("default")    # model id, e.g. claude-fable-5-2) runs on the default

def schema_note(schema):
    return "\n\nAnswer only with one JSON object that matches this JSON schema, no other text:\n" + compact(schema)

def parse_json_text(txt, schema):
    txt = (txt or "").strip()
    if txt.startswith("```"): txt = txt.strip("`").split("\n", 1)[-1].strip()
    try: out = json.loads(txt)
    except ValueError:
        i, j = txt.find("{"), txt.rfind("}")   # a model may wrap the object in a sentence
        try: out = json.loads(txt[i:j + 1]) if 0 <= i < j else None
        except ValueError: out = None
        if out is None: return None, "the answer was not JSON in the required format"
    try: jsonschema.validate(out, schema)
    except jsonschema.ValidationError as e: return None, "the answer broke the required format: %s" % e.message
    return out, None

# A refusal that passes by itself is waited out here (exponential backoff), so it never costs one of the item's tries: the
# mail runs of Dec 22 lost all three in one second to OpenRouter's "in-flight requests" 402 (Reza 2026-12-22).
RETRY_WAITS = [float(x) for x in (os.environ.get("FLOW_RETRY_WAITS") or "5,15,45,90").split(",")]

def passing(code, text, stateless):
    """Will the same request work later? stateless: a repeat has no side effects (a judge). An agent turn is repeated only
    when it was refused before it started, never after an error that may have come halfway through its tool calls."""
    if code in (429, 503): return True
    return stateless and (code in (408, 500, 502, 504, 529) or (code == 402 and "in_flight" in text))

def post_chat(url, body, headers, what, t0, stateless=False):
    """POST one chat-completions request. Returns (answer text, usage, error); sets LAST_SECONDS and LAST_TOKENS."""
    import urllib.request, urllib.error
    global LAST_SECONDS, LAST_TOKENS
    if not url.startswith(("https://", "http://")): return None, {}, "%s URL must be http(s): %s" % (what, url)
    req = urllib.request.Request(url, json.dumps(body).encode(), dict({"Content-Type": "application/json"}, **headers))   # noqa: S310 (scheme checked above)
    d = {}
    for wait in RETRY_WAITS + [None]:
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r: d = json.loads(r.read())   # noqa: S310
            break
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", "replace"); again = passing(e.code, text, stateless)
            err = "%s error %s: %s" % (what, e.code, text[:300])
        except (OSError, ValueError) as e:
            again = isinstance(getattr(e, "reason", None), ConnectionRefusedError)   # nobody listening: a restart
            err = "%s unreachable: %s" % (what, e)
        LAST_SECONDS = round(time.time() - t0, 2)
        if not again or wait is None: return None, {}, err
        time.sleep(wait)
    LAST_SECONDS = round(time.time() - t0, 2)
    u = d.get("usage") or {}
    cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
    LAST_TOKENS = {"in": (u.get("prompt_tokens") or 0) - cached, "cached": cached, "out": u.get("completion_tokens") or 0}
    try: return d["choices"][0]["message"]["content"], u, None
    except (KeyError, IndexError, TypeError): return None, u, "%s gave no answer: %s" % (what, compact(d)[:300])

def gateway_serves(tools, mcp):
    """A worker the running OpenClaw gateway can do as a plain HTTP call (no process of its own, Reza 2026-12-21: each
    embedded turn cost 0.5-0.75 GB): no built-in tools, and only MCP servers the gateway itself serves."""
    if not os.environ.get("FLOW_OPENCLAW_GATEWAY") or tools: return False
    served = set((os.environ.get("FLOW_OPENCLAW_GATEWAY_SERVERS") or "box").split(","))
    return bool(mcp) and set(mcp) <= served

def gateway_turn(msg, schema, session, resume, model, context, run, agent=None):
    """One agent turn on the running OpenClaw gateway's OpenAI-compatible endpoint (FLOW_OPENCLAW_GATEWAY), as the
    OpenClaw agent the block names (`agent:`). The gateway keeps the session (x-openclaw-session-key), so a
    resume is a real resume; flow keeps a marker per session to know one exists. Returns claude()'s 4-tuple."""
    global LAST_TOKENS; t0 = time.time(); LAST_TOKENS = {}
    if not agent: return None, "this block runs on an OpenClaw agent but names none: add `agent: <id>` to its block.yaml", None, None
    mark = os.path.join(RUNS, ".gateway", session)
    if resume and not os.path.exists(mark): return None, "session not found: %s" % session, None, None
    if not resume and context and context.get("prompt"):
        with open(context["prompt"]) as f: msg = f.read().rstrip() + "\n\n" + msg
    slug = re.sub(r"[^a-z0-9]+", "-", (run or "").lower()).strip("-")[:60]
    headers = {"Authorization": "Bearer " + (os.environ.get("OPENCLAW_GATEWAY_TOKEN") or ""),
               "x-openclaw-session-key": "flow-%s-%s" % (slug or "run", session)}   # the run named in the key, for approval cards
    if model_id(model): headers["x-openclaw-model"] = model_id(model)
    body = {"model": "openclaw/" + agent, "messages": [{"role": "user", "content": msg + schema_note(schema)}]}
    txt, u, err = post_chat(os.environ["FLOW_OPENCLAW_GATEWAY"], body, headers, "OpenClaw gateway", t0)
    if err: return None, err, session, None
    os.makedirs(os.path.dirname(mark), exist_ok=True)
    with open(mark, "w") as f: f.write(headers["x-openclaw-session-key"])
    out, reason = parse_json_text(txt, schema)
    return out, reason, session, u.get("cost")

def judge_call(msg, schema, session, resume, model, workflow=None):
    """One stateless chat-completions turn; history replayed from RUNS/.judges. Returns claude()'s 4-tuple."""
    global LAST_TOKENS; t0 = time.time(); LAST_TOKENS = {}
    hist = os.path.join(RUNS, ".judges", session + ".json")
    if resume:
        try:
            with open(hist) as f: msgs = json.load(f)
        except (OSError, ValueError): return None, "session not found: %s" % session, None, None
    else: msgs = [{"role": "system", "content": BARE_SYSTEM}]
    msgs = msgs + [{"role": "user", "content": msg + schema_note(schema)}]
    mid = (model_id(model) or "").split("/", 1)[-1] if (model_id(model) or "").startswith("openrouter/") else model_id(model)
    body = dict({"model": mid, "messages": msgs, "usage": {"include": True},
                 "response_format": {"type": "json_schema", "json_schema": {"name": "answer", "schema": schema}}},
                **json.loads(os.environ.get("FLOW_JUDGE_EXTRA") or "{}"))
    key = os.environ.get(os.environ.get("FLOW_JUDGE_KEY_ENV") or "OPENROUTER_API_KEY") or ""
    path = workflow_file(workflow) if workflow else ""
    named = {k: v.replace("${FLOW_WORKFLOW}", path) for k, v in json.loads(os.environ.get("FLOW_JUDGE_HEADERS") or "{}").items()}
    headers = dict({"Authorization": "Bearer " + key} if key else {}, **named)
    txt, u, err = post_chat(JUDGE_URL, body, headers, "judge API", t0, stateless=True)
    if err: return None, err, session, u.get("cost")
    os.makedirs(os.path.dirname(hist), exist_ok=True)
    write_json(hist, msgs + [{"role": "assistant", "content": txt}])
    out, reason = parse_json_text(txt, schema)
    return out, reason, session, u.get("cost")

def openclaw_config(tools, mcp, mcp_tools, cwd):
    """The base config narrowed to one block: only its tools, only its MCP servers (and only their named tools)."""
    with open(os.environ["FLOW_OPENCLAW_CONFIG"]) as f: cfg = json.load(f)
    base = (cfg.get("mcp") or {}).get("servers") or {}
    servers = {}
    for name, spec in (mcp or {}).items():
        if name in base: s = dict(base[name])
        elif spec.get("command"): s = {k: spec[k] for k in ("command", "args", "env") if k in spec}
        else: s = {"url": spec["url"], "transport": "streamable-http", **({"headers": spec["headers"]} if spec.get("headers") else {})}
        if name in (mcp_tools or {}): s["toolFilter"] = {"include": list(mcp_tools[name])}
        servers[name] = s
    cfg["mcp"] = {"servers": servers}
    # OpenClaw's `coding` profile is the one that carries configured MCP servers (bundle-mcp); an explicit allow-list
    # drops them (measured 2026-12-21). So: that profile, minus every built-in the block did not ask for.
    keep = {t for name in tools or () for t in TOOL_MAP.get(name, [])}
    pol = cfg.setdefault("tools", {}); pol["profile"] = "coding"
    pol["deny"] = list(pol.get("deny") or []) + [t for t in CODING_EXTRAS if t not in keep] + (["bundle-mcp"] if not servers else [])
    d = cfg.setdefault("agents", {}).setdefault("defaults", {}); d["workspace"] = cwd
    return cfg

def openclaw_turn(msg, schema, session, resume, tools, mcp, model, cwd, mcp_tools, context, run):
    """One embedded OpenClaw turn for a tool worker. Returns claude()'s 4-tuple."""
    global LAST_SECONDS, LAST_TOKENS; t0 = time.time(); LAST_TOKENS = {}
    if "Bash" in (tools or ()):
        return None, "this block needs a shell (Bash); the openclaw engine gives workers none until a sandboxed runner exists", None, None
    sdir = os.path.join(RUNS, ".openclaw", session)
    if resume and not os.path.isdir(sdir): return None, "session not found: %s" % session, None, None
    os.makedirs(sdir, mode=0o700, exist_ok=True)
    cwd = cwd or sdir
    cfg_path = os.path.join(sdir, "openclaw.json"); write_json(cfg_path, openclaw_config(tools, mcp, mcp_tools, cwd))
    if not resume and context and context.get("prompt"):
        with open(context["prompt"]) as f: msg = f.read().rstrip() + "\n\n" + msg
    cmd = OPENCLAW + ["agent", "--local", "--json", "--session-id", session, "--timeout", str(TIMEOUT), "--message-file", "-"]
    if model_id(model): cmd += ["--model", model_id(model)]
    env = dict(os.environ, OPENCLAW_STATE_DIR=sdir, OPENCLAW_CONFIG_PATH=cfg_path, FLOW_RUN=run or "")
    try: p = subprocess.run(cmd, cwd=cwd, input=msg + schema_note(schema), capture_output=True, text=True, timeout=TIMEOUT + 60, env=env)
    except subprocess.TimeoutExpired:
        LAST_SECONDS = round(time.time() - t0, 2); return None, "the session timed out after %ss" % TIMEOUT, session, None
    except OSError as e:
        LAST_SECONDS = round(time.time() - t0, 2); return None, "could not start openclaw: %s" % e, None, None
    LAST_SECONDS = round(time.time() - t0, 2)
    record(cmd, p, msg)
    return parse_openclaw(p.stdout, p.returncode, p.stderr, schema, session)

def parse_openclaw(stdout, returncode, stderr, schema, session):
    """`openclaw agent --local --json` output -> claude()'s 4-tuple. Pure, so fixtures can test it."""
    global LAST_TOKENS
    try: d = json.loads(stdout)
    except ValueError: return None, "openclaw gave no JSON (exit %s): %s" % (returncode, (stderr or stdout or "")[-400:]), session, None
    if not isinstance(d, dict): return None, "openclaw gave an unexpected reply", session, None
    meta = (d.get("meta") or {}).get("agentMeta") or {}
    u = meta.get("usage") or {}
    cost = (u.get("cost") or {}).get("total")
    LAST_TOKENS = {"in": u.get("input") or 0, "cached": u.get("cacheRead") or 0, "out": u.get("output") or 0} if u else {}
    if d.get("ok") is False or d.get("error") or returncode:
        e = d.get("error") or {}
        return None, "openclaw error: %s" % ((e.get("message") if isinstance(e, dict) else e) or "exit %s" % returncode), session, cost
    txt = "\n".join(p.get("text") or "" for p in d.get("payloads") or [] if isinstance(p, dict)).strip()
    out, reason = parse_json_text(txt, schema)
    return out, reason, session, cost


# ---------- one step ----------
def run_check(b, out, st, cwd):
    if not b.get("check"): return None
    path = os.path.join(b["dir"], b["check"])
    if not os.path.exists(path): raise ConfigError("check script %s is missing" % b["check"])
    argv = [sys.executable, path] if path.endswith(".py") else [path]
    try:
        p = subprocess.run(argv, input=json.dumps({"out": out, "data": st["data"]}), capture_output=True,
                           text=True, cwd=cwd, timeout=300)
    except subprocess.TimeoutExpired: return "check failed: the check timed out"
    except OSError as e: raise ConfigError("check script could not run: %s" % e)
    if p.returncode == 0: return None
    reason = "check failed: " + (p.stdout.strip() or p.stderr.strip()[-400:] or "no reason given")
    return FinalFail(reason) if p.returncode == 2 else reason   # exit 2: nothing a retry could fix

def run_done(b, out, st, cwd):
    """A block's done command (Stop-hook style) runs after the step's answer passes its format and check: in the
    workflow repo, the answer and data on stdin, FLOW_WORK = the item's work folder. Nonzero = the step is not done;
    its output is the reason the worker is told, and the step retries like any failed check."""
    if not b.get("done"): return None
    argv = shlex.split(b["done"])
    if not os.path.isabs(argv[0]) and os.path.exists(repo_path(argv[0])): argv[0] = repo_path(argv[0])
    try:
        p = subprocess.run(argv, input=json.dumps({"out": out, "data": st["data"], "work": cwd}), capture_output=True,
                           text=True, cwd=HOME, timeout=TIMEOUT, env=dict(os.environ, FLOW_WORK=cwd))
    except subprocess.TimeoutExpired: event(st, "done_check", ok=False); return "not done: the done check timed out"
    except OSError as e: raise ConfigError("done command could not run: %s" % e) from e
    event(st, "done_check", ok=p.returncode == 0, code=p.returncode)
    if p.returncode == 0: return None
    return "not done: " + (p.stdout.strip()[-400:] or p.stderr.strip()[-400:] or "the done check exited %d" % p.returncode)

def run_record(b, out, st, cwd):
    """A block's record script runs after a step passes, before routing. It is how a workflow writes facts
    (a sent message, a decision) to its own store without relying on an agent to remember. A failure stops the item."""
    if not b.get("record"): return None
    path = os.path.join(b["dir"], b["record"])
    if not os.path.exists(path): raise ConfigError("record script %s is missing" % b["record"])
    argv = [sys.executable, path] if path.endswith(".py") else [path]
    try:
        p = subprocess.run(argv, input=json.dumps({"out": out, "data": st["data"], "item": st["id"],
                           "workflow": st["workflow"], "step": st["step"]}), capture_output=True, text=True, cwd=cwd, timeout=300)
    except (subprocess.TimeoutExpired, OSError) as e: return "record failed: %s" % e
    event(st, "record", ok=p.returncode == 0, output=p.stdout.strip()[-400:])
    return None if p.returncode == 0 else "record failed: " + (p.stdout.strip() or p.stderr.strip()[-400:] or "no reason given")

def review_view(b, out, st, cwd):
    """A block's review_view script picks what the reviewer sees: {"out", "data"} in, {"item", "answer"} out.
    An empty answer ({} or null) means nothing here needs a review, and the review is skipped. Returns (view, reason)."""
    path = os.path.join(b["dir"], b["review_view"])
    if not os.path.exists(path): raise ConfigError("review_view script %s is missing" % b["review_view"])
    argv = [sys.executable, path] if path.endswith(".py") else [path]
    try:
        p = subprocess.run(argv, input=json.dumps({"out": out, "data": st["data"]}), capture_output=True, text=True, cwd=cwd, timeout=300)
    except (subprocess.TimeoutExpired, OSError) as e: return None, "review_view failed: %s" % e
    if p.returncode != 0: return None, "review_view failed: " + (p.stderr.strip()[-400:] or p.stdout.strip()[-400:] or "no reason given")
    try: return json.loads(p.stdout or "null") or None, None
    except ValueError: return None, "review_view gave no JSON: %s" % p.stdout[-300:]

def compact(obj): return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))   # prompts: no whitespace tokens

def review(b, out, st, cwd):
    if not b.get("review"): return None
    if b.get("review_when") and not evaluate(b["review_when"], out, st["data"]): return None   # not worth a reviewer
    item, answer = st["data"], out
    if b.get("review_view"):   # the block narrows the review to what matters, or skips it when nothing does
        view, err = review_view(b, out, st, cwd)
        if err: return err
        if not view: event(st, "review_skipped"); return None
        item, answer = view.get("item", item), view.get("answer", answer)
    msg = ("You are reviewing another agent's work. You did not do it. Judge it only against the rubric.\n\n"
           "## Rubric\n%s\n\n## The item\n%s\n\n## The answer to review\n%s\n\n"
           "Return pass (true or false) and notes. If it fails, the notes must list EVERY problem in the answer, not only the "
           "first, each with exactly what to fix: the worker gets one retry per review, so a problem left unnamed now "
           "costs a whole retry later."
           % (b["review"], compact(item), compact(answer)))
    sid = str(uuid.uuid4())    # always a fresh session: the reviewer never shares history with the worker
    verdict, err, _, cost = claude(msg, REVIEW_SCHEMA, sid, False, model=b.get("review_model"), cwd=cwd, workflow=st["workflow"])
    try: os.remove(os.path.join(RUNS, ".judges", sid + ".json"))   # a review never resumes; keep no copy
    except OSError: pass
    event(st, "review", session=sid, passed=bool(verdict and verdict["pass"]), cost=cost, seconds=LAST_SECONDS, tokens=LAST_TOKENS, error=err)
    if err or not verdict: return "the reviewer could not answer: " + (err or "no verdict")
    return None if verdict["pass"] else "reviewer: " + verdict["notes"]

def worker_msg(b, st, resuming):
    data = compact(st["data"])
    fb = st.get("feedback")
    if not resuming:
        m = "%s\n\n## The item\n%s\n" % (b["prompt_text"], data)
        if fb: m += "\n## Note\n%s\n" % fb
        return m + "\nAnswer only with the structured output."
    return ("%s\n\n## The item now\n%s\n\nAnswer again with the structured output."
            % (fb or "This item is back at your step.", data))

def stop(st, reason):
    st.update(status="stuck", reason=reason); event(st, "stuck", reason=reason); save(st)
    nudge_join(st)   # a stuck sibling must not leave the rest of its group waiting at a join

def step_of(wf, st):
    step = wf["steps"].get(st["step"])
    if step is None: raise ConfigError("step %r is not in the workflow" % st["step"])
    b = block(step.get("block"))
    if step.get("model"): b["model"] = step["model"]     # a step may pin the model (the same block as haiku and as opus)
    cwd = os.path.join(item_dir(st["workflow"], st["id"]), "work")
    os.makedirs(cwd, exist_ok=True)
    try: os.chmod(cwd, 0o2770)
    except OSError: pass
    return step, b, cwd

def judge(wf, st, step, b, cwd, out, reason):
    """Shared tail of every step: check, review, then retry / stuck / gate / route."""
    if reason is None: reason = run_check(b, out, st, cwd)
    if reason is None: reason = run_done(b, out, st, cwd)
    if reason is None: reason = review(b, out, st, cwd)
    if reason:
        st["attempt"] += 1; st["reason"] = reason
        st["feedback"] = "Your last answer failed. %s. Fix that." % reason
        if isinstance(reason, FinalFail): return stop(st, "stopped by a hard rule: " + reason)
        if b.get("once"): return stop(st, "a run-once step failed, so it is not retried on its own: " + reason)
        if st["attempt"] >= wf["max_attempts"]: return stop(st, reason)
        st["status"] = "ready"; event(st, "retry", reason=reason); save(st); return
    st["data"][st["step"]] = out; st["feedback"] = None; st["reason"] = None
    rec = run_record(b, out, st, cwd)
    if rec: save(st); return stop(st, rec)   # the fact was not written down: never route on as if it were
    if step.get("gate"):
        st["status"] = "waiting"; event(st, "gate"); save(st); return
    route(wf, st, out)

def run_driver(b, st, cwd):
    """A script that does the step for zero tokens. Gets the item's data on stdin, answers JSON on stdout.
    Returns (out, reason, handled): exit 0 = answer; exit 3 = can't handle this one, fall back to external;
    anything else = a failure counted like a worker's."""
    path = os.path.join(b["dir"], b["driver"])
    if not os.path.exists(path): raise ConfigError("driver script %s is missing" % b["driver"])
    argv = [sys.executable, path] if path.endswith(".py") else [path]
    global LAST_SECONDS; t0 = time.time()
    try:
        p = subprocess.run(argv, input=json.dumps({"data": st["data"], "item": st["id"], "workflow": st["workflow"], "step": st["step"],
                                                   "feedback": st.get("feedback")}), capture_output=True, text=True, cwd=cwd, timeout=TIMEOUT)
    except subprocess.TimeoutExpired: LAST_SECONDS = round(time.time() - t0, 2); return None, "the driver timed out after %ss" % TIMEOUT, True
    except OSError as e: raise ConfigError("driver script could not run: %s" % e)
    LAST_SECONDS = round(time.time() - t0, 2)
    if p.returncode == 3: return None, (p.stdout.strip() or p.stderr.strip()[-400:] or "driver declined"), False
    if p.returncode != 0: return None, "driver failed (exit %d): %s" % (p.returncode, (p.stderr.strip() or p.stdout.strip())[-400:]), True
    try: out = json.loads(p.stdout)
    except ValueError: return None, "driver gave no JSON: %s" % p.stdout[-300:], True
    try: jsonschema.validate(out, b["output"])
    except jsonschema.ValidationError as e: return None, "the driver's answer broke the required format: %s" % e.message, True
    return out, None, True

def run_step(wf, st):
    step = wf["steps"].get(st["step"]) or {}
    if step.get("join") and st.get("group"):   # a child put here by jump arrives like any other
        return try_join(wf, st)
    if step.get("join"):   # the merged item of a fan-in: its answer is the merge itself
        out = st["data"].get(st["step"], {})
        if step.get("gate"):
            st["status"] = "waiting"; event(st, "gate"); save(st); return
        return route(wf, st, out)
    step, b, cwd = step_of(wf, st)
    if b.get("driver"):   # a script does it; if it declines, the step falls through to its external owner
        st["status"] = "running"; save(st)
        out, reason, handled = run_driver(b, st, cwd)
        if handled:
            event(st, "driver", ok=reason is None, seconds=LAST_SECONDS, reason=reason)
            return judge(wf, st, step, b, cwd, out, reason)
        event(st, "driver_declined", reason=reason)
        if not b["external"]: return judge(wf, st, step, b, cwd, None, "driver declined and the block has no external owner: " + reason)
    if b["external"] and b["external"] != "worker":   # external: worker = the engine's own headless worker (unattended)   # someone outside the engine does this step; flow done / flow fail bring the result
        st["status"] = "external"; event(st, "external", who=b["external"], feedback=st.get("feedback")); save(st); return
    st["status"] = "running"; save(st)
    sid = st["sessions"].get(st["step"])
    resuming = sid is not None
    run = lambda s, r: claude(worker_msg(b, st, r), b["output"], s, r, b["tools"], b.get("mcp"), b.get("model"), cwd, b.get("mcp_tools"), b.get("permission_mode"),
                             b.get("context"), "%s: %s" % (st["workflow"], st["step"]), b.get("agent"), st["workflow"])
    out, reason, got, cost = run(sid or str(uuid.uuid4()), resuming)
    if resuming and session_lost(reason):   # the session file is gone: start this step over in a fresh one
        event(st, "session_lost", session=sid); del st["sessions"][st["step"]]; resuming = False
        out, reason, got, cost = run(str(uuid.uuid4()), False)
    if got: st["sessions"][st["step"]] = got   # a lost one is caught by session_lost on the next resume
    event(st, "work", session=got, resumed=resuming, attempt=st["attempt"], ok=reason is None, cost=cost, seconds=LAST_SECONDS, tokens=LAST_TOKENS, model=b.get("model"), reason=reason)
    judge(wf, st, step, b, cwd, out, reason)

def external_result(wf, st, out):
    step, b, cwd = step_of(wf, st)
    try: jsonschema.validate(out, b["output"]); reason = None
    except jsonschema.ValidationError as e: reason = "the result broke the required format: %s" % e.message
    event(st, "done", who=b["external"], ok=reason is None, reason=reason)
    judge(wf, st, step, b, cwd, out, reason)

def route(wf, st, out):
    st["steps_taken"] = st.get("steps_taken", 0) + 1
    if st["steps_taken"] >= wf["max_steps"]:
        return stop(st, "reached the %d step limit; check the workflow for a loop" % wf["max_steps"])
    for r in wf["steps"][st["step"]].get("routes", [{"to": "end"}]):
        try:
            if "when" in r and not evaluate(r["when"], out, st["data"]): continue
            if "each" in r:   # fan out: one new item per element, then this item is done
                elems = evaluate(r["each"], out, st["data"])
                if elems is None or isinstance(elems, Missing): elems = []
                if not isinstance(elems, list): return stop(st, "each: %s is not a list" % r["each"])
                spawned = []
                for i, el in enumerate(elems):
                    el = json.loads(json.dumps(el, default=lambda o: None))   # a null inside an element reads as Missing; it stays null
                    key = str(el.get("key")) if isinstance(el, dict) and el.get("key") not in (None, "") else "%s-%d" % (st["id"], i)
                    child = {"input": el, "batch": st["data"].get("input")}   # the batch's own input (flavor etc.) rides along
                    grp = {"id": st["id"], "index": i}
                    if new_item(st["workflow"], el, key, r["to"], data=child, group=grp, seq=child_seq(st, i)): spawned.append(safe_id(key))
                event(st, "fan_out", to=r["to"], items=spawned)
                return finish(st, "done")
        except Exception as e:
            return stop(st, "route condition failed: %s" % e)
        if isinstance(r.get("to"), list):   # fork: one child per branch, this item is done
            kids = []
            for branch in r["to"]:
                if branch not in wf["steps"]: return stop(st, "routes to unknown step %r" % branch)
                kid = new_item(st["workflow"], None, "%s.%s" % (st["id"], branch), branch, data=st["data"],
                               group={"id": st["id"], "index": r["to"].index(branch)}, seq=child_seq(st, r["to"].index(branch)))
                if kid: kids.append(kid["id"])
            event(st, "fork", to=r["to"], items=kids)
            return finish(st, "done")
        if r.get("to") == "end": return finish(st, "done")
        if r.get("to") not in wf["steps"]: return stop(st, "routes to unknown step %r" % r.get("to"))
        if (wf["steps"][r["to"]] or {}).get("join"):   # fan-in: park here, merge when the whole group has settled
            if not st.get("group"): return stop(st, "reached join step %r but was not made by a fan-out or fork" % r["to"])
            event(st, "route", to=r["to"])
            st.update(step=r["to"], attempt=0, feedback=None, reason=None)
            return try_join(wf, st)
        event(st, "route", to=r["to"])
        st.update(step=r["to"], status="ready", attempt=0, feedback=None, reason=None); save(st); return
    stop(st, "no route matched")

def forget_sessions(st):
    """A finished item resumes no conversation, so its judge sessions go (Reza 2026-12-02: one copy of everything).
    Judges run in the temp dir, so Claude Code keeps them under <config>/projects/<temp dir as a slug>/; sessions of
    steps that run in a real directory stay where they are."""
    base = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"), "projects",
                        re.sub(r"[^A-Za-z0-9]", "-", tempfile.gettempdir()))
    for sid in (st.get("sessions") or {}).values():
        try: os.remove(os.path.join(base, "%s.jsonl" % sid))
        except (OSError, TypeError): pass
        if ENGINE == "openclaw" and isinstance(sid, str) and re.match(r"^[0-9A-Za-z-]+$", sid):   # the openclaw engine's copies
            shutil.rmtree(os.path.join(RUNS, ".openclaw", sid), ignore_errors=True)
            for f in (os.path.join(RUNS, ".judges", sid + ".json"), os.path.join(RUNS, ".gateway", sid)):
                try: os.remove(f)
                except OSError: pass

def finish(st, status):
    st["status"] = status; event(st, status); save(st)
    if status == "done": forget_sessions(st)
    nudge_join(st)

JOIN_LOCK = threading.RLock()
_JL = threading.local()
UNSETTLED = ("ready", "running", "waiting", "external")   # a sibling in one of these can still arrive
OPEN = ("collecting", "waiting")                            # a merged item still taking arrivals

class join_lock:
    """Tick threads and a separate `flow approve` never touch a merge at the same time. Reentrant."""
    def __enter__(self):
        JOIN_LOCK.acquire(); n = getattr(_JL, "n", 0); _JL.n = n + 1
        if n == 0:
            os.makedirs(RUNS, exist_ok=True)
            _JL.f = open(os.path.join(RUNS, ".joinlock"), "w"); fcntl.flock(_JL.f, fcntl.LOCK_EX)
    def __exit__(self, *a):
        _JL.n -= 1
        if _JL.n == 0: fcntl.flock(_JL.f, fcntl.LOCK_UN); _JL.f.close()
        JOIN_LOCK.release()

def open_merge(wfname, gid, j):
    """The newest merged item of this group at join j, if it is still taking arrivals; and how many rounds exist."""
    ms = sorted((s for s in all_items(wfname) if s.get("join_of") == gid and s["step"] == j), key=lambda s: s.get("seq", 0))
    return (ms[-1] if ms and ms[-1]["status"] in OPEN else None), len(ms)

def settle(m):
    """Refresh who is missing; once no sibling can still arrive, an ungated merge moves on."""
    sibs = [s for s in all_items(m["workflow"]) if (s.get("group") or {}).get("id") == m["join_of"]]
    m["data"][m["step"]]["missing"] = [s["id"] for s in sibs if s["status"] == "stuck"]
    if m["status"] == "collecting" and not any(s["status"] in UNSETTLED for s in sibs):
        m["status"] = "ready"; event(m, "merge_complete")
    save(m)

def try_join(wf, st):
    """A child arrived at a join: publish its result into the open merged item at once, opening a new round
    when none is open (the last one was approved or already moved on). Nobody is ever too late."""
    with join_lock():
        gid, j = st["group"]["id"], st["step"]
        m, rounds = open_merge(st["workflow"], gid, j)
        if not m:
            mid = safe_id("%s.%s" % (gid, j)) + ("-%d" % (rounds + 1) if rounds else "")
            data = {"input": st["data"].get("batch", st["data"].get("input")), j: {"parts": [], "items": [], "missing": []}}
            m = new_item(st["workflow"], None, mid, j, data=data)
            if m is None: return stop(st, "merged item %s already exists but is not open" % mid)
            m["join_of"] = gid; m["status"] = "waiting" if (wf["steps"][j] or {}).get("gate") else "collecting"
        m["data"][j]["parts"].append(st["data"]); m["data"][j]["items"].append(st["id"])
        event(m, "merged", child=st["id"])
        # one copy (Reza 2026-12-02): the child's data now lives in the merged item; the child keeps only the pointer
        st["data"] = {"merged_into": m["id"]}
        event(st, "joined", into=m["id"]); st["status"] = "done"; save(st); forget_sessions(st)
        settle(m)

def nudge_join(st):
    """An item of a group just stopped or ended: refresh its group's open merge (missing list, ready to move on)."""
    g = st.get("group")
    if not g: return
    try:
        with join_lock():
            for m in all_items(st["workflow"]):
                if m.get("join_of") == g["id"] and m["status"] in OPEN: settle(m)
    except Exception as e:
        event(st, "join_error", reason=str(e))


# ---------- items ----------
def child_seq(parent, i): return parent.get("seq", time.time()) + (i + 1) * 1e-6   # just behind its parent, in order

def safe_id(k): return "".join(c if c.isalnum() or c in "-_." else "_" for c in str(k))[:80].lstrip(".") or "item"

def new_item(wfname, inp, key=None, step=None, data=None, group=None, seq=None):
    """seq is the item's place in line (oldest first). A fan-out or fork child takes its parent's place, so work already
    started finishes before newer work starts (2026-12-18: cut clips queued behind every newer item and never posted)."""
    wf = workflow(wfname)
    iid = safe_id(key) if key else time.strftime("%Y%m%d%H%M%S-") + uuid.uuid4().hex[:6]
    d = item_dir(wfname, iid)
    if os.path.exists(os.path.join(d, "state.json")): return None   # dedupe: the same key never runs twice
    os.makedirs(d, exist_ok=True)
    st = {"id": iid, "workflow": wfname, "step": step or wf["start"], "status": "ready", "attempt": 0,
          "steps_taken": 0, "feedback": None, "reason": None, "data": json.loads(json.dumps(data)) if data else {"input": inp},
          "sessions": {}, "created": now(), "seq": time.time() if seq is None else seq}
    if group: st["group"] = group   # which fan-out or fork made it, for a later join
    save(st); event(st, "added"); return st

def recover(wf, st):
    """A 'running' item found by a tick that holds the lock was cut off mid-step (crash, reboot)."""
    if (wf["steps"].get(st["step"]) or {}).get("join"): once = False   # a merge has no outside effect
    else:
        try: once = block(wf["steps"][st["step"]]["block"]).get("once")
        except Exception: once = True   # unknown: be safe
    if once:   # a step with real-world effects may have happened: never rerun it blind
        st.update(status="stuck", reason="cut off mid-step; check whether it already happened, then jump")
    else:
        st["status"] = "ready"
    event(st, "recovered", status=st["status"]); save(st)

def lane_name(b, data):
    """The lane an item runs in at this block. `lane: NAME` alone is one lane for every item. With `lane_key: EXPR` (over
    the item's data, like a route's `when`), each value is its own lane, NAME=value: one per device, account or login,
    so a fleet grows by data, never by new blocks. An item with no value for the key falls back to the shared NAME."""
    lane = b.get("lane")
    if not lane or not b.get("lane_key"): return lane
    v = evaluate(b["lane_key"], None, data)
    return lane if isinstance(v, Missing) or v in (None, "") else "%s=%s" % (lane, v)

def run_pool(wfname, lane_of, work):
    """Run ready items through work() until nothing is ready or running; returns how many steps started."""
    moved = 0
    # A rolling pool: up to PARALLEL items run at once, and a freed slot is refilled at once, so one slow item never
    # idles the rest (2026-12-18: one 10-minute footage step held 10 ready clipping items behind a batch join).
    # One item per lane at a time, oldest first; keep going until nothing is ready or running.
    running, finished, done = {}, set(), threading.Condition()   # running: item id -> (thread, lane)
    def work_and_signal(st):
        try: work(st)
        finally:
            with done: finished.add(st["id"]); done.notify_all()
    while moved < 10000:
        with done:
            for iid in finished: running.pop(iid, None)
            finished.clear()
        busy = {lane for _, lane in running.values() if lane}
        ready = sorted((s for s in all_items(wfname) if s["status"] == "ready" and s["id"] not in running),
                       key=lambda s: (s.get("seq", 0), s["id"]))
        for st in ready:
            if len(running) >= PARALLEL: break
            lane = lane_of(st)
            if lane and lane in busy: continue
            if lane: busy.add(lane)
            t = threading.Thread(target=work_and_signal, args=(st,))
            running[st["id"]] = (t, lane); moved += 1; t.start()
        if not running: break
        with done:
            if not finished: done.wait(timeout=5)
    return moved

def tick(wfname=None):
    os.makedirs(RUNS, exist_ok=True)
    # A named tick touches only its own workflow: it shares the global lock and holds its workflow lock, so `tick apply`
    # and `tick recruiters` run side by side. An unnamed tick touches everything and holds the global lock alone (Reza 2026-11-12).
    lock = open(os.path.join(RUNS, ".lock"), "w")
    try: fcntl.flock(lock, (fcntl.LOCK_SH if wfname else fcntl.LOCK_EX) | fcntl.LOCK_NB)
    except BlockingIOError: return {"skipped": "another tick is running"}
    if wfname:
        wlock = open(os.path.join(RUNS, ".lock-%s" % wfname), "w")
        try: fcntl.flock(wlock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: return {"skipped": "another %s tick is running" % wfname}
    wfs, moved, bad = {}, 0, []
    def wf_of(st):   # re-read when the file changes: a long tick must not run a workflow edit landed after it started
        p = os.path.join(HOME, "workflows", st["workflow"] + ".yaml")   # (2026-12-18: a removed gate kept firing)
        m = os.path.getmtime(p) if os.path.exists(p) else None
        if st["workflow"] not in wfs or wfs[st["workflow"]][0] != m: wfs[st["workflow"]] = (m, workflow(st["workflow"]))
        return wfs[st["workflow"]][1]
    for st in all_items(wfname, bad):
        if st["status"] == "running":
            try: recover(wf_of(st), st)
            except ConfigError as e: stop(st, str(e))
    def lane_of(st):
        try: return lane_name(block(wf_of(st)["steps"][st["step"]]["block"]), st["data"])
        except Exception: return None
    def work(st):
        try: run_step(wf_of(st), st)
        except ConfigError as e: stop(st, "config: %s" % e)
        except Exception as e: stop(st, "runner error: %s: %s" % (type(e).__name__, e))
    moved = run_pool(wfname, lane_of, work)
    res = {"steps_run": moved}
    if bad: res["unreadable"] = bad
    return res



# ---------- catalog ----------
def catalog_homes():
    """Every flows home: FLOW_HOMES (colon-separated), else ~/*/flows and ~/*/flow that hold a workflows folder."""
    if os.environ.get("FLOW_HOMES"):
        return [h for h in os.environ["FLOW_HOMES"].split(":") if h]
    import glob
    cands = sorted(set(glob.glob(os.path.expanduser("~/*/flows")) + glob.glob(os.path.expanduser("~/*/flow"))))
    return [c for c in cands if os.path.isdir(os.path.join(c, "workflows"))]

def catalog():
    """One row per workflow file, read straight from disk (nothing stored, so nothing drifts)."""
    rows, scheds = [], {}
    if os.environ.get("FLOW_SCHEDULES_CMD"):   # read-only: the host's job system says when each workflow runs
        try: scheds = json.loads(subprocess.run(shlex.split(os.environ["FLOW_SCHEDULES_CMD"]), capture_output=True,
                                                text=True, timeout=60).stdout or "{}")
        except Exception: scheds = {}
    for home in catalog_homes():
        wd, runs = os.path.join(home, "workflows"), os.path.join(home, "runs")
        for f in sorted(os.listdir(wd)):
            if not f.endswith(".yaml"): continue
            name, path, row = f[:-5], os.path.join(wd, f), {}
            try:
                text = open(path).read(); wf = yaml.safe_load(text) or {}
                first = next((l.lstrip("# ").strip() for l in text.splitlines() if l.startswith("#")), "")
                problems = [k for k in ("start", "steps") if k not in wf] + ([] if first else ["description (first-line comment)"]) \
                           + (["schedule: belongs to the job system"] if "schedule" in wf else [])
                row = {"description": first, "schedule": scheds.get(name), "steps": len(wf.get("steps") or {}),
                       "valid": not problems, "problems": problems}
            except Exception as e:
                row = {"valid": False, "problems": ["unreadable: %s" % type(e).__name__]}
            last = None
            d = os.path.join(runs, name)
            for iid in os.listdir(d) if os.path.isdir(d) else []:
                st = os.path.join(d, iid, "state.json")
                if os.path.exists(st): last = max(last or 0, os.path.getmtime(st))
            rows.append({"name": name, "home": home, "file": path, **row,
                         "last_run": time.strftime("%Y-%m-%d %H:%M", time.localtime(last)) if last else None})
    return rows

# ---------- validate ----------
def lane_problems(step, b):
    if not b.get("lane_key"): return []
    errs = [] if b.get("lane") else ["%s: lane_key needs a lane name" % step]
    try: parse_cond(b["lane_key"])
    except Exception as e: errs.append("%s: bad lane_key %r: %s" % (step, b["lane_key"], e))
    return errs

def validate(name):
    try: wf = workflow(name)
    except Exception as e: return ["%s: %s" % (name, e)]
    errs, steps = [], wf["steps"]
    if "schedule" in wf:   # Reza 2026-12-03: flow is workflows only; the host's job system owns when they run
        errs.append("schedule: does not belong in a workflow; the host's job system schedules it (box: jobs add)")
    for s, cfg in steps.items():
        cfg = cfg or {}
        if cfg.get("join"):
            if cfg.get("block"): errs.append("%s: a join step merges items and runs no block" % s)
        else:
          try:
            b = block(cfg.get("block"))
            for k in ("check", "record", "driver", "review_view"):
                if b.get(k) and not os.path.exists(os.path.join(b["dir"], b[k])): errs.append("%s: %s script %s is missing" % (s, k, b[k]))
            errs += lane_problems(s, b)
          except Exception as e: errs.append("%s: %s" % (s, e))
        routes = cfg.get("routes", [])
        if not isinstance(routes, list): errs.append("%s: routes must be a list" % s); continue
        for r in routes:
            targets = r.get("to") if isinstance(r.get("to"), list) else [r.get("to")]
            for t in targets:
                if t != "end" and t not in steps: errs.append("%s: routes to unknown step %r" % (s, t))
            for k in ("when", "each"):
                if k in r:
                    try: parse_cond(r[k])
                    except Exception as e: errs.append("%s: bad %s %r: %s" % (s, k, r[k], e))
        if routes and "when" in routes[-1] and "each" not in routes[-1]:
            errs.append("%s: last route has a condition; add a default route so nothing gets stuck" % s)
    return errs


# ---------- report ----------
def report(wfname=None, since=None):
    """Cost, time and steps per workflow and per step, from the events log. `since` is an ISO date prefix."""
    from datetime import datetime
    p = os.path.join(RUNS, "events.jsonl")
    if not os.path.exists(p): return {}
    def ts(e): return datetime.strptime(e["ts"][:19], "%Y-%m-%dT%H:%M:%S")
    rep = {}
    with open(p) as f:
        for l in f:
            try: e = json.loads(l)
            except ValueError: continue
            if wfname and e.get("workflow") != wfname: continue
            if since and e["ts"] < since: continue
            w = rep.setdefault(e["workflow"], {"items": set(), "done": set(), "stuck": set(), "claude_calls": 0, "cost_usd": 0.0,
                                               "claude_seconds": 0.0, "tokens": {"in": 0, "cached": 0, "out": 0}, "retries": 0, "first": e["ts"], "last": e["ts"], "steps": {}})
            w["items"].add(e["item"]); w["last"] = max(w["last"], e["ts"]); w["first"] = min(w["first"], e["ts"])
            st = w["steps"].setdefault(e.get("step") or "?", {"work": 0, "external": 0, "review": 0, "retries": 0, "cost_usd": 0.0, "claude_seconds": 0.0, "tokens": {"in": 0, "cached": 0, "out": 0}, "seconds": 0.0, "_open": {}})
            ev = e["event"]
            if ev == "driver": st["driver"] = st.get("driver", 0) + 1; st["claude_seconds"] += 0
            if ev in ("work", "review"):
                w["claude_calls"] += 1; w["cost_usd"] += e.get("cost") or 0; st["cost_usd"] += e.get("cost") or 0; st[ev] += 1
                w["claude_seconds"] += e.get("seconds") or 0; st["claude_seconds"] += e.get("seconds") or 0
                for k, v in (e.get("tokens") or {}).items(): w["tokens"][k] += v; st["tokens"][k] += v
            if ev == "external": st["external"] += 1; st["_open"][e["item"]] = ts(e)
            if ev == "done" and e["item"] in st["_open"]: st["seconds"] += (ts(e) - st["_open"].pop(e["item"])).total_seconds()
            if ev == "retry": w["retries"] += 1; st["retries"] += 1
            if ev == "done" and e.get("step") is None or ev == "done" and e.get("who") is None: w["done"].add(e["item"])
            if ev == "stuck": w["stuck"].add(e["item"])
    for w in rep.values():
        w["items"] = len(w["items"]); w["done"] = len(w["done"]); w["stuck"] = len(w["stuck"])
        w["cost_usd"] = round(w["cost_usd"], 4); w["claude_seconds"] = round(w["claude_seconds"], 1)
        w["wall_minutes"] = round((datetime.strptime(w["last"][:19], "%Y-%m-%dT%H:%M:%S") - datetime.strptime(w["first"][:19], "%Y-%m-%dT%H:%M:%S")).total_seconds() / 60, 1)
        for st in w["steps"].values():
            st.pop("_open"); st["cost_usd"] = round(st["cost_usd"], 4); st["claude_seconds"] = round(st["claude_seconds"], 1)
            st["external_wait_minutes"] = round(st.pop("seconds") / 60, 1)
    return rep


# ---------- scaffolding ----------
BLOCK_YAML = """# %(name)s: <one line: what this step does and what it must never do>
%(external)soutput:                         # JSON Schema the answer must match; the engine rejects anything else
  type: object
  required: [result]
  properties:
    result: {type: string}
%(tools)s%(check)s%(record)s"""
PROMPT_MD = "Instructions for this step. Say what to do, what to report, and what to stop and `flow fail` on.\n"
CHECK_PY = ('"""Hard rules on this step\'s answer. Exit 0 = pass. Exit 1 + a line on stdout = fail, the worker retries with\n'
            'that line. Exit 2 = fail for good, no retry (e.g. a do-not-contact rule)."""\n'
            'import json, sys\n'
            'd = json.load(sys.stdin)        # {"out": the answer, "data": the item\'s data}\n')
RECORD_PY = ('"""Runs after the step passes, before it routes on. Write what the workflow must never forget to its own store.\n'
             'A non-zero exit stops the item: nothing moves on unrecorded."""\n'
             'import json, sys\n'
             'd = json.load(sys.stdin)        # {"out", "data", "item", "workflow", "step"}\n')
WORKFLOW_YAML = """# %(name)s: <one line: what goes in, what comes out>
start: %(first)s
steps:
%(steps)s"""

def new(kind, name, rest):
    safe = safe_id(name)
    if kind == "block":
        d = os.path.join(HOME, "blocks", safe)
        if os.path.exists(d): die("blocks/%s already exists" % safe)
        os.makedirs(d)
        ext = ""
        if "--external" in rest:
            i = rest.index("--external")
            if i + 1 >= len(rest): die("--external needs a value (who does it: chrome, human, ...)")
            ext = "external: %s                 # done outside the engine: the item waits for `flow done`\n" % rest[i + 1]
        tools = "" if ext else "tools: []                       # e.g. [Read, Bash, WebSearch]; nothing = judge from the item alone\n"
        files = {"block.yaml": BLOCK_YAML % {"name": safe, "external": ext, "tools": tools,
                                             "check": "check: check.py\n" if "--check" in rest else "",
                                             "record": "record: record.py\n" if "--record" in rest else ""},
                 "prompt.md": PROMPT_MD}
        if "--check" in rest: files["check.py"] = CHECK_PY
        if "--record" in rest: files["record.py"] = RECORD_PY
        for fn, body in files.items():
            with open(os.path.join(d, fn), "w") as f: f.write(body)
        return {"created": sorted(os.path.join("blocks", safe, fn) for fn in files)}
    if kind == "workflow":
        if not rest: die("usage: flow new workflow NAME BLOCK [BLOCK...]")
        p = os.path.join(HOME, "workflows", safe + ".yaml")
        if os.path.exists(p): die("workflows/%s.yaml already exists" % safe)
        for b in rest:
            if not os.path.isdir(os.path.join(HOME, "blocks", b)): die("no block %r (flow new block %s)" % (b, b))
        steps = []
        for i, b in enumerate(rest):
            nxt = rest[i + 1] if i + 1 < len(rest) else "end"
            steps.append("  %s:\n    block: %s\n    routes: [{to: %s}]" % (b, b, nxt))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f: f.write(WORKFLOW_YAML % {"name": safe, "first": rest[0], "steps": "\n".join(steps) + "\n"})
        return {"created": os.path.join("workflows", safe + ".yaml"), "problems": validate(safe)}
    die("usage: flow new block|workflow NAME ...")



# ---------- code sync ----------
def _git(d, *a):
    return subprocess.run(["git", "-C", d] + list(a), capture_output=True, text=True, timeout=120)

def sync_code():
    """GitHub is the one copy of the code. Before work runs, this machine refuses uncommitted edits; its own
    commits stay put (the merge gate publishes them) and it pulls everyone else's, for the engine's repo and FLOW_HOME's. A repo with no upstream is left alone;
    an unreachable GitHub only warns. If the engine itself was updated, flow restarts on the new code. FLOW_SYNC=0: off."""
    if os.environ.get("FLOW_SYNC", "1") == "0": return
    engine_top = _git(os.path.dirname(os.path.realpath(__file__)), "rev-parse", "--show-toplevel").stdout.strip()
    restart = False
    for top, scope in ((engine_top, engine_top), (_git(HOME, "rev-parse", "--show-toplevel").stdout.strip(), HOME)):
        if not top or _git(top, "rev-parse", "--abbrev-ref", "@{u}").returncode: continue
        dirty = _git(top, "status", "--porcelain", "--untracked-files=no", "--", os.path.abspath(scope)).stdout.strip()
        if dirty: die("uncommitted changes in %s; commit them first (flow pushes them):\n%s" % (top, dirty))
        if _git(top, "fetch", "-q").returncode:
            print("flow: GitHub unreachable for %s; running on the local copy" % top, file=sys.stderr); continue
        ahead, behind = map(int, _git(top, "rev-list", "--left-right", "--count", "HEAD...@{u}").stdout.split())
        # Every code repo is a protected branch (Reza 2026-12-06): only the merge gate puts commits on GitHub's main, so
        # flow never pushes. Local-only commits (e.g. bin/publish's history-only sync merges) wait for publish; flow runs.
        if ahead:
            print("flow: %s has %d local commit(s) not on GitHub (publish/gate sends them); running on the local copy"
                  % (top, ahead), file=sys.stderr); continue
        if behind:
            if _git(top, "merge", "-q", "--ff-only", "@{u}").returncode: die("could not update %s from GitHub" % top)
            restart |= top == engine_top
    if restart:
        os.environ["FLOW_SYNC"] = "0"   # already synced; the restart only loads the new code
        os.execv(sys.executable, [sys.executable, os.path.realpath(__file__)] + sys.argv[1:])

# ---------- cli ----------
def main(a):
    if not a or a[0] in ("-h", "--help", "help"): print(__doc__); return 0
    cmd, rest = a[0], a[1:]
    try:
        if cmd in ("add", "tick", "run"): sync_code()   # work runs only on the code GitHub has
        if cmd == "add":
            opts = {}
            for o in ("--key", "--step"):
                if o in rest:
                    i = rest.index(o)
                    if i + 1 >= len(rest): die("%s needs a value" % o)
                    opts[o] = rest[i + 1]; rest = rest[:i] + rest[i + 2:]
            if not rest: die("usage: flow add WORKFLOW [JSON] [--key K] [--step S]")
            if len(rest) > 1 and rest[1].startswith("@"): inp = flavor(rest[0], rest[1][1:])   # named preset
            else:
                try: inp = json.loads(rest[1]) if len(rest) > 1 else {}
                except ValueError: die("input is not valid JSON")
            if "--step" in opts and opts["--step"] not in workflow(rest[0])["steps"]: die("no step %r in %s" % (opts["--step"], rest[0]))
            key = opts.get("--key"); st = new_item(rest[0], inp, key, opts.get("--step"))
            print(json.dumps({"added": st["id"]} if st else {"exists": safe_id(key)})); return 0
        if cmd == "tick": print(json.dumps(tick(rest[0] if rest else None))); return 0
        if cmd == "run":
            if not rest: die("usage: flow run WORKFLOW [JSON]")
            try: inp = json.loads(rest[1]) if len(rest) > 1 else {}
            except ValueError: die("input is not valid JSON")
            st = new_item(rest[0], inp, "%s-%s" % (rest[0], time.strftime("%Y%m%d-%H%M")))
            res = tick(rest[0])
            # the exit code is the scheduler's only signal (Reza 2026-12-02): a run whose items got stuck, or a tick that
            # could not read its items, exits 1 so the box job alerts; an item waiting on Reza's approval is not a failure
            stuck = sorted(s["id"] for s in run_items(rest[0], st["id"]) if s["status"] == "stuck") if st else []
            if stuck: res["stuck"] = stuck
            print(json.dumps({"added": st["id"] if st else None, "tick": res})); return 1 if (stuck or res.get("unreadable")) else 0
        if cmd == "schedule":
            die("flow does not schedule (Reza 2026-12-03): the host's job system runs `flow run WORKFLOW` "
                "(on the box: jobs add); flow catalog shows those schedules read-only")
        if cmd == "report":
            since = None
            if "--since" in rest:
                i = rest.index("--since"); since = rest[i + 1]; rest = rest[:i] + rest[i + 2:]
            print(json.dumps(report(rest[0] if rest else None, since), indent=1)); return 0
        if cmd == "status":
            for s in all_items(rest[0] if rest else None):
                print(json.dumps({k: s.get(k) for k in ("id", "workflow", "step", "status", "attempt", "reason")}))
            return 0
        if cmd == "show":
            if not rest: die("usage: flow show ITEM")
            print(json.dumps(load(rest[0]), indent=1)); return 0
        if cmd in ("approve", "reject", "jump"):
            if not rest: die("usage: flow %s ITEM ..." % cmd)
            st = load(rest[0]); wf = workflow(st["workflow"])
            if cmd in ("approve", "reject") and st["status"] != "waiting":
                die("%s is %s, not waiting at a gate" % (st["id"], st["status"]))
            if cmd == "approve" and (wf["steps"].get(st["step"]) or {}).get("join"):
                with join_lock():   # approve exactly what has arrived; later arrivals open the next round
                    st = load("%s/%s" % (st["workflow"], st["id"]))
                    event(st, "approved", items=st["data"][st["step"]]["items"]); route(wf, st, st["data"][st["step"]])
            elif cmd == "approve":
                event(st, "approved"); route(wf, st, st["data"][st["step"]])
            elif cmd == "reject":
                note = " ".join(rest[1:]) or "rejected"
                st.update(status="ready", attempt=0, reason=None, feedback="Reza rejected your answer: %s. Redo it." % note)
                event(st, "rejected", note=note); save(st)
            else:
                if len(rest) < 2 or rest[1] not in wf["steps"]: die("usage: flow jump ITEM STEP [NOTE]; steps: %s" % list(wf["steps"]))
                if st["status"] == "running": die("%s is running right now" % st["id"])
                note = " ".join(rest[2:]) or None
                event(st, "jump", to=rest[1]); st.update(step=rest[1], status="ready", attempt=0, reason=None, feedback=note); save(st)
            print(json.dumps({k: st.get(k) for k in ("id", "step", "status")})); return 0
        if cmd == "cancel":   # Reza 2026-12-03: a superseded gate is closed, not approved
            if not rest: die("usage: flow cancel ITEM [NOTE]")
            st = load(rest[0])
            if st["status"] == "running": die("%s is running right now" % st["id"])
            note = " ".join(rest[1:]) or "cancelled"
            event(st, "cancelled", note=note); st.update(status="cancelled", reason=note); save(st)
            print(json.dumps({k: st.get(k) for k in ("id", "step", "status")})); return 0
        if cmd in ("done", "fail"):
            if len(rest) < 2: die("usage: flow %s ITEM %s" % (cmd, "JSON" if cmd == "done" else "REASON"))
            st = load(rest[0]); wf = workflow(st["workflow"])
            if st["status"] != "external": die("%s is %s, not waiting on an external step" % (st["id"], st["status"]))
            if cmd == "done":
                try: out = json.loads(rest[1])
                except ValueError: die("result is not valid JSON")
                external_result(wf, st, out)
            else:
                step, b, cwd = step_of(wf, st)
                event(st, "failed", who=b["external"], reason=" ".join(rest[1:]))
                judge(wf, st, step, b, cwd, None, " ".join(rest[1:]))
            print(json.dumps({k: st.get(k) for k in ("id", "step", "status", "reason")})); return 0
        if cmd == "new":
            if len(rest) < 2: die("usage: flow new block NAME [--external WHO] [--check] [--record] | flow new workflow NAME BLOCK...")
            print(json.dumps(new(rest[0], rest[1], rest[2:]))); return 0
        if cmd == "catalog":
            rows = catalog()
            for r in rows: print(json.dumps(r))
            return 1 if any(not r["valid"] for r in rows) else 0
        if cmd == "validate":
            wd = os.path.join(HOME, "workflows")
            names = rest or ([f[:-5] for f in sorted(os.listdir(wd)) if f.endswith(".yaml")] if os.path.isdir(wd) else [])
            res = {n: validate(n) for n in names}
            print(json.dumps(res, indent=1)); return 1 if any(res.values()) else 0
    except ConfigError as e:
        die(str(e))
    die("unknown command %s; see flow --help" % cmd)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
