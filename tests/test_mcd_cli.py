"""The `mcd` CLI: the runtime as the product exposes it (wiring)."""
import unittest

from support import TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli


class McdCliTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.api = live_api()
        self.env = env_no_daemon(self.ts, HERDR_PANE_ID="w2:p1")

    def cli(self, *argv):
        return json_out(run_cli(["--json", "--team", "alpha", *argv], self.env, self.api))

    def test_status_on_an_empty_graph(self):
        code, payload, err = self.cli("mcd", "status")
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["metrics"]["nodes"], 0)
        self.assertTrue(payload["hash"].startswith("sha256:"))

    def test_register_composes_the_teams_work_items(self):
        for _ in range(2):
            run_cli(["--json", "--team", "alpha", "work", "add", "item"], self.env, self.api)
        code, payload, err = self.cli("mcd", "register")
        self.assertEqual(code, 0, err)
        self.assertGreaterEqual(payload["ops"], 2)
        code, status, err = self.cli("mcd", "status")
        self.assertEqual(code, 0, err)
        self.assertEqual(status["metrics"]["nodes"], 2)
        # registering again adds nothing (idempotent by address)
        code, again, err = self.cli("mcd", "register")
        self.assertEqual(again["ops"], 0)

    def test_plan_and_audit(self):
        run_cli(["--json", "--team", "alpha", "work", "add", "item"], self.env, self.api)
        self.cli("mcd", "register")
        code, plan, err = self.cli("mcd", "plan")
        self.assertEqual(code, 0, err)
        self.assertIn("batch", plan)
        code, audit, err = self.cli("mcd", "audit")
        self.assertEqual((code, audit["chain"]), (0, "ok"), err)

    def test_the_views(self):
        run_cli(["--json", "--team", "alpha", "work", "add", "item"], self.env, self.api)
        self.cli("mcd", "register")
        for which in ("team", "program", "vcs"):
            code, payload, err = self.cli("mcd", "view", which)
            self.assertEqual(code, 0, err)
            self.assertEqual(payload["view"], which)


if __name__ == "__main__":
    unittest.main()
