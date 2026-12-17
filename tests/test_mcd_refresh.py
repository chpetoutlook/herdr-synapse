"""MCD refresh (the daemon loop): idempotent, config-gated, one shared diff."""
import unittest
from types import SimpleNamespace

from support import TempState

from herdr_team import work as W
from herdr_team.mcd import refresh as R


class RefreshTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)

    def add(self, title):
        W.append(self.ts.team, {"op": W.OP_CREATE, "by": "a", "title": title})

    def test_refresh_registers_then_is_idempotent(self):
        self.add("one")
        self.add("two")
        first = R.refresh_team(self.ts.team)
        self.assertGreaterEqual(first["ops"], 2)
        second = R.refresh_team(self.ts.team)
        self.assertEqual(second["ops"], 0, "the same stores give zero operations")

    def test_the_config_gates_it(self):
        self.assertFalse(R.enabled(SimpleNamespace(roster={"config": {}})))
        self.assertTrue(R.enabled(SimpleNamespace(roster={"config": {"mcd": {"enabled": True}}})))
        self.assertEqual(R.interval_s(SimpleNamespace(roster={"config": {"mcd": {"interval_s": "30"}}})), 30.0)
        self.assertEqual(R.interval_s(SimpleNamespace(roster={"config": {}})), R.DEFAULT_INTERVAL_S)

    def test_the_diff_is_minimal(self):
        before = {"nodes": {"n1": {"id": "n1", "type": "ref"}}, "edges": [], "status": {}}
        after = {"nodes": {"n1": {"id": "n1", "type": "ref"}, "n2": {"id": "n2", "type": "ref"}},
                 "edges": [{"from": "n2", "to": "n1", "type": "needs"}], "status": {}}
        ops = R.diff_ops(before, after)
        self.assertEqual([o["op"] for o in ops], ["add_node", "add_edge"])


if __name__ == "__main__":
    unittest.main()
