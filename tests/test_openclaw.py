"""The openclaw engine end to end (Reza 2026-12-21, OpenClaw migration Phase 3): whole workflows run with
FLOW_ENGINE=openclaw, tool workers through a fake `openclaw agent --local` and judges through a fake
chat-completions API, both answering from the same script as the fake claude."""
import fcntl, json, os, sys, threading, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from base import Base, GOOD, PASS, SENT, HERE

MODELS = {"default": "openrouter/deepseek/deepseek-v4.1-flash", "opus": "openrouter/deepseek/deepseek-v4.1-flash",
          "sonnet": "openrouter/deepseek/deepseek-v4.1-flash"}
BASE_CFG = {"mcp": {"servers": {"box": {"url": "http://127.0.0.1:8421/mcp", "transport": "streamable-http",
                                        "headers": {"Authorization": "Bearer ${BOX_GATEWAY_TOKEN}", "X-Box-Run": "${FLOW_RUN}"}},
                                "other": {"url": "http://127.0.0.1:9/mcp", "transport": "streamable-http"}}},
            "tools": {"deny": ["group:runtime", "gateway"]}}


class Judge(BaseHTTPRequestHandler):
    """A chat-completions API: answers the next scripted entry, logs the request like the fake CLIs do."""
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        D = self.server.fake
        with open(os.path.join(D, "script.json"), "r+") as f:
            fcntl.flock(f, fcntl.LOCK_EX); script = json.load(f); ans = script.pop(0) if script else {}
            f.seek(0); f.truncate(); json.dump(script, f)
        if isinstance(ans, dict) and "__http" in ans:   # a refusal: the status and body to answer with
            self.send_response(ans["__http"]); self.end_headers(); self.wfile.write(ans.get("body", "").encode()); return
        with open(os.path.join(D, "calls.jsonl"), "a") as log:
            log.write(json.dumps({"engine": "gateway" if self.path.startswith("/gw/") else "judge",
                                  "session_key": self.headers.get("x-openclaw-session-key"), "agent_model": self.headers.get("x-openclaw-model"),
                                  "msg": body["messages"][-1]["content"], "messages": body["messages"],
                                  "model": body["model"], "auth": self.headers.get("Authorization"), "caller": self.headers.get("x-caller"), "fixed": self.headers.get("x-fixed"),
                                  "provider": body.get("provider"), "format": body.get("response_format"), "flow_run": None}) + "\n")
        out = json.dumps({"choices": [{"message": {"role": "assistant", "content": json.dumps(ans)}}],
                          "usage": {"prompt_tokens": 90, "completion_tokens": 9, "cost": 0.0001,
                                    "prompt_tokens_details": {"cached_tokens": 40}}}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(out)

    def log_message(self, format, *args): pass  # noqa: A002 (the base class's own parameter name)


class OpenClawEngine(Base):
    def setUp(self):
        super().setUp()
        self.srv = HTTPServer(("127.0.0.1", 0), Judge); self.srv.fake = self.fake
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        cfg = os.path.join(self.fake, "base.json")
        with open(cfg, "w") as f: json.dump(BASE_CFG, f)
        self.env.update(FLOW_ENGINE="openclaw", FLOW_OPENCLAW="%s %s" % (sys.executable, os.path.join(HERE, "fake_openclaw.py")),
                        FLOW_OPENCLAW_CONFIG=cfg, FLOW_MODELS=json.dumps(MODELS), OPENROUTER_API_KEY="sk-test", FLOW_RETRY_WAITS="0,0",
                        FLOW_JUDGE_URL="http://127.0.0.1:%d/v1/chat/completions" % self.srv.server_port,
                        FLOW_JUDGE_EXTRA=json.dumps({"provider": {"data_collection": "deny"}}))
        # draft is a tool worker on the box server narrowed to two tools; send is a pure judge
        self.block("draft", {"output": {"type": "object", "required": ["intent", "text"],
                                        "properties": {"intent": {"type": "string"}, "text": {"type": "string"}}},
                             "tools": ["Read"], "mcp": {"box": {"type": "http", "url": "ignored"}},
                             "mcp_tools": {"box": ["jobs", "notifications"]}, "model": "opus",
                             "check": "check.py", "review": "The text must be polite."},
                   check="import json,sys\nd=json.load(sys.stdin)\n"
                         "if '-' in d['out']['text']: print('no dashes allowed'); sys.exit(1)\n")

    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close(); super().tearDown()

    def test_a_workflow_runs_to_done_on_both_backends(self):
        self.add(); self.script(GOOD, PASS, SENT); self.tick()
        st = self.state("i1")
        self.assertEqual((st["status"], st["step"], st["data"]["send"]), ("done", "send", SENT))
        worker, review, judge = self.calls()
        self.assertEqual([c["engine"] for c in self.calls()], ["openclaw", "judge", "judge"])
        # the worker: the block's model through the alias map, its run named, the item in the prompt
        self.assertEqual(worker["model"], "openrouter/deepseek/deepseek-v4.1-flash")
        self.assertEqual(worker["flow_run"], "reply: draft")
        self.assertIn('"name":"Sam"', worker["msg"]); self.assertIn('"required":["intent","text"]', worker["msg"])
        # its pinned config: only its tools, only its server, narrowed to the named tools; the base deny kept
        cfg = worker["config"]
        self.assertEqual(cfg["tools"]["profile"], "coding")
        deny = cfg["tools"]["deny"]
        self.assertEqual(deny[:2], ["group:runtime", "gateway"])                     # the base deny kept first
        for t in ("write", "edit", "apply_patch", "group:runtime", "group:web", "group:sessions", "cron"): self.assertIn(t, deny)
        for t in ("read", "ls", "bundle-mcp"): self.assertNotIn(t, deny)
        self.assertEqual(set(cfg["mcp"]["servers"]), {"box"})
        self.assertEqual(cfg["mcp"]["servers"]["box"]["toolFilter"], {"include": ["jobs", "notifications"]})
        self.assertEqual(cfg["mcp"]["servers"]["box"]["headers"]["X-Box-Run"], "${FLOW_RUN}")
        self.assertEqual(cfg["agents"]["defaults"]["workspace"], worker["cwd"])
        # the judges: bare system prompt, schema as response format, key and provider routing sent, model id unprefixed
        self.assertEqual(judge["model"], "deepseek/deepseek-v4.1-flash")
        self.assertEqual(judge["auth"], "Bearer sk-test"); self.assertEqual(judge["provider"], {"data_collection": "deny"})
        self.assertEqual(judge["format"]["json_schema"]["schema"]["required"], ["sent"])
        self.assertEqual(judge["messages"][0]["role"], "system"); self.assertIn("polite", review["msg"])
        self.assertIn("list EVERY problem", review["msg"])   # one review names them all (mail, Dec 21: one per review ran out the retries)
        # cost and tokens reach the report
        work = self.events("work")[0]
        self.assertEqual((work["cost"], work["tokens"]), (0.002, {"in": 100, "cached": 50, "out": 10}))
        self.assertEqual(self.events("review")[0]["tokens"], {"in": 50, "cached": 40, "out": 9})

    def test_judges_name_their_caller_and_need_no_key(self):
        # a gateway that holds the key: the headers go along with every judge call, a review too, with
        # the full path of the workflow that runs filled in, and no Authorization is made up
        self.env.update(FLOW_JUDGE_HEADERS=json.dumps({"x-caller": "${FLOW_WORKFLOW}", "x-fixed": "same"}), OPENROUTER_API_KEY="")
        self.add(); self.script(GOOD, PASS, SENT); self.tick()
        self.assertEqual(self.state("i1")["status"], "done")
        self.assertEqual([(c["caller"], c["fixed"], c["auth"]) for c in self.calls()[1:]],
                         [(os.path.realpath(os.path.join(self.home, "workflows", "reply.yaml")), "same", None)] * 2)

    def test_a_model_name_the_map_does_not_know_runs_on_the_default(self):
        self.block("draft", {"output": {"type": "object"}, "review": "Be polite.", "review_model": "claude-fable-5-2"})
        self.workflow("solo", "start: draft\nsteps:\n  draft:\n    block: draft\n    routes: [{to: end}]\n")
        self.add(wf="solo"); self.script({}, PASS); self.tick()
        self.assertEqual(self.state("i1")["status"], "done")
        self.assertEqual([c["model"] for c in self.calls()], ["deepseek/deepseek-v4.1-flash"] * 2)

    def test_a_gateway_served_worker_is_an_http_call_and_resumes_its_session(self):
        # a worker with only gateway-served MCP servers and no built-in tools runs on the running gateway: no process
        port = self.srv.server_port
        self.env.update(FLOW_OPENCLAW_GATEWAY="http://127.0.0.1:%d/gw/v1/chat/completions" % port, OPENCLAW_GATEWAY_TOKEN="gw-test")   # noqa: S106 (a test value)
        self.block("send", {"output": {"type": "object", "required": ["sent"], "properties": {"sent": {"type": "boolean"}}},
                            "mcp": {"box": {"type": "http", "url": "ignored"}}, "model": "sonnet", "agent": "worker", "check": "check.py"},
                   check="import json,sys\nd=json.load(sys.stdin)\nsys.exit(0 if d['out']['sent'] else (print('not sent') or 1))\n")
        self.add(); self.script(GOOD, PASS, {"sent": False}, SENT); self.tick()
        self.assertEqual(self.state("i1")["status"], "done")
        self.assertEqual([c["engine"] for c in self.calls()], ["openclaw", "judge", "gateway", "gateway"])   # draft has Read: still a process
        g1, g2 = self.calls()[2:]
        self.assertEqual(g1["model"], "openclaw/worker"); self.assertEqual(g1["agent_model"], "openrouter/deepseek/deepseek-v4.1-flash")
        self.assertEqual(g1["auth"], "Bearer gw-test")
        self.assertTrue(g1["session_key"].startswith("flow-reply-send-"))
        self.assertEqual(g1["session_key"], g2["session_key"])                # the retry resumes the gateway's session
        self.assertIn("not sent", g2["msg"])
        self.assertEqual(os.listdir(os.path.join(self.home, "runs", ".gateway")), [])   # done: no marker left

    def test_a_gateway_block_that_names_no_agent_says_so_and_calls_nothing(self):
        self.env.update(FLOW_OPENCLAW_GATEWAY="http://127.0.0.1:%d/gw/v1/chat/completions" % self.srv.server_port)
        self.block("send", {"output": {"type": "object"}, "mcp": {"box": {"type": "http", "url": "ignored"}}, "model": "sonnet"})
        self.add(); self.script(GOOD, PASS); self.tick()
        self.assertNotIn("gateway", [c["engine"] for c in self.calls()])
        self.assertIn("names none", json.dumps(self.state("i1")))

    def test_a_refusal_that_passes_is_waited_out_and_costs_no_try(self):
        busy = {"__http": 402, "body": '{"error":{"metadata":{"reason":"in_flight_budget_exhausted"}}}'}
        self.add(); self.script(GOOD, busy, {"__http": 429}, PASS, SENT); self.tick()
        self.assertEqual((self.state("i1")["status"], self.events("retry")), ("done", []))

    def test_an_empty_balance_is_not_repeated(self):
        self.add(); self.script(GOOD, {"__http": 402, "body": "requires more credits"}, GOOD, PASS, SENT); self.tick()
        self.assertEqual(self.state("i1")["status"], "done")
        self.assertIn("requires more credits", self.events("retry")[0]["reason"])

    def test_an_agent_turn_that_broke_halfway_is_not_repeated_blindly(self):
        port = self.srv.server_port
        self.env.update(FLOW_OPENCLAW_GATEWAY="http://127.0.0.1:%d/gw/v1/chat/completions" % port)
        self.block("send", {"output": {"type": "object", "required": ["sent"], "properties": {"sent": {"type": "boolean"}}},
                            "mcp": {"box": {"type": "http", "url": "ignored"}}, "agent": "worker"})
        self.add(); self.script(GOOD, PASS, {"__http": 500}, SENT); self.tick()
        self.assertEqual(self.state("i1")["status"], "done")
        self.assertIn("error 500", self.events("retry")[0]["reason"])   # the item's own retry decides, once

    def test_a_failed_check_resumes_the_same_worker_session(self):
        self.add(); self.script({"intent": "reply", "text": "hi - there"}, GOOD, PASS, SENT); self.tick()
        w1, w2 = [c for c in self.calls() if c["engine"] == "openclaw"]
        self.assertEqual(self.state("i1")["status"], "done")
        self.assertEqual(w1["session_id"], w2["session_id"])
        self.assertEqual((w1["history"], w2["history"]), (0, 2))         # the second turn sees the first
        self.assertIn("no dashes allowed", w2["msg"])

    def test_a_judge_retry_replays_its_history(self):
        self.workflow("solo", "start: send\nsteps:\n  send:\n    block: send\n    routes: [{to: end}]\n")
        self.block("send", {"output": {"type": "object", "required": ["sent"], "properties": {"sent": {"type": "boolean"}}}})
        self.add(wf="solo"); self.script({"oops": 1}, SENT); self.tick()
        first, second = self.calls()
        self.assertEqual(self.state("i1")["status"], "done")
        self.assertEqual(len(first["messages"]), 2)
        self.assertEqual([m["role"] for m in second["messages"]], ["system", "user", "assistant", "user"])
        self.assertIn('"oops"', second["messages"][2]["content"])

    def test_a_block_that_needs_a_shell_is_refused(self):
        self.block("draft", {"output": {"type": "object"}, "tools": ["Read", "Bash"]})
        self.add(); self.script(GOOD); self.tick()
        self.assertEqual(self.state("i1")["status"], "stuck")
        self.assertIn("needs a shell", self.state("i1")["reason"])
        self.assertEqual(self.calls(), [])

    def test_a_done_item_leaves_no_session_copies(self):
        self.add(); self.script(GOOD, PASS, SENT); self.tick()
        runs = os.path.join(self.home, "runs")
        self.assertEqual(os.listdir(os.path.join(runs, ".openclaw")), [])
        self.assertEqual(os.listdir(os.path.join(runs, ".judges")), [])


if __name__ == "__main__":
    unittest.main()
