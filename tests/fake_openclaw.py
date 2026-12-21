#!/usr/bin/env python3
"""A stand-in for `openclaw agent --local --json` (OpenClaw 2026.12.16), shaped like the real CLI's output.

Measured live on the box (2026-12-21): success prints {"payloads": [{"text": ...}], "meta": {"agentMeta": {"sessionId",
"usage": {"input", "output", "cacheRead", "cost": {"total"}}}}} and exits 0; a failure prints {"ok": false, "error":
{"message"}} and exits 1. The session lives in OPENCLAW_STATE_DIR, the config at OPENCLAW_CONFIG_PATH.
Answers come from $FAKE_DIR/script.json (shared with the fake judge API), consumed in order; {"__error": "text"} fails
the turn and {"__raw": "text"} answers that text as is. Every call is logged to $FAKE_DIR/calls.jsonl."""
import fcntl, json, os, sys

D = os.environ["FAKE_DIR"]
a = sys.argv[1:]
if a[:3] != ["agent", "--local", "--json"]: sys.stderr.write("fake: unexpected argv %s\n" % a); sys.exit(2)
opt = {a[i]: a[i + 1] for i in range(3, len(a) - 1, 2)}
msg = sys.stdin.read() if opt.get("--message-file") == "-" else opt.get("-m")
state, cfg_path = os.environ["OPENCLAW_STATE_DIR"], os.environ["OPENCLAW_CONFIG_PATH"]
with open(cfg_path) as f: cfg = json.load(f)
spath = os.path.join(state, "session-%s.json" % opt["--session-id"])
history = json.load(open(spath)) if os.path.exists(spath) else []
with open(os.path.join(D, "script.json"), "r+") as f:
    fcntl.flock(f, fcntl.LOCK_EX); script = json.load(f); ans = script.pop(0) if script else {}
    f.seek(0); f.truncate(); json.dump(script, f)
with open(os.path.join(D, "calls.jsonl"), "a") as log:
    log.write(json.dumps({"engine": "openclaw", "msg": msg, "session_id": opt["--session-id"], "model": opt.get("--model"),
                          "history": len(history), "config": cfg, "cwd": os.getcwd(),
                          "flow_run": os.environ.get("FLOW_RUN") or None}) + "\n")
if isinstance(ans, dict) and "__error" in ans:
    print(json.dumps({"ok": False, "error": {"message": ans["__error"], "kind": "exception"}})); sys.exit(1)
text = ans["__raw"] if isinstance(ans, dict) and "__raw" in ans else json.dumps(ans)
json.dump(history + [msg, text], open(spath, "w"))
print(json.dumps({"payloads": [{"text": text, "mediaUrl": None}], "meta": {"durationMs": 5, "agentMeta": {
    "sessionId": opt["--session-id"], "provider": "openrouter", "model": opt.get("--model"),
    "usage": {"input": 100, "output": 10, "cacheRead": 50, "cost": {"total": 0.002}}}}}))
