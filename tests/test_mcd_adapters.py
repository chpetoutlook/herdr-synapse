"""MCD L1: read-only adapters (W-291).

The Beads mapping is pure (fixture rows); the Synapse adapter reads a real
TempState team and is checked to have written nothing.
"""
import unittest

from support import TempState

from herdr_team import work as W
from herdr_team.mcd import adapters as A


ROWS = [
    {"id": "bd-1", "title": "one", "status": "open", "assignee": "s1", "description": "d1",
     "dependencies": [{"depends_on_id": "bd-2"}]},
    {"id": "bd-2", "title": "two", "status": "closed", "dependencies": []},
    {"title": "no id - skipped"},
]


class BeadsAdapterTests(unittest.TestCase):
    def test_rows_map_to_snapshot_items(self):
        items = A.beads_items(ROWS)
        self.assertEqual([i["id"] for i in items], ["bd-1", "bd-2"])
        self.assertEqual(items[0]["deps"], ["bd-2"])
        self.assertEqual(items[0]["owner"], "s1")

    def test_the_snapshot_shape_is_the_federation_one(self):
        snap = A.beads_snapshot(ROWS, "git", team="git")
        self.assertEqual((snap["schema"], snap["system"], snap["instance"], snap["illustrative"]),
                         (A.SNAPSHOT_SCHEMA, "beads", "git", False))
        self.assertEqual(len(snap["items"]), 2)


class SynapseAdapterTests(unittest.TestCase):
    def test_it_reads_the_real_store_and_writes_nothing(self):
        ts = TempState()
        self.addCleanup(ts.cleanup)
        before = (ts.team.team_json).read_bytes()
        W.append(ts.team, {"op": W.OP_CREATE, "id": None, "by": "a", "title": "typed",
                           "task_type": "build", "fill": {"by": "role", "roles": ["builder"]}})
        log_before = (ts.team.root / "work.jsonl").read_bytes()
        snap = A.synapse_snapshot(ts.team)
        self.assertEqual((snap["system"], snap["team"]), ("synapse", "alpha"))
        self.assertEqual(snap["items"][0]["title"], "typed")
        self.assertEqual((ts.team.root / "work.jsonl").read_bytes(), log_before, "the adapter wrote nothing")
        self.assertEqual((ts.team.team_json).read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
