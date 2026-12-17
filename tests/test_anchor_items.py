"""Anchor items: ownerless by design, skipped by the assign nudge (W-...).

Run:  python -m pytest tests/test_anchor_items.py -q

An epic anchor carries no owner on purpose. Before this, every manager sweep
re-issued an assign nudge for it. The anchor is an item flag, mirrored to the
bead as one presence label so a native rebuild reads it back.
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
from test_daemon import make_daemon
from support import TempState


def create(team, work_id, anchor=False):
    event = {"op": W.OP_CREATE, "id": work_id, "by": "human", "at": "2026-12-16T00:00:00Z",
             "title": "anchor " + work_id}
    if anchor:
        event["anchor"] = True
    W.append(team, event)


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)

    def test_the_anchor_round_trips_and_can_be_cleared(self):
        create(self.ts.team, "W-1", anchor=True)
        item = W.load(self.ts.team)["W-1"]
        self.assertTrue(item.anchor)
        self.assertTrue(item.to_json()["anchor"])
        W.append(self.ts.team, {"op": W.OP_UPDATE, "id": "W-1", "by": "human",
                                "at": "2026-12-16T00:01:00Z", "anchor": False})
        self.assertFalse(W.load(self.ts.team)["W-1"].anchor)

    def test_the_bead_reads_the_anchor_back(self):
        bead = {"id": "bd-1", "title": "t", "status": "open",
                "labels": ["synapse-work-id:W-1", "synapse-anchor"],
                "description": "synapse-work-id: W-1", "created_at": "", "updated_at": "",
                "dependencies": []}
        self.assertTrue(WS.BeadsWorkStore()._bead_to_item(bead, self.ts.team).anchor)
        bead["labels"] = ["synapse-work-id:W-1"]
        self.assertFalse(WS.BeadsWorkStore()._bead_to_item(bead, self.ts.team).anchor)


class AssignNudgeTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.d, self.api, self.clock = make_daemon(self.ts)
        doc = store.read_json(self.ts.team.team_json)
        for m in doc["members"]:
            if m["name"] == "alpha-reviewer":
                m["manager"] = True
        store.write_json(self.ts.team.team_json, doc)
        self.d.scan_teams(force=True)

    def nudges(self):
        return [r for r in store.BoardStore(self.ts.team).read() if r.get("event") == "manager_nudge"]

    def test_an_anchor_is_not_assign_nudged(self):
        create(self.ts.team, "W-1", anchor=True)
        create(self.ts.team, "W-2")
        self.d._nudge_manager_for_team(self.d.teams["alpha"])
        text = " ".join(r["text"] for r in self.nudges())
        self.assertIn("W-2", text)
        self.assertNotIn("W-1", text, "the anchor is ownerless by design")


if __name__ == "__main__":
    unittest.main()
