"""The revision rank survives the bead (W-220).

Run:  python -m pytest tests/test_rank_round_trip.py -q

Two halves, both measured without a live store:
  * write: native_write OP_UPDATE with rank replaces the ``synapse-rank:`` label
    (never appends a second one) and removes it when the rank is cleared;
  * read: ``_bead_to_item`` rebuilds ``item.rank`` from that label, so a native
    rebuild reads the same value back.
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from support import TempState

from herdr_team import work as W
from herdr_team import work_store as WS


class RankLabelTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)

    def _write(self, event, labels):
        calls = []
        original = (WS._run_bd, WS._native_bead_id, WS._native_bead, W.load)
        WS._run_bd = lambda args, **kw: (calls.append(list(args)), (0, "", ""))[1]
        WS._native_bead_id = lambda _team, _wid: "bd-test"
        WS._native_bead = lambda _team, _bead: {"labels": list(labels), "description": "synapse-work-id: W-1"}
        W.load = lambda _team: {}
        try:
            WS.native_write(self.ts.team, event, "alice")
        finally:
            (WS._run_bd, WS._native_bead_id, WS._native_bead, W.load) = original
        return [c for c in calls if c and c[0] == "label"]

    def test_a_rank_is_written_as_one_replacing_label(self):
        labels = self._write({"op": W.OP_UPDATE, "id": "W-1", "rank": 200},
                             ["synapse-rank:100"])
        self.assertEqual(labels, [["label", "remove", "bd-test", "synapse-rank:100"],
                                  ["label", "add", "bd-test", "synapse-rank:200"]])

    def test_an_unchanged_rank_writes_nothing(self):
        self.assertEqual(self._write({"op": W.OP_UPDATE, "id": "W-1", "rank": 100},
                                     ["synapse-rank:100"]), [])

    def test_clearing_the_rank_removes_the_label(self):
        labels = self._write({"op": W.OP_UPDATE, "id": "W-1", "rank": None},
                             ["synapse-rank:100"])
        self.assertEqual(labels, [["label", "remove", "bd-test", "synapse-rank:100"]])

    def test_the_bead_reads_back_the_same_rank(self):
        bead = {"id": "bd-1", "title": "t", "status": "open", "assignee": "alice",
                "labels": ["synapse-work-id:W-1", "synapse-rank:200"],
                "description": "synapse-work-id: W-1", "created_at": "", "updated_at": "",
                "dependencies": []}
        item = WS.BeadsWorkStore()._bead_to_item(bead, self.ts.team)
        self.assertEqual((item.id, item.rank), ("W-1", 200))

    def test_a_bead_without_the_label_is_unranked(self):
        bead = {"id": "bd-1", "title": "t", "status": "open",
                "labels": ["synapse-work-id:W-1"], "description": "synapse-work-id: W-1",
                "created_at": "", "updated_at": "", "dependencies": []}
        self.assertIsNone(WS.BeadsWorkStore()._bead_to_item(bead, self.ts.team).rank)


if __name__ == "__main__":
    unittest.main()
