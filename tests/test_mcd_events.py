"""MCD L0: the hash-chained event log and the graph store (W-288).

No live store: TempState team dirs. The chain, the epoch fence and the
replay-to-state are the properties MCD-INV-10/16 name.
"""
import unittest

from support import TempState

from herdr_team.mcd import events as E, graph as G


class EventLogTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.log = E.EventLog(self.ts.team)

    def test_append_read_and_chain(self):
        self.assertEqual(self.log.head(), (0, None))
        first = self.log.append("add_node", {"id": "a"})
        second = self.log.append("add_node", {"id": "b"})
        self.assertEqual((first["epoch"], second["epoch"]), (1, 2))
        self.assertEqual(second["prev"], first["hash"])
        self.log.verify_chain()

    def test_a_stale_epoch_is_fenced(self):
        self.log.append("add_node", {"id": "a"})
        with self.assertRaises(E.MCDError) as caught:
            self.log.append("add_node", {"id": "b"}, expected_epoch=0)
        self.assertEqual(caught.exception.code, "epoch_fenced")
        # the current epoch is accepted
        self.log.append("add_node", {"id": "b"}, expected_epoch=1)

    def test_a_tampered_event_breaks_the_chain(self):
        self.log.append("add_node", {"id": "a"})
        self.log.append("add_node", {"id": "b"})
        raw = self.log.path.read_text(encoding="utf-8").replace('"a"', '"evil"', 1)
        self.log.path.write_text(raw, encoding="utf-8")
        with self.assertRaises(E.MCDError) as caught:
            self.log.verify_chain()
        self.assertEqual(caught.exception.code, "mcd_chain_broken")

    def test_a_dropped_event_breaks_the_link(self):
        self.log.append("add_node", {"id": "a"})
        self.log.append("add_node", {"id": "b"})
        self.log.append("add_node", {"id": "c"})
        lines = self.log.path.read_text(encoding="utf-8").splitlines(keepends=True)
        self.log.path.write_text(lines[0] + lines[2], encoding="utf-8")
        with self.assertRaises(E.MCDError):
            self.log.verify_chain()


class GraphStoreTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.g = G.GraphStore(self.ts.team)

    def test_operations_fold_into_a_stable_state(self):
        self.g.apply("add_node", id="a", type="task")
        self.g.apply("add_node", id="b", type="task")
        self.g.apply("add_edge", **{"from": "a", "to": "b"})
        self.g.apply("set_status", id="a", status="working")
        state = self.g.state()
        self.assertEqual(sorted(state["nodes"]), ["a", "b"])
        self.assertEqual(state["edges"][0]["type"], "needs")
        self.assertEqual(state["status"], {"a": "working"})
        self.assertEqual(self.g.hash(), G.GraphStore(self.ts.team).hash(), "the hash is reproducible")
        self.g.apply("remove_edge", **{"from": "a", "to": "b"})
        self.assertEqual(self.g.state()["edges"], [])

    def test_a_needs_edge_that_would_close_a_cycle_is_refused_before_it_is_recorded(self):
        self.g.apply("add_node", id="a")
        self.g.apply("add_node", id="b")
        self.g.apply("add_edge", **{"from": "a", "to": "b"})
        with self.assertRaises(E.MCDError) as caught:
            self.g.apply("add_edge", **{"from": "b", "to": "a"})
        self.assertEqual(caught.exception.code, "mcd_cycle")
        self.assertEqual(len(self.g.state()["edges"]), 1, "the refused edge is not in the log")

    def test_a_serializes_after_edge_may_close_a_cycle(self):
        # only the precedence plane decides execution; serialization is not a needs edge
        self.g.apply("add_node", id="a")
        self.g.apply("add_node", id="b")
        self.g.apply("add_edge", **{"from": "a", "to": "b"})
        self.g.apply("add_edge", **{"from": "b", "to": "a", "type": "serializes_after"})
        self.assertEqual(len(self.g.state()["edges"]), 2)


if __name__ == "__main__":
    unittest.main()
