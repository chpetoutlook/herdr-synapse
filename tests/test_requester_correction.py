"""Correcting a work item's requester attribution (git-deep3 request).

Run:  python -m pytest tests/test_requester_correction.py -q

The requester is an authority clause (cmd_work/cmd_roster checks read it), so
correcting it is a management act: the team's lead/manager or the operator.
The correction is an ordinary update - no status, owner or attempt moves - and
it is mirrored to the bead as one label so a native rebuild keeps it.
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from herdr_team import store
from herdr_team import work as W
from herdr_team import work_store as WS
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli
from test_links import set_manager
from support import TempState


class RequesterCorrectionTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        set_manager(self.ts, "alpha", "alpha-reviewer")

    def cli(self, *argv, pane=None):
        overrides = {"HERDR_PANE_ID": pane} if pane else {}
        return json_out(run_cli(["--json", "--team", "alpha"] + list(argv),
                                env_no_daemon(self.ts, **overrides), live_api()))

    def new_item(self):
        code, payload, err = self.cli("work", "add", "attributed work", "--quick")
        self.assertEqual(code, 0, err)
        return payload.get("id") or (payload.get("work") or {}).get("id")

    def test_a_manager_can_correct_the_requester(self):
        wid = self.new_item()
        code, payload, err = self.cli("work", "update", wid, "--requester", "git-executor", pane="w2:p1")
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["work"]["requester"], "git-executor")
        # nothing else moved
        self.assertEqual(payload["work"]["status"], "open")
        self.assertIsNone(payload["work"]["owner"])

    def test_a_plain_member_is_refused(self):
        wid = self.new_item()
        code, _p, err = self.cli("work", "update", wid, "--requester", "git-executor", pane="w2:p2")
        self.assertNotEqual(code, 0)
        self.assertEqual(err["code"], "author_mismatch")
        self.assertEqual(W.load(self.ts.team)[wid].requester, "human")

    def test_the_bead_reads_the_corrected_requester(self):
        bead = {"id": "bd-1", "title": "t", "status": "open", "created_by": "chpetoutlook",
                "labels": ["synapse-work-id:W-1", "synapse-requester:git-executor"],
                "description": "synapse-work-id: W-1", "created_at": "", "updated_at": "",
                "dependencies": []}
        self.assertEqual(WS.BeadsWorkStore()._bead_to_item(bead, self.ts.team).requester, "git-executor")
        bead["labels"] = ["synapse-work-id:W-1"]
        self.assertEqual(WS.BeadsWorkStore()._bead_to_item(bead, self.ts.team).requester, "chpetoutlook")


if __name__ == "__main__":
    unittest.main()
