"""MCD L1: the writer service (W-293)."""
import unittest

from support import TempState

from herdr_team.mcd import events as E, graph as G, writer as WR


class WriterTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.w = WR.Writer(self.ts.team)
        self.g = G.GraphStore(self.ts.team)

    def log_len(self):
        return len(E.EventLog(self.ts.team).read())

    def test_a_valid_batch_applies_whole(self):
        stored = self.w.apply_batch([
            {"op": "add_node", "id": "a", "type": "task"},
            {"op": "add_node", "id": "b", "type": "task"},
            {"op": "add_edge", "from": "a", "to": "b"},
        ])
        self.assertEqual(len(stored), 3)
        self.assertEqual([e["epoch"] for e in stored], [1, 2, 3])
        E.EventLog(self.ts.team).verify_chain()
        self.assertEqual(len(self.g.state()["edges"]), 1)

    def test_a_batch_that_would_close_a_cycle_writes_nothing(self):
        self.w.apply_batch([{"op": "add_node", "id": "a"}, {"op": "add_node", "id": "b"},
                            {"op": "add_edge", "from": "a", "to": "b"}])
        before = self.log_len()
        with self.assertRaises(E.MCDError) as caught:
            self.w.apply_batch([{"op": "add_edge", "from": "b", "to": "a"},
                                {"op": "set_status", "id": "a", "status": "x"}])
        self.assertEqual(caught.exception.code, "mcd_cycle")
        self.assertEqual(self.log_len(), before, "a refused batch writes nothing")

    def test_an_unknown_type_refuses_the_whole_batch(self):
        before = self.log_len()
        with self.assertRaises(E.MCDError):
            self.w.apply_batch([{"op": "add_node", "id": "a"},
                                {"op": "add_node", "id": "b", "type": "teleporter"}])
        self.assertEqual(self.log_len(), before)

    def test_an_edge_to_a_missing_node_is_refused(self):
        with self.assertRaises(E.MCDError) as caught:
            self.w.apply_batch([{"op": "add_node", "id": "a"},
                                {"op": "add_edge", "from": "a", "to": "ghost"}])
        self.assertEqual(caught.exception.code, "mcd_node_missing")

    def test_a_stale_epoch_refuses_the_whole_batch(self):
        self.w.apply_batch([{"op": "add_node", "id": "a"}])
        with self.assertRaises(E.MCDError) as caught:
            self.w.apply_batch([{"op": "add_node", "id": "b"}], expected_epoch=0)
        self.assertEqual(caught.exception.code, "epoch_fenced")
        self.assertNotIn("b", self.g.state()["nodes"])


if __name__ == "__main__":
    unittest.main()
