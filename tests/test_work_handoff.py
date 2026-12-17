"""Handoff, split in two acts (W-148 / T-12).

Act B opens its own item for the receiving seat; act A ends with a pointer to
it. One owner at a time, no orphan, and both acts are audited.
"""
import json
import unittest

from support import TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.api = live_api()
        self.env = env_no_daemon(self.ts, HERDR_PANE_ID="w2:p1")
        code, payload, err = json_out(run_cli(
            ["--json", "--team", "alpha", "work", "add", "Original work",
             "--to", "alpha-worker", "--acceptance", "the thing works"],
            self.env, self.api))
        self.assertEqual(code, 0, err)
        self.a = payload["work"]["id"]

    def test_two_acts_one_owner_and_a_pointer(self):
        code, payload, err = json_out(run_cli(
            ["--json", "--team", "alpha", "work", "handoff", self.a, "--to", "alpha-reviewer"],
            self.env, self.api))
        self.assertEqual(code, 0, err)
        b = payload["to"]["id"]
        self.assertNotEqual(b, self.a)
        # act A ended: cancelled, ruled handed_off, summary names B
        a_row = payload["from"]
        self.assertEqual(a_row["status"], "cancelled")
        self.assertIn(b, a_row["summary"])
        # act B opened its own item for the receiving seat, carrying the ref back
        self.assertEqual(payload["to"]["owner"], "alpha-reviewer")
        self.assertEqual(payload["to"]["status"], "assigned")
        code, shown, err = json_out(run_cli(
            ["--json", "--team", "alpha", "work", "show", b], self.env, self.api))
        refs = shown["work"]["refs"]
        self.assertEqual([(r["team"], r["id"], r["role"]) for r in refs], [("alpha", self.a, "handoff")])
        self.assertEqual(shown["work"]["brief"]["acceptance"], "the thing works")

    def test_a_handoff_to_the_current_owner_is_refused(self):
        code, _payload, err = json_out(run_cli(
            ["--json", "--team", "alpha", "work", "handoff", self.a, "--to", "alpha-worker"],
            self.env, self.api))
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "handoff_self")


if __name__ == "__main__":
    unittest.main()
