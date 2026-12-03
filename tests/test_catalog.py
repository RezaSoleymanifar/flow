"""flow catalog (Reza 2026-12-03): every workflow in every flows home, read live, with its shape checked."""
import json, os, subprocess, sys, tempfile, unittest

FLOW = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "flow.py")

class Catalog(unittest.TestCase):
    def test_lists_every_home_and_flags_bad_shape(self):
        with tempfile.TemporaryDirectory() as t:
            for home, name, body in (("a", "good", "# does a thing\nstart: x\nsteps: {x: {routes: [{to: end}]}}\n"),
                                     ("b", "bad", "steps: {}\n")):
                os.makedirs(os.path.join(t, home, "workflows"))
                open(os.path.join(t, home, "workflows", name + ".yaml"), "w").write(body)
            env = dict(os.environ, FLOW_HOMES=os.path.join(t, "a") + ":" + os.path.join(t, "b"), FLOW_SYNC="0")
            p = subprocess.run([sys.executable, FLOW, "catalog"], capture_output=True, text=True, env=env)
            rows = {r["name"]: r for r in map(json.loads, p.stdout.splitlines())}
            self.assertEqual(set(rows), {"good", "bad"})
            self.assertTrue(rows["good"]["valid"])
            self.assertEqual(rows["good"]["description"], "does a thing")
            self.assertIn("start", rows["bad"]["problems"])
            self.assertEqual(p.returncode, 1)   # a malformed workflow fails the command

if __name__ == "__main__":
    unittest.main()
