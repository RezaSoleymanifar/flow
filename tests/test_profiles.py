"""Step profiles, first slice (README "Profile format", approved by Reza 2026-11-28): a block may name
`use: <profile>` (profiles/<name>.yaml); keys in block.yaml override it; a missing key means off.
This slice: output (--json-schema), context (--append-system-prompt-file, --add-dir), done (a command after the step).
The fake logs the exact argv, so these tests pin the flags the runner builds."""
import json, os, stat

from base import Base, DRAFT, GOOD, PASS, SENT

SID, MSG = "<session>", "<msg>"
BARE = "You are a careful judge. Read the instructions and the item, then answer only with JSON that matches the required format."
REVIEW = {"type": "object", "required": ["pass", "notes"],
          "properties": {"pass": {"type": "boolean"}, "notes": {"type": "string"}}}
CODE = {"type": "object", "required": ["summary"], "properties": {"summary": {"type": "string"}}}
OTHER = {"type": "object", "required": ["n"], "properties": {"n": {"type": "integer"}}}


def norm(argv):
    """The argv with the prompt text and the session id blanked; everything else must match exactly."""
    a = list(argv); a[a.index("-p") + 1] = MSG
    for f in ("--session-id", "--resume"):
        if f in a: a[a.index(f) + 1] = SID
    return a


