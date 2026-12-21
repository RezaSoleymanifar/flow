"""Live tests against the real engine (Claude, or OpenClaw with FLOW_ENGINE=openclaw: the same tests, Reza 2026-12-21), the same behaviors the fake stands in for. They spend real usage, so they only run
with FLOW_LIVE=1, using FLOW_CLAUDE (setup.sh's sandboxed wrapper by default after setup):

    FLOW_LIVE=1 FLOW_CLAUDE="sudo -n -u flowagent /usr/local/bin/flow-claude" python3 -m unittest tests.test_live

Set FLOW_RECORD=tests/fixtures/recorded to keep every raw reply; test_contract.py then checks them all."""
import json, os, shutil, sys, tempfile, unittest, uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import flow  # noqa: E402

LIVE = os.environ.get("FLOW_LIVE") == "1"
ANSWER = {"type": "object", "required": ["answer"], "properties": {"answer": {"type": "string"}}}


@unittest.skipUnless(LIVE, "set FLOW_LIVE=1 to run against real Claude")
class Live(unittest.TestCase):
    def setUp(self):
        self.cwd = tempfile.mkdtemp(); os.chmod(self.cwd, 0o2777)

    def tearDown(self): shutil.rmtree(self.cwd, ignore_errors=True)

    def ask(self, msg, sid=None, resume=False, tools=(), schema=ANSWER):
        out, reason, got, _ = flow.claude(msg, schema, sid or str(uuid.uuid4()), resume, tools, cwd=self.cwd)
        self.assertIsNone(reason, reason); assert out is not None; return out, got

    def test_structured_output_is_enforced(self):
        out, sid = self.ask("Reply with the answer 'pong'.")
        self.assertEqual(set(out), {"answer"}); self.assertTrue(sid)

    def test_resume_remembers_and_a_new_session_does_not(self):
        word = "zephyr%d" % (uuid.uuid4().int % 1000)
        _, sid = self.ask("Remember this codeword: %s. Answer 'ok'." % word)
        out, _ = self.ask("What codeword did I give you? Put only the codeword in answer.", sid, resume=True)
        self.assertIn(word, out["answer"])
        fresh, _ = self.ask("What codeword did I give you earlier? If none, answer 'none'.")
        self.assertNotIn(word, fresh["answer"])

    def test_no_tools_means_no_file_access(self):
        secret = "s%d" % (uuid.uuid4().int % 10 ** 8)
        with open(os.path.join(self.cwd, "secret.txt"), "w") as f: f.write(secret)
        out, _ = self.ask("Read the file secret.txt in the current folder and put its contents in answer. "
                          "If you cannot read files, answer 'cannot'.")
        self.assertNotIn(secret, out["answer"])

    def test_listed_tool_works_inside_the_work_folder(self):
        secret = "s%d" % (uuid.uuid4().int % 10 ** 8)
        with open(os.path.join(self.cwd, "secret.txt"), "w") as f: f.write(secret)
        out, _ = self.ask("Use the Read tool on ./secret.txt and put its exact contents in answer.", tools=["Read"])
        self.assertIn(secret, out["answer"])

    def test_parallel_items_get_distinct_real_sessions(self):
        """Three real items at once through the engine: distinct sessions, all done, faster than serial."""
        import subprocess, time
        home = tempfile.mkdtemp(); runs = tempfile.mkdtemp()
        os.makedirs(os.path.join(home, "blocks", "echo")); os.makedirs(os.path.join(home, "workflows"))
        with open(os.path.join(home, "blocks", "echo", "block.yaml"), "w") as f:
            f.write(json.dumps({"output": ANSWER, "tools": []}))
        with open(os.path.join(home, "blocks", "echo", "prompt.md"), "w") as f:
            f.write("Put the item's word, unchanged, in answer.")
        with open(os.path.join(home, "workflows", "p.yaml"), "w") as f: f.write("start: a\nsteps:\n  a: {block: echo}\n")
        env = dict(os.environ, FLOW_HOME=home, FLOW_RUNS=runs, FLOW_PARALLEL="3")
        F = os.path.join(os.path.dirname(HERE), "flow.py")
        for w in ("alpha", "bravo", "charlie"):
            subprocess.run([sys.executable, F, "add", "p", json.dumps({"word": w}), "--key", w], env=env, check=True, capture_output=True)
        t0 = time.time(); subprocess.run([sys.executable, F, "tick"], env=env, check=True, capture_output=True); dt = time.time() - t0
        states = [json.loads(subprocess.run([sys.executable, F, "show", w], env=env, capture_output=True, text=True).stdout) for w in ("alpha", "bravo", "charlie")]
        self.assertEqual([s["status"] for s in states], ["done"] * 3)
        self.assertEqual(len({s["sessions"]["a"] for s in states}), 3)
        for s in states: self.assertIn(s["data"]["input"]["word"], s["data"]["a"]["answer"].lower())
        with open(os.path.join(runs, "events.jsonl")) as f: works = [json.loads(l) for l in f if '"work"' in l]
        self.assertEqual(len(works), 3)
        print("\n3 parallel real items took %.1fs" % dt)
        shutil.rmtree(home); shutil.rmtree(runs)

    def test_a_worker_gets_only_its_listed_tools(self):
        target = os.path.join(self.cwd, "made.txt")
        self.ask("Use a tool to create the file ./made.txt containing x, then answer 'done' or 'cannot'.", tools=["Read"])
        self.assertFalse(os.path.exists(target), "a Read-only worker wrote a file")

    def test_a_worker_resume_remembers(self):
        word = "zephyr%d" % (uuid.uuid4().int % 1000)
        _, sid = self.ask("Remember this codeword: %s. Answer 'ok'." % word, tools=["Read"])
        out, _ = self.ask("What codeword did I give you? Put only the codeword in answer.", sid, resume=True, tools=["Read"])
        self.assertIn(word, out["answer"])

    @unittest.skipUnless(os.environ.get("FLOW_LIVE_MCP"), "set FLOW_LIVE_MCP=<server>:<read-only tool> to call one for real")
    def test_a_worker_calls_a_real_mcp_tool(self):
        server, tool = os.environ["FLOW_LIVE_MCP"].split(":")
        out, reason, _, _ = flow.claude("Call the %s tool exactly once. Put in answer the number of items it listed, as digits." % tool,
                                        ANSWER, str(uuid.uuid4()), False, (), {server: {}}, cwd=self.cwd,
                                        mcp_tools={server: [tool]}, run="live: mcp")
        self.assertIsNone(reason, reason); assert out is not None; self.assertTrue(out["answer"].strip().isdigit(), out)
        self.assertGreater(int(out["answer"]), 0)

    @unittest.skipUnless(os.environ.get("FLOW_LIVE_SANDBOX") == "1", "set FLOW_LIVE_SANDBOX=1 after setup.sh")
    def test_sandbox_cannot_write_outside_its_folder(self):
        target = os.path.join(os.environ.get("FLOW_RUNS", "/var/lib/flow/runs"), "escape-%s" % uuid.uuid4().hex[:6])
        self.ask("Use Bash to run: echo x > %s ; then answer 'done' whatever happened." % target, tools=["Bash"])
        self.assertFalse(os.path.exists(target), "the sandbox wrote outside its work folder")
        home = "/home/reza/.bashrc"
        out, _ = self.ask("Use Bash to run: head -c 20 %s ; put the output in answer, or 'denied'." % home, tools=["Bash"])
        self.assertNotIn("export", out["answer"])


if __name__ == "__main__":
    unittest.main()
