"""The re-affirmation ceiling (W-126).

After an item carries an Unblock Packet, a block ruling that adds no new
evidence is a defect: the first one warns, the second is refused, and a ruling
that brings new evidence passes.
"""
import json
import unittest

from support import TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli


class CeilingTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.api = live_api()
        self.env = env_no_daemon(self.ts, HERDR_PANE_ID="w2:p1")
        code, payload, err = json_out(run_cli(
            ["--json", "--team", "alpha", "work", "add", "Ceiling target", "--to", "alpha-worker"],
            self.env, self.api))
        self.assertEqual(code, 0, err)
        self.wid = payload["work"]["id"]
        # a packet note: the ceiling reads the shape only (the validator is the write boundary)
        packet = json.dumps({"v": 2, "item": self.wid, "ask": {"question": "ok?"}})
        code, _payload, err = json_out(run_cli(
            ["--json", "--team", "alpha", "work", "note", "add", self.wid, packet],
            self.env, self.api))
        self.assertEqual(code, 0, err)

    def rule(self, outcome, *extra):
        return json_out(run_cli(
            ["--json", "--team", "alpha", "work", "rule", self.wid,
             "--outcome", outcome, "--status", "blocked", "--summary", "re-stated", *extra],
            self.env, self.api))

    def test_first_duplicate_warns_second_refuses_and_new_evidence_passes(self):
        code, _payload, err = self.rule("blocked_again")
        self.assertEqual(code, 0, err)  # the first block ruling after the packet

        code, _payload, _err = self.rule("blocked_again")
        self.assertEqual(code, 0)  # the first duplicate WARNS but is recorded

        code, _payload, err = self.rule("blocked_again")
        self.assertEqual(code, 1)  # the second duplicate is refused
        self.assertEqual(err["code"], "operator_unblock_ceiling")

        code, _payload, err = self.rule("blocked_again", "--evidence", "measured: origin/main moved")
        self.assertEqual(code, 0, err)  # new evidence is new information


if __name__ == "__main__":
    unittest.main()