class Profiles(Base):
    def profile(self, name, cfg):
        d = os.path.join(self.home, "profiles"); os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, name + ".yaml"), "w") as f: f.write(json.dumps(cfg))

    def file(self, rel, text="x", mode=None):
        p = os.path.join(self.home, rel); os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f: f.write(text)
        if mode: os.chmod(p, mode)
        return p

    def one_step(self, blk="code"):
        self.workflow("w", "start: a\nsteps:\n  a: {block: %s}\n" % blk)

    def argv(self, n=0): return norm(self.calls()[n]["argv"])

    # --- no profile: exactly today's flags ---
    def test_a_block_without_a_profile_builds_the_same_flags_as_today(self):
        self.add(); self.script(GOOD, PASS, SENT); self.tick()
        self.assertEqual(self.argv(0), ["-p", MSG, "--output-format", "json", "--json-schema", json.dumps(DRAFT),
                                        "--permission-mode", "dontAsk", "--strict-mcp-config", "--tools", "Read",
                                        "--allowedTools", "Read", "--session-id", SID])
        self.assertEqual(self.argv(1), ["-p", MSG, "--output-format", "json", "--json-schema", json.dumps(REVIEW),
                                        "--permission-mode", "dontAsk", "--strict-mcp-config", "--tools", "",
                                        "--setting-sources", "", "--system-prompt", BARE, "--session-id", SID])
        for c in self.calls():
            self.assertNotIn("--append-system-prompt-file", c["argv"]); self.assertNotIn("--add-dir", c["argv"])
        self.assertEqual(self.state("i1")["status"], "done")

    # --- a profile: the exact flags ---
    def test_a_profile_builds_these_exact_flags(self):
        self.file("profiles/coder.md", "You write code.")
        os.makedirs(os.path.join(self.home, "docs")); os.makedirs(os.path.join(self.home, "src"))
        self.profile("coder", {"output": CODE, "context": {"prompt": "profiles/coder.md", "dirs": ["docs", "src"]}})
        self.block("code", {"use": "coder", "tools": ["Read"]}); self.one_step()
        self.add(wf="w"); self.script({"summary": "ok"}); self.tick()
        self.assertEqual(self.argv(0), ["-p", MSG, "--output-format", "json", "--json-schema", json.dumps(CODE),
                                        "--permission-mode", "dontAsk", "--strict-mcp-config", "--tools", "Read",
                                        "--allowedTools", "Read",
                                        "--append-system-prompt-file", os.path.join(self.home, "profiles/coder.md"),
                                        "--add-dir", os.path.join(self.home, "docs"),
                                        "--add-dir", os.path.join(self.home, "src"), "--session-id", SID])
        st = self.state("i1"); self.assertEqual((st["status"], st["data"]["a"]), ("done", {"summary": "ok"}))

    def test_context_flags_survive_a_retry_in_the_same_session(self):
        self.file("ctx.md")
        self.profile("coder", {"output": CODE, "context": {"prompt": "ctx.md"}})
        self.block("code", {"use": "coder"}); self.one_step()
        self.add(wf="w"); self.script({"nope": 1}, {"summary": "ok"}); self.tick(); self.tick()
        c = self.calls(); self.assertEqual(len(c), 2); self.assertIsNotNone(c[1]["resume"])
        self.assertEqual([x["append_file"] for x in c], [os.path.join(self.home, "ctx.md")] * 2)

    def test_the_profile_schema_is_the_answer_format(self):
        self.profile("coder", {"output": CODE}); self.block("code", {"use": "coder"}); self.one_step()
        self.add(wf="w"); self.script({"summary": 3}); self.tick()
        self.assertIn("broke the required format", self.events("retry")[0]["reason"])
        self.assertEqual(self.calls()[0]["schema"], CODE)

    # --- override order ---
    def test_block_keys_override_the_profile_and_unset_keys_come_from_it(self):
        self.file("p.md"); os.makedirs(os.path.join(self.home, "docs"))
        self.profile("shared", {"output": CODE, "tools": ["Bash"], "context": {"prompt": "p.md"}})
        self.block("code", {"use": "shared", "output": OTHER, "context": {"dirs": ["docs"]}}); self.one_step()
        self.add(wf="w"); self.script({"n": 1}); self.tick()
        c = self.calls()[0]
        self.assertEqual(c["schema"], OTHER)                                   # block wins
        self.assertEqual((c["tools"], c["allowed"]), ("Bash", "Bash"))         # not in the block: from the profile
        self.assertIsNone(c["append_file"])                                    # a key is replaced whole, never merged
        self.assertEqual(c["add_dirs"], [os.path.join(self.home, "docs")])

    def test_a_profile_with_no_output_keeps_the_default_format(self):
        self.profile("bare", {"tools": ["Read"]}); self.block("code", {"use": "bare"}); self.one_step()
        self.add(wf="w"); self.script({"anything": True}); self.tick()
        self.assertEqual(self.calls()[0]["schema"], {"type": "object"}); self.assertEqual(self.state("i1")["status"], "done")

    # --- done: a command after the step ---
    def done_script(self, body):
        return self.file("bin/done-check", "#!/bin/sh\n" + body, mode=stat.S_IRWXU)

    def test_done_nonzero_means_not_done_and_the_worker_retries_in_its_session(self):
        self.done_script('cat > "$FLOW_WORK/seen.json"\n'
                         'if [ -f "$FLOW_WORK/once" ]; then exit 0; fi\ntouch "$FLOW_WORK/once"; echo "tests still red"; exit 1\n')
        self.profile("coder", {"output": CODE, "done": "bin/done-check"})
        self.block("code", {"use": "coder"}); self.one_step()
        self.add(wf="w"); self.script({"summary": "first"}, {"summary": "second"}); self.tick(); self.tick()
        r = self.events("retry"); self.assertEqual(len(r), 1); self.assertIn("not done: tests still red", r[0]["reason"])
        c = self.calls(); self.assertEqual(len(c), 2); self.assertIsNotNone(c[1]["resume"])
        self.assertIn("tests still red", c[1]["msg"])                          # the worker is told why
        st = self.state("i1"); self.assertEqual((st["status"], st["data"]["a"]), ("done", {"summary": "second"}))
        seen = json.load(open(os.path.join(self.home, "runs", "w", "i1", "work", "seen.json")))
        self.assertEqual(seen["out"], {"summary": "second"}); self.assertIn("data", seen)
        self.assertEqual([e["ok"] for e in self.events("done_check")], [False, True])

    def test_done_runs_in_the_workflow_repo_and_takes_arguments(self):
        self.file("bin/d.py", "import os,sys\nsys.exit(0 if os.path.exists('marker') and sys.argv[1:] == ['--strict'] else 1)\n")
        self.file("marker")
        self.block("code", {"done": "python3 bin/d.py --strict"}); self.one_step()
        self.add(wf="w"); self.script({}); self.tick()
        self.assertEqual(self.state("i1")["status"], "done")

    def test_done_that_never_passes_leaves_the_item_stuck(self):
        self.done_script("echo nope; exit 3\n")
        self.block("code", {"done": "bin/done-check"}); self.one_step()
        self.add(wf="w"); self.script({}, {}, {}); [self.tick() for _ in range(3)]
        st = self.state("i1"); self.assertEqual(st["status"], "stuck"); self.assertIn("not done: nope", st["reason"])

    def test_no_done_key_runs_no_done_check(self):
        self.add(); self.script(GOOD, PASS, SENT); self.tick()
        self.assertEqual(self.events("done_check"), [])

    # --- broken profiles are config errors ---
    def test_a_missing_profile_stops_the_item_and_validate_says_so(self):
        self.block("code", {"use": "nope"}); self.one_step()
        self.assertIn("no profile 'nope'", "\n".join(json.loads(self.run_flow("validate", "w").stdout)["w"]))
        self.add(wf="w"); self.tick()
        self.assertIn("no profile 'nope'", self.state("i1")["reason"]); self.assertEqual(self.calls(), [])

    def test_missing_context_files_are_caught_before_any_call(self):
        self.profile("coder", {"context": {"prompt": "gone.md", "dirs": ["nodir"]}})
        self.block("code", {"use": "coder"}); self.one_step()
        text = "\n".join(json.loads(self.run_flow("validate", "w").stdout)["w"])
        self.assertIn("gone.md", text)
        self.add(wf="w"); self.tick(); self.assertEqual(self.calls(), [])

    def test_bad_context_shape_is_a_config_error(self):
        self.block("code", {"context": {"dirs": "docs"}}); self.one_step()
        self.assertIn("context.dirs must be a list", "\n".join(json.loads(self.run_flow("validate", "w").stdout)["w"]))
